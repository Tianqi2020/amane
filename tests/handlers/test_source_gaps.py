"""(fork) 「暂时找不到」: 判定、盘点、自动再试 (不连网, 全部用库里造的记录)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import pytest
import pytest_asyncio

from amane.aggregate.models import FetchAttempt
from amane.config import HotSettings, NfoImportConfig, ScrapingConfig
from amane.config.manager import CompletenessConfig
from amane.db.completeness import CompletenessState, evaluate
from amane.db.models import TaskStatus
from amane.db.online_check_models import OnlineCheck
from amane.db.rescue_failure_models import RescueFailure
from amane.enums import CompletenessItem, TaskType
from amane.handlers import backfill_run, source_gaps
from amane.handlers.source_gap_classify import (
    FAILED,
    NOSOURCE,
    PARTIAL,
    PENDING,
    FilmFacts,
    ItemGap,
    SiteResult,
    UrlResult,
    classify,
)
from amane.handlers.source_gaps import (
    MAX_TIMER_RETRIES,
    _merge_row,
    address_held_until,
    failed_due_at,
    failed_targets,
    queue_source_gap_retries,
    retry_all,
    scan_source_gaps,
    timer_interval,
)
from amane.net.recording import clear_exit, last_exit, note_exit, safe_exit_label, take_exit
from amane.parsing import ContentType
from amane.sources import runtime as sources_runtime
from amane.sources.answered import SiteAnswer, load_movie_answers
from amane.sources.store import SourcesStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator
    from pathlib import Path

    from amane.db.models import Metadata
    from amane.db.repository import Repository

_NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
_ACTORS = CompletenessItem.ACTORS
_DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def _backfill_state(tmp_path: Path) -> Iterator[None]:
    backfill_run.configure(tmp_path)
    yield
    backfill_run.configure(None)


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    found = SourcesStore(tmp_path / "sources.db")
    previous = sources_runtime.get_store()
    sources_runtime.set_store(found)
    yield found
    sources_runtime.set_store(previous)
    await found.close()


def _hot(sites: Iterable[str] = ("dmm",), required: Iterable[CompletenessItem] = (_ACTORS,), **kw: Any) -> HotSettings:
    scraping = {
        "content_routes": {ContentType.CENSORED: list(sites)},
        "content_routes_seen": ScrapingConfig().content_routes_seen,
        "rescue_routes": {ContentType.CENSORED: []},
        "rescue_routes_seen": ScrapingConfig().rescue_routes_seen,
        "online_backfill": False,
        "rescue_auto_retry": True,
        "download_resources": [],
        **kw,
    }
    return HotSettings(
        scraping=ScrapingConfig.model_validate(scraping),
        completeness=CompletenessConfig(required=list(required)),
        nfo_import=NfoImportConfig(auto_on_scrape=False),
    )


async def _film(repo: Repository, number: str = "ABC-123", **kw: Any) -> Metadata:
    values = {"release": "2020-01-01", "title": "t", "raw": {"dmm": {"title": "t", "actors": []}}, **kw}
    meta = await repo.upsert_metadata(number=number, **values)
    libraries = await repo.list_libraries()
    library = libraries[0] if libraries else await repo.create_library("lib", "/lib")
    assert library.id is not None
    await repo.create_media_file(library.id, path=f"/lib/{number}.mp4", metadata_id=meta.id)
    return meta


async def _answered(store: SourcesStore, *sites: str, number: str = "ABC-123", at: datetime = _NOW - _DAY) -> None:
    await store.record_observations(
        subject_kind="movie",
        subject_key=number,
        observations=[],
        attempts=[FetchAttempt(key=site, outcome="miss", fetched_at=at, reason="not_found") for site in sites],
    )


async def _tasks(repo: Repository) -> list[dict[str, Any]]:
    tasks = await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE])
    return [dict(t.payload or {}) for t in tasks]


async def _row(repo: Repository, meta: Metadata, item: CompletenessItem = _ACTORS):
    assert meta.id is not None
    return {r.item: r for r in await repo.source_gaps([meta.id])}.get(str(item))


def test_exit_label_keeps_names_only() -> None:
    assert safe_exit_label("tokyo") == "tokyo"
    assert safe_exit_label("东京家宽") == "东京家宽"
    for bad in ("http://127.0.0.1:1", "user@host", "10.0.0.1", "host:8080", "a/b", "x" * 61):
        assert safe_exit_label(bad) is None
    clear_exit()
    note_exit("https://a.test/x.jpg", "tokyo")
    assert last_exit() == "tokyo"
    assert take_exit("https://a.test/x.jpg") == "tokyo"
    assert take_exit("https://a.test/x.jpg") is None


@pytest.mark.asyncio
async def test_classify_states(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo)
    hot = _hot(("dmm", "javbus"))

    async def judge(item: CompletenessItem = _ACTORS) -> str:
        answers = (await load_movie_answers(store, ["ABC-123"])).get("ABC-123", {})
        facts = FilmFacts(meta, answers=answers, fetches={}, usable=set(), placeholders=set(), check=None, rescue={})
        return classify(facts, hot, downloaded=(), backfill=False, now=_NOW)[item].state

    await _answered(store, "dmm")
    # 必需项还有站没问过: 补问会去问; 可补项没人会自动问: 「还有站没问」
    assert await judge() == PENDING
    assert await judge(CompletenessItem.THUMB) == PARTIAL
    await _answered(store, "javbus")
    assert await judge() == NOSOURCE
    await store.record_observations(
        subject_kind="movie",
        subject_key="ABC-123",
        observations=[],
        attempts=[FetchAttempt(key="javbus", outcome="error", fetched_at=_NOW, reason="network")],
    )
    assert await judge() in (NOSOURCE, FAILED)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("number", "runtime", "listed"),
    [
        ("ABC-123", 120, True),  # MGS 前缀的番号, 文件片长与已取到的片长对不上
        ("ABC-123", 61, False),  # 对得上: 引擎不请存档站
        ("VDD-001", 120, False),  # 不归 MGS
    ],
)
async def test_archive_of_mgs_is_listed_only_when_the_engine_would_ask_it(
    repo: Repository, store: SourcesStore, number: str, runtime: int, listed: bool
) -> None:
    """(Q295) 点了名但引擎一定跳过的 ``wayback_mgstage`` 不列为候选."""
    meta = await _film(repo, number, raw={"dmm": {"title": "t", "runtime": runtime}})
    assert meta.id is not None
    for media in await repo.get_media_by_metadata_id(meta.id):
        assert media.id is not None
        await repo.update_media_file(media.id, duration=3600.0)
    hot = _hot(
        ("dmm",),
        required=(CompletenessItem.PLOT,),
        rescue_routes={ContentType.CENSORED: ["wayback_mgstage"]},
    )
    summary = await scan_source_gaps(repo, hot, store=store, ids=[meta.id], now=_NOW, dry_run=True)
    sites = {s.site for s in summary.films[meta.id].gaps[CompletenessItem.PLOT].sites}
    assert ("wayback_mgstage" in sites) is listed


@pytest.mark.asyncio
async def test_sites_the_crawler_would_skip_do_not_count(repo: Repository, store: SourcesStore) -> None:
    """(fork, Q625) 爬虫不收这个番号的站 (点名问也不发请求) 不算「能给这一项的站」: 其余站都答过没有就是「暂时找不到」."""
    meta = await _film(repo, "CLO-292", raw={"dmm": {"title": "t"}})
    assert meta.id is not None
    await _answered(store, "dmm", number="CLO-292")
    hot = _hot(
        ("dmm",),
        required=(CompletenessItem.THUMB,),
        rescue_routes={ContentType.CENSORED: ["wayback_official"]},
    )
    summary = await scan_source_gaps(repo, hot, store=store, ids=[meta.id], now=_NOW, dry_run=True)
    gap = summary.films[meta.id].gaps[CompletenessItem.THUMB]
    assert gap.state == NOSOURCE
    assert "wayback_official" not in {s.site for s in gap.sites}
    assert "wayback_official" not in {site for site, _version in gap.considered}


@pytest.mark.asyncio
async def test_first_scan_records_without_queueing(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo)
    await _answered(store, "dmm")
    hot = _hot()
    assert await queue_source_gap_retries(repo, hot, now=_NOW) == 0
    row = await _row(repo, meta)
    assert row is not None and row.state == NOSOURCE and row.auto_retries == 0
    assert await _tasks(repo) == []
    # 删表重扫结果相同
    await repo.delete_source_gaps([(row.metadata_id, row.item)])
    await scan_source_gaps(repo, hot, store=store, now=_NOW)
    again = await _row(repo, meta)
    assert again is not None and (again.state, again.kind, again.considered) == (row.state, row.kind, row.considered)


@pytest.mark.asyncio
async def test_new_source_is_retried_once(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo)
    await _answered(store, "dmm")
    await queue_source_gap_retries(repo, _hot(), now=_NOW)
    wider = _hot(("dmm", "javbus"))
    assert await queue_source_gap_retries(repo, wider, now=_NOW) == 1
    (task,) = await _tasks(repo)
    assert task["only_sites"] == ["javbus"] and task["no_organize"] is True
    row = await _row(repo, meta)
    assert row is not None and row.last_retry_cause == "new_source" and row.auto_retries == 0
    await repo.fail_queued_tasks(error="结束")
    assert await queue_source_gap_retries(repo, wider, now=_NOW) == 0


@pytest.mark.asyncio
async def test_timer_retry_stops_at_the_limit(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo)
    hot = _hot()
    await _answered(store, "dmm")
    now = _NOW
    await queue_source_gap_retries(repo, hot, now=now)
    for turn in range(MAX_TIMER_RETRIES + 2):
        now += 61 * _DAY
        await _answered(store, "dmm", at=now - _DAY)
        queued = await queue_source_gap_retries(repo, hot, now=now)
        assert queued == (1 if turn < MAX_TIMER_RETRIES else 0), turn
        await repo.fail_queued_tasks(error="结束")
    row = await _row(repo, meta)
    assert row is not None and row.auto_retries == MAX_TIMER_RETRIES
    # 次数用完以后, 新来源照样再试
    assert await queue_source_gap_retries(repo, _hot(("dmm", "javbus")), now=now) == 1


@pytest.mark.asyncio
async def test_switches_off_means_record_only(repo: Repository, store: SourcesStore) -> None:
    await _film(repo)
    await _answered(store, "dmm")
    off = _hot(rescue_auto_retry=False)
    await queue_source_gap_retries(repo, off, now=_NOW)
    assert await queue_source_gap_retries(repo, _hot(("dmm", "javbus"), rescue_auto_retry=False), now=_NOW) == 0
    assert await _tasks(repo) == []


@pytest.mark.asyncio
async def test_retry_all_is_paced_by_the_queue(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo)
    await _answered(store, "dmm")
    hot = _hot()
    # 只估算: 还没盘点过的库, 估算也不写 source_gaps
    estimate = await retry_all(repo, hot, None, store=store, dry_run=True, now=_NOW)
    assert (estimate.films, estimate.requests) == (1, {"dmm": 2})
    assert await _row(repo, meta) is None
    await scan_source_gaps(repo, hot, store=store, now=_NOW)
    estimate = await retry_all(repo, hot, None, store=store, dry_run=True, now=_NOW)
    assert (estimate.films, estimate.requests) == (1, {"dmm": 2})
    row = await _row(repo, meta)
    assert row is not None and row.last_retry_cause is None
    await retry_all(repo, hot, None, store=store, dry_run=False, now=_NOW)
    assert await queue_source_gap_retries(repo, hot, now=_NOW) == 1
    (task,) = await _tasks(repo)
    assert task["recheck_misses"] is True and task["only_sites"] == ["dmm"]
    row = await _row(repo, meta)
    assert row is not None and row.auto_retries == 0 and row.last_retry_cause == "manual"


@pytest.mark.asyncio
async def test_found_value_closes_the_row(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo)
    await _answered(store, "dmm")
    hot = _hot()
    await scan_source_gaps(repo, hot, store=store, now=_NOW)
    await repo.upsert_metadata(number="ABC-123", actors=["甲"], raw={"dmm": {"title": "t", "actors": ["甲"]}})
    await scan_source_gaps(repo, hot, store=store, now=_NOW)
    row = await _row(repo, meta)
    assert row is None or row.state == "found"


async def _failed(store: SourcesStore, site: str, at: datetime, number: str = "ABC-123") -> None:
    await store.record_observations(
        subject_kind="movie",
        subject_key=number,
        observations=[],
        attempts=[FetchAttempt(key=site, outcome="error", fetched_at=at, reason="network")],
    )


@pytest.mark.asyncio
async def test_temporary_failure_backs_off_1_6_24_hours(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo, raw={"javbus": {"title": "t", "actors": []}})
    hot = _hot()
    now = _NOW
    await _failed(store, "dmm", now)
    assert await queue_source_gap_retries(repo, hot, now=now) == 0
    row = await _row(repo, meta)
    assert row is not None and (row.state, row.failed_retries) == ("waiting", 0)
    for turn, hours in enumerate((1, 6, 24)):
        assert await queue_source_gap_retries(repo, hot, now=now + timedelta(hours=hours, minutes=-1)) == 0, turn
        now += timedelta(hours=hours)
        assert await queue_source_gap_retries(repo, hot, now=now) == 1, turn
        assert (await _tasks(repo))[0]["only_sites"] == ["dmm"]
        await repo.fail_queued_tasks(error="结束")
        await _failed(store, "dmm", now)
    row = await _row(repo, meta)
    assert row is not None and (row.failed_retries, row.auto_retries) == (3, 0)
    # 三档用完: 不再按时间排; 新来源照样再试
    assert await queue_source_gap_retries(repo, hot, now=now + 90 * _DAY) == 0
    assert await queue_source_gap_retries(repo, _hot(("dmm", "javdb")), now=now + 90 * _DAY) == 1
    await repo.fail_queued_tasks(error="结束")
    # 重新得到明确答复: 归零
    await _answered(store, "dmm", "javdb", at=now + 91 * _DAY)
    await scan_source_gaps(repo, hot, store=store, now=now + 91 * _DAY)
    row = await _row(repo, meta)
    assert row is not None and (row.state, row.failed_retries) == (NOSOURCE, 0)


def test_found_item_failing_again_gets_a_new_row() -> None:
    from amane.db.models import Metadata
    from amane.db.source_gap_models import SourceGap

    old = SourceGap(
        metadata_id=1, item=str(_ACTORS), state="found", classified_at=_NOW, resolved_at=_NOW, failed_retries=3
    )
    meta = Metadata(id=1, number="ABC-123", raw={})

    row = _merge_row(old, 1, ItemGap(_ACTORS, FAILED), meta, _NOW + _DAY)

    assert row is not None
    assert (row.state, row.failed_retries, row.resolved_at, row.classified_at) == ("waiting", 0, None, _NOW + _DAY)


@pytest.mark.asyncio
async def test_challenged_site_is_not_counted(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo, raw={"javbus": {"title": "t", "actors": []}})
    hot = _hot()
    await store.record_observations(
        subject_kind="movie",
        subject_key="ABC-123",
        observations=[],
        attempts=[FetchAttempt(key="dmm", outcome="error", fetched_at=_NOW, reason="cloudflare_challenge")],
    )
    assert await queue_source_gap_retries(repo, hot, now=_NOW) == 0

    assert await queue_source_gap_retries(repo, hot, now=_NOW + timedelta(hours=2)) == 0

    row = await _row(repo, meta)
    assert row is not None and (row.failed_retries, row.last_retry_at) == (0, None)


def _waiting_row() -> Any:
    from amane.db.source_gap_models import SourceGap

    return SourceGap(metadata_id=1, item=str(_ACTORS), state="waiting", classified_at=_NOW)


class _History:
    def __init__(self, histories: dict[str, list[dict[str, Any]]]) -> None:
        self._histories = histories

    async def resource_fetch_history(self, url: str) -> list[dict[str, Any]]:
        return self._histories.get(url, [])


def _unreachable(at: datetime) -> dict[str, Any]:
    return {
        "outcome": "http_error",
        "http_status": None,
        "detail": {"download": "failed"},
        "fetched_at": at.isoformat(),
    }


@pytest.mark.asyncio
async def test_address_hold_delays_a_download_only_retry() -> None:
    urls = ["https://a.test/1.jpg", "https://a.test/2.jpg"]
    gap = ItemGap(CompletenessItem.THUMB, FAILED, urls=[UrlResult(u, "transient", "error", at=_NOW) for u in urls])
    # 连不上 7 天内反复过几轮的地址, 放行时刻晚于 1 小时这一档
    long_wait = [_unreachable(_NOW - timedelta(days=n)) for n in (30, 20, 10, 0)]
    held = await address_held_until(cast("SourcesStore", _History(dict.fromkeys(urls, long_wait))), gap, _NOW)
    assert held is not None and held > _NOW + timedelta(hours=1)
    assert failed_due_at(_waiting_row(), gap, held=held) == held
    # 有一个地址现在就能取: 不推迟
    one_free = cast("SourcesStore", _History({urls[0]: long_wait}))
    assert await address_held_until(one_free, gap, _NOW) is None
    assert failed_due_at(_waiting_row(), gap) == _NOW + timedelta(hours=1)
    # 预告片不走图片的再试间隔
    trailer = ItemGap(CompletenessItem.TRAILER, FAILED, urls=gap.urls)
    assert (
        await address_held_until(cast("SourcesStore", _History(dict.fromkeys(urls, long_wait))), trailer, _NOW) is None
    )


def test_due_time_only_counts_what_is_retried_here() -> None:
    gap = ItemGap(
        _ACTORS,
        FAILED,
        sites=[SiteResult("dmm", "failed", _NOW), SiteResult("javdb", "failed", _NOW + _DAY)],
        considered=[["dmm", ""], ["javdb", ""]],
    )
    hour = timedelta(hours=1)
    assert failed_due_at(_waiting_row(), gap, rescue={"javdb"}) == _NOW + hour
    assert failed_due_at(_waiting_row(), gap) == _NOW + _DAY + hour
    assert failed_due_at(_waiting_row(), gap, rescue={"dmm", "javdb"}) is None


@pytest.mark.parametrize(
    ("row_keys", "image_limit", "queued"),
    [({"dmm"}, 20, 0), (set(), 20, 1), (set(), 0, 0)],
    ids=["nothing_to_record", "download_only_row", "image_limit"],
)
@pytest.mark.asyncio
async def test_no_download_task_while_the_sites_are_paused(
    repo: Repository,
    store: SourcesStore,
    monkeypatch: pytest.MonkeyPatch,
    row_keys: set[str],
    image_limit: int,
    queued: int,
) -> None:
    await _film(repo, raw={"javbus": {"title": "t", "actors": []}})
    await _failed(store, "dmm", _NOW)
    monkeypatch.setattr(source_gaps.SiteAllowance, "take", lambda self, site: False)
    monkeypatch.setattr(
        source_gaps,
        "_plan_retry",
        lambda film, now, asked: source_gaps.RetryPlan(
            "timer", sites={"dmm"}, rows={str(_ACTORS): set(row_keys)}, redownload=True
        ),
    )

    assert await queue_source_gap_retries(repo, _hot(), now=_NOW, image_limit=image_limit) == queued


def test_dead_address_counts_as_no_source() -> None:
    from amane.db.models import Metadata

    meta = Metadata(number="ABC-123", thumb_urls=["https://a.test/x.jpg"], raw={})
    states = evaluate(meta, downloaded=(CompletenessItem.THUMB,), usable=set(), dead={CompletenessItem.THUMB})
    assert states[CompletenessItem.THUMB] is CompletenessState.SOURCE_NONE
    assert evaluate(meta, downloaded=(CompletenessItem.THUMB,), usable=set())[CompletenessItem.THUMB] is (
        CompletenessState.MISSING
    )


def test_timer_interval_follows_existing_numbers() -> None:
    assert timer_interval("no_url", "2020-01-01", _NOW).days == 60
    assert timer_interval("no_url", "2026-12-01", _NOW).days == 3
    assert timer_interval("dead_urls", "2020-01-01", _NOW).days == 30
    assert timer_interval("dead_urls", None, _NOW).days == 3


def test_temporary_failure_targets() -> None:
    gap = ItemGap(
        CompletenessItem.TRAILER,
        FAILED,
        sites=[SiteResult("dmm", "failed"), SiteResult("javdb", "not_sent"), SiteResult("javbus", "url_failed")],
        considered=[["dmm", ""], ["javdb", ""], ["javbus", ""]],
    )
    # 有兜底失败记录的站归兜底补抓; 地址下载暂时失败的只重下, 不重问站
    assert failed_targets(gap, {"javdb"}) == ({"dmm"}, True)


_PLOT = CompletenessItem.PLOT


async def _nfo_plot_film(repo: Repository, number: str = "ABC-123") -> Metadata:
    return await _film(
        repo, number, plot="旧简介", field_sources={"plot": "local_nfo"}, raw={"local_nfo": {"plot": "旧简介"}}
    )


@pytest.mark.asyncio
async def test_plot_from_legacy_nfo_is_asked_online(repo: Repository, store: SourcesStore) -> None:
    meta = await _nfo_plot_film(repo)
    await _film(repo, "ABC-124", plot="网上简介", field_sources={"plot": "dmm"})
    assert meta.id is not None
    hot = _hot(required=(_PLOT,))
    assert await queue_source_gap_retries(repo, hot, now=_NOW) == 1
    (task,) = await _tasks(repo)
    assert task["number"] == "ABC-123" and task["only_sites"] == ["dmm"] and task["no_organize"] is True
    row = await _row(repo, meta, _PLOT)
    assert row is not None and row.state == PARTIAL and row.last_retry_cause == "new_source"
    # 完整度口径不变: 旧 NFO 兜底的简介照旧算「有」
    assert evaluate(meta)[_PLOT] is CompletenessState.PRESENT
    assert meta.id not in await repo.list_metadata_ids(missing_items=[_PLOT])
    await repo.fail_queued_tasks(error="结束")
    # 答复了「没有」且还在有效期内: 不再问
    await _answered(store, "dmm", at=_NOW)
    assert await queue_source_gap_retries(repo, hot, now=_NOW + _DAY) == 0
    row = await _row(repo, meta, _PLOT)
    assert row is not None and row.state == NOSOURCE


@pytest.mark.asyncio
async def test_plot_from_legacy_nfo_respects_a_valid_miss(repo: Repository, store: SourcesStore) -> None:
    await _nfo_plot_film(repo)
    await _answered(store, "dmm")
    assert await queue_source_gap_retries(repo, _hot(required=(_PLOT,)), now=_NOW) == 0
    assert await _tasks(repo) == []


@pytest.mark.asyncio
async def test_plot_from_legacy_nfo_voided_miss_is_asked_again(repo: Repository, store: SourcesStore) -> None:
    await _nfo_plot_film(repo)
    await _answered(store, "dmm", at=datetime(2026, 12, 1, tzinfo=UTC))
    assert await queue_source_gap_retries(repo, _hot(required=(_PLOT,)), now=_NOW) == 1


@pytest.mark.asyncio
async def test_online_plot_closes_the_legacy_nfo_row(repo: Repository, store: SourcesStore) -> None:
    meta = await _nfo_plot_film(repo)
    hot = _hot(required=(_PLOT,))
    await scan_source_gaps(repo, hot, store=store, now=_NOW)
    await repo.upsert_metadata(
        number="ABC-123",
        plot="网上简介",
        field_sources={"plot": "dmm"},
        raw={"local_nfo": {"plot": "旧简介"}, "dmm": {"plot": "网上简介"}},
    )
    await scan_source_gaps(repo, hot, store=store, now=_NOW + _DAY)
    row = await _row(repo, meta, _PLOT)
    assert row is not None and row.state == "found" and row.resolved_by == "dmm"


@pytest.mark.asyncio
async def test_an_unconfigured_site_is_a_failure_not_a_missing_film(repo: Repository, store: SourcesStore) -> None:
    meta = await _film(repo)
    await _answered(store, "dmm")
    await store.record_observations(
        subject_kind="movie",
        subject_key="ABC-123",
        observations=[],
        attempts=[FetchAttempt(key="javbus", outcome="error", fetched_at=_NOW, reason="crawler_unavailable")],
    )
    answers = (await load_movie_answers(store, ["ABC-123"])).get("ABC-123", {})
    facts = FilmFacts(meta, answers=answers, fetches={}, usable=set(), placeholders=set(), check=None, rescue={})
    gap = classify(facts, _hot(("dmm", "javbus")), downloaded=(), backfill=False, now=_NOW)[_ACTORS]
    assert gap.state == FAILED and {s.site: s.outcome for s in gap.sites}["javbus"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["not_found", "mismatch", "snapshot", "online_check"])
@pytest.mark.parametrize(("reason", "outcome"), [("network", "failed"), ("cooldown", "not_sent")])
async def test_an_open_failure_is_not_a_missing_source(
    repo: Repository, store: SourcesStore, answer: str, reason: str, outcome: str
) -> None:
    """(Q333) 这个站有没结的失败时不判「来源没有」: 不管此前是查无、认错片、空页还是补问过."""
    snapshot: dict[str, Any] = {"raw": {"dmm": {"title": "t", "actors": []}, "javbus": {"title": "t"}}}
    meta = await _film(repo, **(snapshot if answer == "snapshot" else {}))
    await _answered(store, "dmm")
    answers = dict((await load_movie_answers(store, ["ABC-123"])).get("ABC-123", {}))
    if answer == "not_found":
        answers["javbus"] = SiteAnswer(miss_at=_NOW - _DAY)
    elif answer == "mismatch":
        answers["javbus"] = SiteAnswer(no_at=_NOW - _DAY)
    assert meta.id is not None
    asked = OnlineCheck(metadata_id=meta.id, sites=["javbus"], checked_at=_NOW - _DAY)
    check = asked if answer == "online_check" else None
    row = RescueFailure(metadata_id=meta.id, site="javbus", status="failed", reason=reason, last_failed_at=_NOW)

    def judge(rescue: dict[str, RescueFailure]) -> tuple[str, str]:
        facts = FilmFacts(
            meta, answers=answers, fetches={}, usable=set(), placeholders=set(), check=check, rescue=rescue
        )
        gap = classify(facts, _hot(("dmm", "javbus")), downloaded=(), backfill=False, now=_NOW)[_ACTORS]
        return gap.state, {s.site: s.outcome for s in gap.sites}["javbus"]

    assert judge({"javbus": row}) == (FAILED, outcome)
    row.resolved_at = _NOW
    assert judge({"javbus": row})[0] == NOSOURCE


@pytest.mark.asyncio
async def test_scan_yields_between_films(
    repo: Repository, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Q354) 全库盘点的归类是纯 CPU: 部与部之间要让出事件循环, 否则上万部时接口几十秒没有应答."""
    for n in range(5):
        await _film(repo, f"ABC-{n:03d}")
    order: list[str] = []
    real = source_gaps.classify

    def classify_and_note(*args: Any, **kwargs: Any) -> Any:
        order.append("film")
        asyncio.get_running_loop().call_soon(order.append, "loop")
        return real(*args, **kwargs)

    monkeypatch.setattr(source_gaps, "classify", classify_and_note)
    await scan_source_gaps(repo, _hot(), store=store, now=_NOW)
    assert order == ["film", "loop"] * 5


@pytest.mark.parametrize("reason", ["rate_limited", "cloudflare_challenge"])
@pytest.mark.asyncio
async def test_blocked_primary_site_is_retried_with_online_backfill_off(
    repo: Repository, store: SourcesStore, reason: str
) -> None:
    """(fork, Q286) 主路由站撞 429 / 人机验证、缺项补问关着时, 过一阵照样自动重试 (清单 E-15)."""
    await _film(repo, raw={"javbus": {"title": "t", "actors": []}})
    hot = _hot(online_backfill=False)
    await store.record_observations(
        subject_kind="movie",
        subject_key="ABC-123",
        observations=[],
        attempts=[FetchAttempt(key="dmm", outcome="error", fetched_at=_NOW, reason=reason)],
    )
    await queue_source_gap_retries(repo, hot, now=_NOW)

    assert await queue_source_gap_retries(repo, hot, now=_NOW + 2 * _DAY) == 1
    assert (await _tasks(repo))[0]["only_sites"] == ["dmm"]
