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
from amane.db.repos.processing_holds import HoldEntry
from amane.enums import CompletenessItem, MetadataField, TaskType
from amane.handlers import ScrapeHandler, ScrapePayload
from amane.handlers.online_check import (
    MAX_ATTEMPTS,
    PRIORITY,
    missing_required,
    note_online_scrape,
    queue_online_checks,
    sites_for,
    unanswered_sites,
)
from amane.net.errors import FailureReason
from amane.observability import SiteOutcomeKind, SiteOutcomeRecord
from amane.parsing import ContentType

if TYPE_CHECKING:
    from collections.abc import Iterable

    from amane.db.models import Metadata, Task
    from amane.db.repository import Repository
    from amane.media import ResourceStore

_T0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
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
        **kw,
    }
    return HotSettings(
        scraping=ScrapingConfig.model_validate(scraping),
        completeness=CompletenessConfig(required=list(required)),
        nfo_import=NfoImportConfig(auto_on_scrape=False),
    )


async def _film(repo: Repository, number: str = "ABC-123", **kw: Any) -> Metadata:
    """演员被清空的旧片: 库里只有 dmm 的快照, 快照里没有演员."""
    meta = await repo.upsert_metadata(number=number, title="t", raw={"dmm": {"title": "t", "actors": []}}, **kw)
    assert meta.id is not None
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
        # 站里没有这部片、来源没装: 答复过; 没有原因的失败 = 站点给了空结果
        ([_outcome("dmm", FailureReason.NOT_FOUND), _outcome("x", FailureReason.CRAWLER_UNAVAILABLE)], [], {}, set()),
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
    assert "only_sites" not in task.payload and "fresh_sites" not in task.payload  # 问谁由第三段按触发条件定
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
        assert task.payload["fresh_sites"] == ["javdb"]  # 上次没轮到问的按需站点名去问
        await _finish(repo)
        await note_online_scrape(repo, hot, meta, ScrapePayload.model_validate(task.payload), **failed, now=now)
    assert await _state(repo, meta) is CompletenessState.MISSING
    assert await queue_online_checks(repo, hot, now=now + timedelta(days=8)) == 0
    assert await _state(repo, meta) is CompletenessState.SOURCE_NONE  # 次数用完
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
    assert await queue_online_checks(repo, _hot(required=[CompletenessItem.RATING]), now=_T0) == 0
    assert await queue_online_checks(repo, hot, now=_T0) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_held_film_is_not_asked_nor_counted(repo: Repository) -> None:
    held = await _film(repo)
    await repo.add_processing_holds([HoldEntry(held.number)], initialize=True)
    for week in range(MAX_ATTEMPTS + 1):
        assert await queue_online_checks(repo, _hot(), now=_T0 + timedelta(days=7 * week)) == 0
    assert [(c.attempts, c.checked_at) for c in (await repo.online_checks()).values()] == [(0, None)]
    assert await _state(repo, held) is CompletenessState.MISSING


@pytest.mark.asyncio(loop_scope="function")
async def test_films_over_the_batch_are_marked_and_queued_next_round(repo: Repository) -> None:
    films = [await _film(repo, f"ABC-{i:03d}") for i in range(3)]
    hot = _hot()
    assert await queue_online_checks(repo, hot, now=_T0, limit=2) == 2
    assert [await _state(repo, film) for film in films] == [CompletenessState.MISSING] * 3
    assert await queue_online_checks(repo, hot, now=_T0, limit=2) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_items_the_third_stage_never_asks_for_name_the_on_demand_sites(repo: Repository) -> None:
    """片商空着不会触发按需站: 第一次补查就点名."""
    await _film(repo)
    assert await queue_online_checks(repo, _hot([CompletenessItem.STUDIO]), now=_T0) == 1
    (task,) = await _tasks(repo)
    assert task.payload["fresh_sites"] == ["javdb"]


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
