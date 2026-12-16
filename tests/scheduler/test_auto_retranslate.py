"""(fork) 翻译失败的影片自动排队重译: 只在队列空闲时排、只排 parts=[translation]、有退避与次数上限."""

from types import SimpleNamespace

import pytest

from amane.db.models import ContentType
from amane.db.repos.metadata import UntranslatedPlotFile
from amane.enums import MetadataField
from amane.handlers.models import ScrapePart
from amane.scheduler.auto_retranslate import BACKOFF_BASE_SECONDS, MAX_ATTEMPTS, AutoRetranslate


class FakeRepo:
    def __init__(self, files: list[UntranslatedPlotFile]) -> None:
        self.files = files
        self.active = 0
        self.groups: list[dict] = []
        self.submitted: list[list] = []

    async def count_tasks(self, statuses=None, task_types=None, **_: object) -> int:
        return self.active

    async def list_untranslated_plot_files(self) -> list[UntranslatedPlotFile]:
        return list(self.files)

    async def create_task_group(self, kind, title="", params=None):
        self.groups.append({"kind": kind, "params": params})
        return SimpleNamespace(id=len(self.groups))

    async def queued_scrape_legacy_nfo(self, ids):
        return {}

    async def submit_scrape_tasks(self, payloads, group_id=None):
        self.submitted.append(list(payloads))
        return [(SimpleNamespace(id=i), False) for i, _ in enumerate(payloads, 1)]


def _hot(enabled: bool = True) -> SimpleNamespace:
    llm = SimpleNamespace(enabled=enabled, api_key="k", translate_fields=[MetadataField.PLOT])
    return SimpleNamespace(llm=llm)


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
async def test_backoff_and_attempt_cap() -> None:
    repo = FakeRepo(_files("ABW-208"))
    now = [0.0]
    auto = AutoRetranslate(repo, lambda: _hot(), clock=lambda: now[0])  # type: ignore[arg-type]
    assert await auto.tick() == 1
    now[0] = BACKOFF_BASE_SECONDS - 1
    assert await auto.tick() == 0  # 退避未到
    now[0] = BACKOFF_BASE_SECONDS
    assert await auto.tick() == 1
    now[0] += BACKOFF_BASE_SECONDS * 2 - 1
    assert await auto.tick() == 0  # 第二次失败后退避翻倍
    now[0] += 1
    assert await auto.tick() == 1
    now[0] += 10**7
    assert await auto.tick() == 0  # 次数上限
    assert len(repo.submitted) == MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_forgets_films_that_are_translated_now() -> None:
    repo = FakeRepo(_files("ABW-208"))
    now = [0.0]
    auto = AutoRetranslate(repo, lambda: _hot(), clock=lambda: now[0])  # type: ignore[arg-type]
    await auto.tick()
    repo.files = []
    await auto.tick()
    repo.files = _files("ABW-208")
    now[0] = 1.0
    assert await auto.tick() == 1  # 补译成功后计数清掉, 再失败重新算
