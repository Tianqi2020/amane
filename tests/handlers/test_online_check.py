"""(fork) 缺必需项的影片: 还有站没答复过的不算「来源没有」, 自动联网补查."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.config.manager import CompletenessConfig
from amane.crawlers.models import MediaMetadata
from amane.db.completeness import CompletenessState, evaluate
from amane.db.discard import DiscardRecord
from amane.db.models import TaskStatus
from amane.db.online_check_models import OnlineCheck
from amane.enums import CompletenessItem, MetadataField, SiteName, TaskType
from amane.handlers import ScrapeHandler, ScrapePayload, backfill_run, online_check
from amane.handlers.online_check import (
    MAX_ATTEMPTS,
    PRIORITY,
    missing_required,
    note_online_scrape,
    queue_online_checks,
    sites_for,
    unanswered_sites,
)
from amane.handlers.rescue_failures import named_site_answers
from amane.lineage.site_gaps import SKIP_BASES
from amane.net.errors import FailureReason
from amane.net.site_session import (
    BACKFILL_SHARE_DETAIL,
    BUDGET_EXHAUSTED_DETAIL,
    SKIP_DETAILS,
    SessionStore,
    backfill_share_scope,
    bound_session,
)
from amane.observability import SiteOutcomeKind, SiteOutcomeRecord
from amane.parsing import ContentType
from amane.sources.answered import ANSWERS_INVALID_BEFORE

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

    from amane.db.models import Metadata, Task
    from amane.db.repository import Repository
    from amane.media import ResourceStore

_T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _backfill_state(tmp_path: Path) -> Iterator[None]:
    backfill_run.configure(tmp_path)
    yield
    backfill_run.configure(None)


_ACTORS = CompletenessItem.ACTORS
_SITES = ["dmm", "javdb", "avbase"]


def _hot(required: Iterable[CompletenessItem] = (_ACTORS,), *, sites: Iterable[str] = _SITES, **kw: Any) -> HotSettings:
    """有码: 主路由 dmm / javdb (按需) / 其余, 兜底 avbase."""
    route = [site for site in sites if site != "avbase"]
    scraping = {
        "content_routes": {ContentType.CENSORED: route},
        "content_routes_seen": ScrapingConfig().content_routes_seen,
        "rescue_routes": {ContentType.CENSORED: ["avbase"]},
        "rescue_routes_seen": ScrapingConfig().rescue_routes_seen,
        "site_config": {"javdb": {"on_demand": True}},
        "online_backfill": False,  # 这些用例只看必需项; 可补项另测
        **kw,
    }
    return HotSettings(
        scraping=ScrapingConfig.model_validate(scraping),
        completeness=CompletenessConfig(required=list(required)),
        nfo_import=NfoImportConfig(auto_on_scrape=False),
    )


async def _attach_file(repo: Repository, meta: Metadata) -> None:
    libraries = await repo.list_libraries()
    library = libraries[0] if libraries else await repo.create_library("lib", "/lib")
    assert library.id is not None
    await repo.create_media_file(library.id, path=f"/lib/{meta.number}.mp4", metadata_id=meta.id)


async def _film(repo: Repository, number: str = "ABC-123", *, file: bool = True, **kw: Any) -> Metadata:
    """演员被清空的旧片: 库里只有 dmm 的快照, 快照里没有演员."""
    meta = await repo.upsert_metadata(number=number, title="t", raw={"dmm": {"title": "t", "actors": []}}, **kw)
    assert meta.id is not None
    if file:
        await _attach_file(repo, meta)
    return meta


async def _tasks(repo: Repository) -> list[Task]:
    return await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE])


async def _finish(repo: Repository) -> None:
    await repo.fail_queued_tasks(error="结束")


async def _state(repo: Repository, meta: Metadata) -> CompletenessState:
    assert meta.id is not None
    current = await repo.get_metadata(meta.id)
    assert current is not None
    unchecked = (await repo.unchecked_items([meta.id])).get(meta.id, frozenset())
    state = evaluate(current, unchecked=unchecked)[_ACTORS]
    # SQL 与 Python 同一口径
    missing = await repo.list_metadata_ids(missing_required=[_ACTORS])
    none = await repo.list_metadata_ids(source_none_items=[_ACTORS])
    assert ((meta.id in missing), (meta.id in none)) == (
        state is CompletenessState.MISSING,
        state is CompletenessState.SOURCE_NONE,
    )
    return state


def _outcome(site: str, reason: FailureReason | None, kind: SiteOutcomeKind = SiteOutcomeKind.FAILED) -> Any:
    return SiteOutcomeRecord(site=site, outcome=kind, reason=reason)


@pytest.mark.parametrize(
    ("outcomes", "report", "skips", "expected"),
    [
        ([], [], {}, set()),
        ([_outcome("dmm", None, SiteOutcomeKind.OK)], [], {}, set()),
        # 站里没有这部片: 答复过; 没有原因的失败 = 站点给了空结果
        ([_outcome("dmm", FailureReason.NOT_FOUND)], [], {}, set()),
        # 站没配好 (请求没发出去): 不算答复过
        ([_outcome("x", FailureReason.CRAWLER_UNAVAILABLE)], [], {}, {"x"}),
        ([], [{"site": "avbase", "status": "failed", "reason": "crawler_unavailable"}], {}, {"avbase"}),
        ([_outcome("dmm", None)], [], {}, set()),
        ([_outcome("r18dev:zh_cn", FailureReason.TIMEOUT)], [], {}, {"r18dev"}),
        ([_outcome("javdb", FailureReason.LOGIN_REQUIRED)], [], {}, {"javdb"}),
        ([], [{"site": "avbase", "status": "failed", "reason": "network"}], {}, {"avbase"}),
        ([], [{"site": "avbase", "status": "timeout", "reason": "queue_timeout"}], {}, {"avbase"}),
        ([], [{"site": "avbase", "status": "failed", "reason": None}], {}, set()),
        ([], [{"site": "avbase", "status": "not_found"}], {}, set()),
        ([], [{"site": "avbase", "status": "discarded", "reason": "rescue_conflict"}], {}, set()),
        # 按番号不该问的站不算没答复; 预判别的站会补上而没问的算
        ([], [{"site": "avbase", "status": "skipped", "reason": "number_routing"}], {}, set()),
        ([], [{"site": "javdb", "status": "skipped", "reason": "filled_by_earlier"}], {}, {"javdb"}),
        ([], [{"site": "javdb", "status": "skipped", "reason": "budget_exhausted"}], {}, {"javdb"}),
        ([], [], {"javdb": "on_demand_not_triggered"}, {"javdb"}),
    ],
)
def test_unanswered_sites(outcomes: list[Any], report: list[Any], skips: dict[str, str], expected: set[str]) -> None:
    assert unanswered_sites(outcomes, report, skips) == expected


@pytest.mark.parametrize(
    ("items", "blacklist", "expected"),
    [
        ([_ACTORS], {}, {"dmm", "javdb", "avbase"}),
        # javdb 与 avbase 声明了只补哪些字段, 没有简介
        ([CompletenessItem.PLOT], {}, {"dmm"}),
        ([CompletenessItem.PLOT, _ACTORS], {}, {"dmm", "javdb", "avbase"}),
        ([_ACTORS], {MetadataField.ACTORS: ["javdb"]}, {"dmm", "avbase"}),
        ([], {}, set()),
    ],
)
def test_sites_for(items: list[CompletenessItem], blacklist: dict[Any, Any], expected: set[str]) -> None:
    assert sites_for(_hot(field_blacklist=blacklist), ContentType.CENSORED, items) == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_film_emptied_offline_is_checked_online_before_it_counts_as_source_none(repo: Repository) -> None:
    meta = await _film(repo)
    assert await _state(repo, meta) is CompletenessState.SOURCE_NONE  # 只看快照分不出「没问过」
    hot = _hot()
    assert await queue_online_checks(repo, hot, now=_T0) == 1
    assert await _state(repo, meta) is CompletenessState.MISSING
    (task,) = await _tasks(repo)
    assert task.priority == PRIORITY and task.payload["no_organize"] is True
    assert task.payload["only_sites"] == ["avbase", "javdb"]  # 只点名没答复过的站
    # 还在排队 / 没到间隔都不重复排
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=9)) == 0

    payload = ScrapePayload.model_validate(task.payload)
    await note_online_scrape(repo, hot, meta, payload, outcomes=[], report=[], skip_reasons={}, now=_T0)
    assert await _state(repo, meta) is CompletenessState.SOURCE_NONE
    await _finish(repo)
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=30)) == 0  # 都答复过, 不再问

    # 路由里多了一个站: 重新打开, 只差它
    wider = _hot(sites=[*_SITES, "javstash"])
    assert await queue_online_checks(repo, wider, now=_T0 + timedelta(days=31)) == 1
    assert await _state(repo, meta) is CompletenessState.MISSING
    (check,) = (await repo.online_checks()).values()
    assert check.sites == ["avbase", "dmm", "javdb"] and check.checked_at is None


async def _checked_film(repo: Repository, hot: HotSettings) -> Metadata:
    """缺演员、各站都在 ``_T0`` 核完的片."""
    meta = await _film(repo)
    assert await queue_online_checks(repo, hot, now=_T0) == 1
    (task,) = await _tasks(repo)
    payload = ScrapePayload.model_validate(task.payload)
    await note_online_scrape(repo, hot, meta, payload, outcomes=[], report=[], skip_reasons={}, now=_T0)
    await _finish(repo)
    return meta


@pytest.mark.asyncio(loop_scope="function")
async def test_voided_answer_is_asked_again_once(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 某站在核完之后登记了旧答复作废: 这部片重新列为候选, 重问过就不再列."""
    hot = _hot()
    meta = await _checked_film(repo, hot)
    monkeypatch.setitem(ANSWERS_INVALID_BEFORE, "javdb", _T0 + timedelta(days=1))
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=2)) == 1
    (task,) = await _tasks(repo)
    assert task.payload["only_sites"] == ["javdb"]
    (check,) = (await repo.online_checks()).values()
    assert check.sites == ["avbase", "dmm"] and check.attempts == 1 and check.checked_at is None

    payload = ScrapePayload.model_validate(task.payload)
    stamp = _T0 + timedelta(days=2)
    await note_online_scrape(repo, hot, meta, payload, outcomes=[], report=[], skip_reasons={}, now=stamp)
    await _finish(repo)
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=30)) == 0
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=60)) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_answers_given_after_the_void_moment_stay(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 作废时刻早于核对时刻: 那次答复仍然算数."""
    hot = _hot()
    await _checked_film(repo, hot)
    monkeypatch.setitem(ANSWERS_INVALID_BEFORE, "javdb", _T0 - timedelta(days=1))
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=30)) == 0


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("attempts", [1, MAX_ATTEMPTS], ids=["还有次数", "次数已满"])
@pytest.mark.parametrize("limited", [False, True], ids=["整部刮削时超时", "只补抓别的站"])
async def test_other_scrapes_keep_a_voided_site_pending(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, limited: bool, attempts: int
) -> None:
    """(fork) 作废之后、盘点之前又刮削过: 作废的站这次没答复就仍要补问, 次数重新算."""
    hot = _hot()
    meta = await _checked_film(repo, hot)
    (check,) = (await repo.online_checks()).values()
    check.attempts = attempts
    await repo.save_online_checks([check])
    monkeypatch.setitem(ANSWERS_INVALID_BEFORE, "javdb", _T0 + timedelta(days=1))
    payload = ScrapePayload(number=meta.number, only_sites=["avbase"] if limited else [])
    outcomes = [] if limited else [_outcome("javdb", FailureReason.TIMEOUT)]
    stamp = _T0 + timedelta(days=2)
    await note_online_scrape(repo, hot, meta, payload, outcomes=outcomes, report=[], skip_reasons={}, now=stamp)

    (check,) = (await repo.online_checks()).values()
    assert check.sites == ["avbase", "dmm"] and check.attempts == 0 and check.checked_at is None
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=30)) == 1
    (task,) = await _tasks(repo)
    assert task.payload["only_sites"] == ["javdb"]


@pytest.mark.asyncio(loop_scope="function")
async def test_voided_site_that_answers_is_not_asked_again(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 作废的站在别的刮削里答复了: 记回去, 次数不动."""
    hot = _hot()
    meta = await _checked_film(repo, hot)
    monkeypatch.setitem(ANSWERS_INVALID_BEFORE, "javdb", _T0 + timedelta(days=1))
    payload = ScrapePayload(number=meta.number, only_sites=["javdb"])
    stamp = _T0 + timedelta(days=2)
    await note_online_scrape(repo, hot, meta, payload, outcomes=[], report=[], skip_reasons={}, now=stamp)

    (check,) = (await repo.online_checks()).values()
    assert check.sites == ["avbase", "dmm", "javdb"] and check.attempts == 1 and check.checked_at is not None
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=30)) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_void_moment_not_yet_reached_is_ignored(repo: Repository, monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 作废时刻登记在将来: 到那时之前不重问 (否则重问的答复也早于它, 每轮都再问)."""
    hot = _hot()
    await _checked_film(repo, hot)
    monkeypatch.setitem(ANSWERS_INVALID_BEFORE, "javdb", _T0 + timedelta(days=10))
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=2)) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_unanswered_sites_are_retried_by_name_then_given_up(repo: Repository) -> None:
    meta = await _film(repo)
    hot = _hot()
    failed: dict[str, Any] = {
        "outcomes": [],
        "report": [{"site": "avbase", "status": "failed", "reason": "network"}],
        "skip_reasons": {"javdb": "on_demand_not_triggered"},
    }
    now = _T0
    await note_online_scrape(repo, hot, meta, ScrapePayload(number=meta.number), **failed, now=now)
    assert await _state(repo, meta) is CompletenessState.MISSING
    assert await queue_online_checks(repo, hot, now=now + timedelta(hours=23)) == 0
    for attempt in range(MAX_ATTEMPTS):
        now += timedelta(days=8)
        assert await queue_online_checks(repo, hot, now=now) == 1, attempt
        (task,) = await _tasks(repo)
        assert task.payload["only_sites"] == ["avbase", "javdb"]
        await _finish(repo)
        await note_online_scrape(repo, hot, meta, ScrapePayload.model_validate(task.payload), **failed, now=now)
    assert await _state(repo, meta) is CompletenessState.MISSING
    assert await queue_online_checks(repo, hot, now=now + timedelta(days=8)) == 0
    assert await _state(repo, meta) is CompletenessState.MISSING  # 次数用完停下, 仍是没问到
    assert await queue_online_checks(repo, hot, now=now + timedelta(days=60)) == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_single_site_refetch_completes_the_check(repo: Repository) -> None:
    meta = await _film(repo)
    hot = _hot()
    only = ScrapePayload(number=meta.number, only_sites=["avbase"])
    nothing: dict[str, Any] = {"outcomes": [], "report": [], "skip_reasons": {}}
    await note_online_scrape(repo, hot, meta, only, **nothing, now=_T0)
    assert await repo.online_checks() == {}  # 没有整部问过, 只补一个站不算数
    failed = {**nothing, "report": [{"site": "avbase", "status": "failed", "reason": "network"}]}
    await note_online_scrape(repo, hot, meta, ScrapePayload(number=meta.number), **failed, now=_T0)
    assert await _state(repo, meta) is CompletenessState.MISSING
    await note_online_scrape(repo, hot, meta, only, **failed, now=_T0)
    assert await _state(repo, meta) is CompletenessState.MISSING
    await note_online_scrape(repo, hot, meta, only, **nothing, now=_T0)
    assert await _state(repo, meta) is CompletenessState.MISSING  # 按需站整部刮削时没轮到问, 还差它
    on_demand = ScrapePayload(number=meta.number, only_sites=["javdb"])
    await note_online_scrape(repo, hot, meta, on_demand, **nothing, now=_T0)
    assert await _state(repo, meta) is CompletenessState.SOURCE_NONE


@pytest.mark.asyncio(loop_scope="function")
async def test_filled_locked_discarded_and_switched_off_films_are_left_alone(repo: Repository) -> None:
    hot = _hot()
    full = await repo.upsert_metadata(number="ABC-001", actors=["花子"])
    locked = await _film(repo, "ABC-002", locked_fields=["actors"])
    discarded = await _film(repo, "ABC-003")
    await repo.apply_metadata_discard(discarded.id or 0, DiscardRecord(), [])
    assert missing_required(locked, [_ACTORS]) == []
    await repo.save_online_checks([OnlineCheck(metadata_id=full.id or 0, items=["actors"])])
    assert await queue_online_checks(repo, hot, now=_T0) == 0
    assert await repo.online_checks() == {}  # 补齐的片不留记录
    await _film(repo, "ABC-004")
    assert await queue_online_checks(repo, _hot(rescue_auto_retry=False), now=_T0) == 0
    assert await queue_online_checks(repo, _hot(required=[]), now=_T0) == 0
    assert await queue_online_checks(repo, hot, now=_T0) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_films_over_the_batch_are_marked_and_queued_next_round(repo: Repository) -> None:
    films = [await _film(repo, f"ABC-{i:03d}") for i in range(3)]
    hot = _hot()
    assert await queue_online_checks(repo, hot, now=_T0, limit=2) == 2
    assert [await _state(repo, film) for film in films] == [CompletenessState.MISSING] * 3
    assert await queue_online_checks(repo, hot, now=_T0, limit=2) == 0  # 在途的占着名额
    await _finish(repo)
    assert await queue_online_checks(repo, hot, now=_T0, limit=2) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_items_the_third_stage_never_asks_for_name_the_on_demand_sites(repo: Repository) -> None:
    """片商空着不会触发按需站: 第一次补查就点名."""
    await _film(repo)
    assert await queue_online_checks(repo, _hot([CompletenessItem.STUDIO]), now=_T0) == 1
    (task,) = await _tasks(repo)
    assert task.payload["only_sites"] == ["javdb"]


class _Crawler:
    def __init__(self, result: MediaMetadata | None) -> None:
        self._result = result

    async def fetch(self, query: Any, options: Any = None) -> MediaMetadata | None:
        return self._result


class _Factory:
    def __init__(self, crawlers: dict[str, _Crawler]) -> None:
        self._crawlers = crawlers

    async def get_crawlers(self, names: Iterable[str]) -> dict[str, Any]:
        return {name: self._crawlers[name] for name in names if name in self._crawlers}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("found", [True, False])
async def test_queued_check_runs_through_the_scrape_handler(
    repo: Repository, resource_store: ResourceStore, found: bool
) -> None:
    """库里只有 dmm 快照的旧片: 补查复用它, 问没问过的 javdb; 取到就补上, 没有才算来源没有."""
    base = {"number": "ABC-123", "title": "朝の散歩と夏の約束", "release": "2018-08-19", "runtime": 148}
    meta = await repo.upsert_metadata(
        number="ABC-123", title=base["title"], release="2018-08-19", raw={"dmm": MediaMetadata(**base).model_dump()}
    )
    await _attach_file(repo, meta)
    hot = _hot()
    javdb = MediaMetadata.model_validate({**base, "actors": ["試験花子"]}) if found else None
    handler = ScrapeHandler(
        repo=repo,
        factory=_Factory({"dmm": _Crawler(None), "javdb": _Crawler(javdb), "avbase": _Crawler(None)}),
        resource_store=resource_store,
        pipeline_config=hot,
    )
    assert await queue_online_checks(repo, hot) == 1
    (task,) = await _tasks(repo)
    result = await handler.handle(ScrapePayload.model_validate(task.payload))
    assert result.success is True
    assert await _state(repo, meta) is (CompletenessState.PRESENT if found else CompletenessState.SOURCE_NONE)
    assert len(await repo.online_checks()) == (0 if found else 1)


@pytest.mark.asyncio(loop_scope="function")
async def test_several_missing_optional_items_ask_each_unasked_site_once(repo: Repository) -> None:
    """导演、系列、评分、预告片同缺: 排一次, 只问没答复过的站; 低优先级."""
    meta = await _film(repo)
    hot = _hot(online_backfill=True)
    assert await queue_online_checks(repo, hot, now=_T0) == 1
    (task,) = await _tasks(repo)
    assert task.priority == PRIORITY < -3
    assert task.payload["only_sites"] == ["avbase", "javdb"] and task.payload["backfill"] is True
    (check,) = (await repo.online_checks()).values()
    assert {"directors", "series", "rating", "trailer"} <= set(check.items)
    assert meta.id in await repo.list_metadata_ids(missing_items=[CompletenessItem.DIRECTORS])
    assert meta.id not in await repo.list_metadata_ids(source_none_items=[CompletenessItem.DIRECTORS])  # 还没问


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_yields_to_normal_scrapes_and_skips_films_without_files(repo: Repository) -> None:
    await _film(repo, "ABC-001", file=False)
    hot = _hot()
    assert await queue_online_checks(repo, hot, now=_T0) == 0  # 没有文件: 只记「还没问」
    assert len(await repo.online_checks()) == 1
    await _film(repo, "ABC-002")
    await repo.create_task(TaskType.SCRAPE, ScrapePayload(number="XYZ-001"))
    assert await queue_online_checks(repo, hot, now=_T0) == 0
    await _finish(repo)
    assert await queue_online_checks(repo, hot, now=_T0) == 1


@pytest.mark.parametrize(("used", "queued"), [(0, 2), (3, 0), (1, 1)])
@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_uses_at_most_half_of_a_daily_budget(repo: Repository, used: int, queued: int) -> None:
    """javdb 每天上限 8 次: 补问最多用到 4 次 (一部按 2 次算), 正常刮削已用的也算在内."""
    for number in ("ABC-001", "ABC-002", "ABC-003"):
        await _film(repo, number)
    config = {"javdb": {"on_demand": True, "daily_limit": 8, "hourly_limit": 0}}
    hot = _hot(sites=["dmm", "javdb"], site_config=config, rescue_routes={ContentType.CENSORED: []})
    sessions = SessionStore()
    sessions.sync(hot.scraping.site_config, {"javdb": frozenset({"example.test"})})
    session = sessions.sessions()["javdb"]
    for _ in range(used):
        session.record_hit(sessions.wall_clock())
    assert await queue_online_checks(repo, hot, now=_T0, sessions=sessions) == queued


@pytest.mark.asyncio(loop_scope="function")
async def test_switching_backfill_off_skips_queued_tasks(repo: Repository, resource_store: ResourceStore) -> None:
    await _film(repo)
    assert await queue_online_checks(repo, _hot(online_backfill=True), now=_T0) == 1
    (task,) = await _tasks(repo)
    handler = ScrapeHandler(repo=repo, factory=_Factory({}), resource_store=resource_store, pipeline_config=_hot())
    result = await handler.handle(ScrapePayload.model_validate(task.payload))
    assert result.result is not None and result.result.skipped == "backfill_off"


def test_named_on_demand_site_that_answered_closes_its_failure_row() -> None:
    """点名的按需站不在第三段报告里: 答复了也要记成有答复, 否则失败行永远重试."""
    outcomes = [
        _outcome("javdb", None, SiteOutcomeKind.OK),
        _outcome("hmv", FailureReason.NOT_FOUND),
        _outcome("javlibrary", FailureReason.CLOUDFLARE_CHALLENGE),
        _outcome("dmm", None, SiteOutcomeKind.OK),
    ]
    entries = named_site_answers(["javdb", "hmv", "javlibrary"], outcomes, [])
    assert entries == [{"site": "javdb", "status": "unused"}, {"site": "hmv", "status": "not_found"}]
    # 搜到了页面但没有这部片, 与第三段一样算「查无此片」
    unusable = [_outcome("hmv", FailureReason.NO_USABLE_METADATA)]
    assert named_site_answers(["hmv"], unusable, []) == [{"site": "hmv", "status": "not_found"}]
    assert named_site_answers(["javdb"], outcomes, [{"site": "javdb", "status": "accepted"}]) == []


_NO_RESCUE: dict[ContentType, list[str]] = {ContentType.CENSORED: []}


def _javdb_limit(daily: int | None, hourly: int = 0) -> HotSettings:
    config = {"on_demand": True, "daily_limit": daily, "hourly_limit": hourly}
    return _hot(sites=["dmm", "javdb"], site_config={"javdb": config}, rescue_routes=_NO_RESCUE)


@pytest.mark.parametrize("daily", [0, None])
@pytest.mark.asyncio(loop_scope="function")
async def test_login_site_is_held_to_the_share_the_starter_filled(repo: Repository, daily: int | None) -> None:
    """发起补问的人填了份额 (这里够两部片): 没设每天上限的登录站按它限, 份额记在任务参数里."""
    for number in ("ABC-001", "ABC-002", "ABC-003"):
        await _film(repo, number)
    hot = _javdb_limit(daily)
    configured = hot.scraping.site_config[SiteName.JAVDB].daily_limit  # 账号站没填时设置自己归 0
    sessions = SessionStore()
    sessions.sync(hot.scraping.site_config, {"javdb": frozenset({"example.test"})})
    backfill_run.start(4)
    assert await queue_online_checks(repo, hot, now=_T0, sessions=sessions) == 2
    assert [task.payload["daily_share"] for task in await _tasks(repo)] == [{"javdb": 4}] * 2
    await _finish(repo)

    for _ in range(4):
        sessions.record_request("example.test")  # 正常刮削的请求不占补问的份额
    assert sessions.backfill_sent("javdb") == 0
    with backfill_share_scope({"javdb": 4}):
        for _ in range(4):
            assert sessions.gate("javdb")[0] is None
            sessions.record_request("example.test")
        assert sessions.gate("javdb")[0] == BACKFILL_SHARE_DETAIL  # 份额用完, 这次补问不再发
    assert sessions.gate("javdb")[0] is None  # 正常刮削不受影响
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(hours=1), sessions=sessions) == 0
    assert hot.scraping.site_config[SiteName.JAVDB].daily_limit == configured  # 不改站点设置


def test_share_is_counted_across_the_accounts_of_a_site(tmp_path: Path) -> None:
    """份额按站给: 站点配了几个账号时, 哪个账号发的都算在一起, 重启后也接着算."""
    accounts = {"second": {"cookie": {"_jdb_session": "b"}}}
    site = {"javdb": {"cookie": {"_jdb_session": "a"}, "accounts": accounts}}
    configs = _hot(site_config=site).scraping.site_config
    state = tmp_path / "sessions.json"
    sessions = SessionStore(state_path=state)
    sessions.sync(configs, {"javdb": frozenset({"example.test"})})
    with backfill_share_scope({"javdb": 3}):
        for key in ("javdb", "javdb@second", "javdb@second"):
            assert sessions.gate(key)[0] is None
            token = bound_session.set(key)
            sessions.record_request("example.test")
            bound_session.reset(token)
        assert sessions.backfill_sent("javdb") == 3
        assert [sessions.gate(key)[0] for key in ("javdb", "javdb@second")] == [BACKFILL_SHARE_DETAIL] * 2
    again = SessionStore(state_path=state)
    again.sync(configs, {"javdb": frozenset({"example.test"})})
    assert again.backfill_sent("javdb") == 3


def test_share_used_up_is_not_taken_for_a_site_budget() -> None:
    """单独的标记: 仍算没发请求, 但「预算恢复后补抓」不认它 (否则不带份额再问一遍)."""
    assert BACKFILL_SHARE_DETAIL != BUDGET_EXHAUSTED_DETAIL
    assert BACKFILL_SHARE_DETAIL in SKIP_DETAILS
    assert BACKFILL_SHARE_DETAIL not in SKIP_BASES


@pytest.mark.asyncio(loop_scope="function")
async def test_nothing_is_limited_by_a_share_unless_one_was_filled(repo: Repository) -> None:
    for number in ("ABC-001", "ABC-002", "ABC-003"):
        await _film(repo, number)
    assert ScrapingConfig().online_backfill is False  # 自动补问默认关
    backfill_run.start(None)
    assert await queue_online_checks(repo, _javdb_limit(0), now=_T0) == 3
    assert all("daily_share" not in task.payload for task in await _tasks(repo))


@pytest.mark.asyncio(loop_scope="function")
async def test_optional_items_are_asked_only_while_a_run_or_the_switch_is_on(repo: Repository) -> None:
    await _film(repo)
    hot = _hot()
    assert await queue_online_checks(repo, hot, now=_T0) == 1
    assert [check.items for check in (await repo.online_checks()).values()] == [["actors"]]
    await _finish(repo)
    backfill_run.start(1200)
    assert await queue_online_checks(repo, hot, now=_T0 + timedelta(days=2)) == 1
    (task,) = await _tasks(repo)
    assert task.payload["backfill"] is True and task.payload["daily_share"] == {"javdb": 1200}
    (check,) = (await repo.online_checks()).values()
    assert "directors" in check.items
    backfill_run.stop()
    assert backfill_run.load() is None


@pytest.mark.asyncio(loop_scope="function")
async def test_javlibrary_films_are_counted_as_six_requests(repo: Repository) -> None:
    for number in ("ABC-001", "ABC-002", "ABC-003"):
        await _film(repo, number)
    config = {"javlibrary": {"on_demand": True, "daily_limit": 26, "hourly_limit": 0}}
    hot = _hot(sites=["dmm", "javlibrary"], site_config=config, rescue_routes=_NO_RESCUE)
    assert await queue_online_checks(repo, hot, now=_T0) == 2  # 一半是 13 次, 一部 6 次


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_keeps_the_hourly_limit_without_a_daily_limit(repo: Repository) -> None:
    for number in ("ABC-001", "ABC-002", "ABC-003"):
        await _film(repo, number)
    assert await queue_online_checks(repo, _javdb_limit(0, hourly=4), now=_T0) == 1


def test_on_demand_sites_can_be_asked_for_a_rating() -> None:
    """(fork) javdb / javlibrary 声明了只补哪些字段, 缺评分时照样问它们."""
    limits = online_check._field_limits()
    assert "score" in limits["javdb"]
    assert "score" in limits["javlibrary"]
    assert "score" not in limits["wayback_mgstage"]


@pytest.mark.asyncio
async def test_sites_the_crawler_would_skip_are_not_named(repo: Repository) -> None:
    """(fork) wayback_official 的 ``accepts`` 不收这个番号 (点名问也不发请求): 不排, 也不挡核完."""
    hot = _hot(
        [CompletenessItem.THUMB],
        sites=["dmm"],
        rescue_routes={ContentType.CENSORED: ["wayback_official"]},
    )
    skipped = await _film(repo, "CLO-292")
    assert skipped.id is not None
    accepted = await _film(repo, "SSIS-960")  # Will 集团系列: 有官网原网址
    assert accepted.id is not None

    assert await queue_online_checks(repo, hot, now=_T0) == 1
    (task,) = await _tasks(repo)
    assert task.payload is not None
    assert (task.payload["number"], task.payload["only_sites"]) == ("SSIS-960", ["wayback_official"])
    check = (await repo.online_checks([skipped.id]))[skipped.id]
    assert check.checked_at is not None


@pytest.mark.asyncio
async def test_film_with_a_task_already_queued_for_the_site_is_not_queued_again(repo: Repository) -> None:
    hot = _hot()
    await _film(repo)
    await repo.create_tasks(
        TaskType.SCRAPE,
        [ScrapePayload(number="abc-123", content_type=ContentType.CENSORED, only_sites=["javdb"])],
        priority=PRIORITY,
    )

    assert await queue_online_checks(repo, hot, now=_T0) == 0
    assert len(await _tasks(repo)) == 1
