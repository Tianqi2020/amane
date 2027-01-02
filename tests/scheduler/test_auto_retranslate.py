"""(fork) 翻译失败的影片自动排队重译: 只在队列空闲时排、只排 parts=[translation]、有退避与次数上限."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from amane.db.models import ContentType, TaskType
from amane.db.repos.metadata import UntranslatedPlotFile
from amane.enums import MetadataField
from amane.handlers.models import ScrapePart
from amane.scheduler.auto_retranslate import BACKOFF_BASE_SECONDS, MAX_ATTEMPTS, AutoRetranslate

T0 = datetime(2026, 12, 16, tzinfo=UTC)


class FakeRepo:
    def __init__(self, files: list[UntranslatedPlotFile]) -> None:
        self.files = files
        self.active = 0
        self.groups: list[dict] = []
        self.submitted: list[list] = []
        self.history: dict[int, tuple[int, datetime]] = {}
        self.now = T0
        self.actors: list[int] = []
        self.created: list[tuple[object, object, int]] = []

    async def any_active_task(self, task_types) -> bool:
        return bool(self.active)

    async def list_untranslated_plot_files(self) -> list[UntranslatedPlotFile]:
        return list(self.files)

    async def overview_retry_candidates(self, error_kinds, strategy) -> list[int]:
        return list(self.actors)

    async def create_task(self, task_type, payload, priority=0):
        self.created.append((task_type, payload, priority))

    async def create_task_group(self, kind, title="", params=None):
        self.groups.append({"kind": kind, "params": params})
        return SimpleNamespace(id=len(self.groups))

    async def auto_retranslate_history(self):
        return dict(self.history)

    async def queued_scrape_legacy_nfo(self, ids):
        return {}

    async def submit_scrape_tasks(self, payloads, group_id=None):
        self.submitted.append(list(payloads))
        for p in payloads:
            count, _ = self.history.get(p.media_file_id, (0, self.now))
            self.history[p.media_file_id] = (count + 1, self.now)
        return [(SimpleNamespace(id=i), False) for i, _ in enumerate(payloads, 1)]


def _hot(enabled: bool = True) -> SimpleNamespace:
    llm = SimpleNamespace(
        enabled=enabled, api_key="k", translate_fields=[MetadataField.PLOT], can_translate=lambda: enabled
    )
    return SimpleNamespace(llm=llm, worker=SimpleNamespace(held_types=[]))


def _files(*numbers: str) -> list[UntranslatedPlotFile]:
    return [UntranslatedPlotFile(i, 1, n, ContentType.CENSORED) for i, n in enumerate(numbers, 1)]


@pytest.mark.asyncio
async def test_queues_translation_only_scrapes_when_idle() -> None:
    repo = FakeRepo(_files("ABW-208", "MOGI-096"))
    auto = AutoRetranslate(repo, lambda: _hot(), clock=lambda: 0.0)  # type: ignore[arg-type]
    assert await auto.tick() == 2
    [payloads] = repo.submitted
    assert {p.number for p in payloads} == {"ABW-208", "MOGI-096"}
    assert all(p.parts == {ScrapePart.translation} and p.no_organize for p in payloads)


@pytest.mark.asyncio
async def test_not_queued_while_busy_or_disabled() -> None:
    repo = FakeRepo(_files("ABW-208"))
    repo.active = 1
    assert await AutoRetranslate(repo, lambda: _hot(), clock=lambda: 0.0).tick() == 0  # type: ignore[arg-type]
    repo.active = 0
    assert await AutoRetranslate(repo, lambda: _hot(False), clock=lambda: 0.0).tick() == 0  # type: ignore[arg-type]
    assert repo.submitted == []


@pytest.mark.asyncio
async def test_held_queued_tasks_are_not_busy(repo) -> None:  # type: ignore[no-untyped-def]
    """被扣住的整理排着时照常重译; 放行后算在忙; 自己会建的类型扣住时也算在忙 (免得越排越多)."""
    await repo.create_task(TaskType.ORGANIZE, payload={})
    fake = FakeRepo(_files("ABW-208"))
    fake.any_active_task = repo.any_active_task  # type: ignore[method-assign]
    hot = _hot()
    auto = AutoRetranslate(fake, lambda: hot, clock=lambda: T0)  # type: ignore[arg-type]
    assert await auto.tick() == 0
    hot.worker.held_types = [TaskType.ORGANIZE]
    assert await auto.tick() == 1
    await repo.create_task(TaskType.SCRAPE, payload={})
    hot.worker.held_types = [TaskType.ORGANIZE, TaskType.SCRAPE]
    assert await auto.tick() == 0


@pytest.mark.asyncio
async def test_waits_while_translation_backend_is_paused_without_spending_attempts() -> None:
    """翻译后端在等条件 (服务没起 / 模型不在列表里): 不排重译 (也就不耗次数), 条件满足后照常排."""
    from amane.llm.availability import Pause, translation_gate

    gate = translation_gate()
    repo = FakeRepo(_files("ABW-208"))
    auto = AutoRetranslate(repo, lambda: _hot(), clock=lambda: 0.0)  # type: ignore[arg-type]
    gate.supervised = True
    try:
        gate.set(Pause.MODEL_MISSING)
        assert await auto.tick() == 0
        assert repo.submitted == [] and repo.history == {}
        gate.clear()
        assert await auto.tick() == 1
    finally:
        gate.clear()
        gate.supervised = False


@pytest.mark.asyncio
async def test_backoff_and_attempt_cap_survive_a_restart() -> None:
    repo = FakeRepo(_files("ABW-208"))

    def fresh(at: datetime) -> AutoRetranslate:
        # 每次新建一个实例 = 进程重启; 次数与时间只在库 (repo.history) 里
        repo.now = at
        return AutoRetranslate(repo, lambda: _hot(), clock=lambda: at)  # type: ignore[arg-type]

    assert await fresh(T0).tick() == 1
    assert await fresh(T0 + timedelta(seconds=BACKOFF_BASE_SECONDS - 1)).tick() == 0  # 退避未到
    t1 = T0 + timedelta(seconds=BACKOFF_BASE_SECONDS)
    assert await fresh(t1).tick() == 1
    assert await fresh(t1 + timedelta(seconds=BACKOFF_BASE_SECONDS * 2 - 1)).tick() == 0  # 第二次后退避翻倍
    t2 = t1 + timedelta(seconds=BACKOFF_BASE_SECONDS * 2)
    assert await fresh(t2).tick() == 1
    assert await fresh(t2 + timedelta(days=365)).tick() == 0  # 次数上限
    assert len(repo.submitted) == MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_actor_overviews_with_an_untried_method_are_queued_with_backoff() -> None:
    """任务没跑成 (记录没变) 时按退避再排, 有次数上限; 试过了 (不再是候选) 就不排."""
    repo = FakeRepo([])
    repo.actors = [3, 5]
    now = [T0]
    auto = AutoRetranslate(repo, lambda: _hot(), clock=lambda: now[0])  # type: ignore[arg-type]
    assert await auto.tick() == 1
    [(task_type, payload, priority)] = repo.created
    assert task_type is TaskType.ACTOR_OVERVIEW_TRANSLATE
    assert (payload.actor_ids, payload.force, payload.retried) == ([3, 5], True, 1)
    assert payload.keep_taglines  # 译好的一句话介绍不重译
    assert priority < 0
    assert await auto.tick() == 0  # 退避未到
    now[0] = T0 + timedelta(seconds=BACKOFF_BASE_SECONDS)
    assert await auto.tick() == 1
    now[0] += timedelta(seconds=BACKOFF_BASE_SECONDS * 2)
    assert await auto.tick() == 1
    now[0] += timedelta(days=365)
    assert await auto.tick() == 0


@pytest.mark.asyncio
async def test_history_comes_from_the_database(repo) -> None:  # type: ignore[no-untyped-def]
    from amane.db.models import TaskGroupKind
    from amane.handlers import ScrapePayload

    def payload(mid: int) -> ScrapePayload:
        return ScrapePayload(
            number="ABW-208",
            content_type=ContentType.CENSORED,
            media_file_id=mid,
            no_organize=True,
            parts={ScrapePart.translation},
        )

    auto_group = await repo.create_task_group(TaskGroupKind.RETRANSLATE, "", {"auto": True})
    manual = await repo.create_task_group(TaskGroupKind.RETRANSLATE, "", {"auto": False})
    await repo.submit_scrape_tasks([payload(7)], group_id=auto_group.id)
    await repo.submit_scrape_tasks([payload(7)], group_id=auto_group.id)
    await repo.submit_scrape_tasks([payload(8)], group_id=manual.id)
    history = await repo.auto_retranslate_history()
    assert set(history) == {7} and history[7][0] >= 1
