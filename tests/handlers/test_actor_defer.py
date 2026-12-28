"""演员刮削里按账号限速的站 (javdb) 排队过久先放一边、稍后补抓 (台账 Q218)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from amane.concurrency.priority import task_priority
from amane.config import ActorScrapingConfig, HotSettings, SiteConfig
from amane.crawlers.actor import ActorCrawler, ActorFetcher, ActorMetadata
from amane.crawlers.actor.sites.javdb import JavDBActorCrawler
from amane.crawlers.queue_clock import QueueClock, queue_wait
from amane.db.models import FacetKind, Task, TaskStatus, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_defer import (
    QUEUE_CAP_DETAIL,
    cap_for,
    deferred_followups,
    fetch_with_queue_cap,
)
from amane.handlers.actor_scrape import ActorScrapeHandler
from amane.handlers.models import ActorScrapePayload, ActorScrapeResult
from amane.handlers.protocol import TaskResult
from amane.net.errors import SourceError
from amane.observability.models import SiteOutcomeKind
from amane.observability.recorder import Recorder
from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from amane.crawlers.base import CrawlerProfile
    from amane.db.repository import Repository


class _Fake:
    def __init__(self, meta: ActorMetadata | None, *, queue: float = 0.0, work: float = 0.0):
        self._meta = meta
        self._queue = queue
        self._work = work
        self.calls = 0

    async def fetch(self, name: str) -> ActorMetadata | None:
        self.calls += 1
        if self._queue:
            with queue_wait():  # 等限速许可: 记进当前站的排队时间钟
                await asyncio.sleep(self._queue)
        if self._work:
            await asyncio.sleep(self._work)
        return self._meta


class _Factory:
    def __init__(self, crawlers: dict[str, _Fake]):
        self._crawlers = crawlers

    async def get_actor_crawlers(self, names: Iterable[str]) -> dict[str, ActorFetcher]:
        return {n: self._crawlers[n] for n in names if n in self._crawlers}  # type: ignore[misc]


async def _slow(clock_wait: float, work: float) -> str:
    if clock_wait:
        with queue_wait():
            await asyncio.sleep(clock_wait)
    await asyncio.sleep(work)
    return "ok"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("queue", "work", "cap", "expect_cap_error"),
    [
        (60.0, 0.0, 0.3, True),  # 排队超限: 放弃
        (0.0, 0.6, 0.3, False),  # 真正在发请求的时间不算排队, 不受上限限制
        (0.2, 0.0, 0.5, False),  # 排队没到上限
        (0.2, 0.0, None, False),  # 不设上限
        (60.0, 0.0, 0.3, True),
    ],
)
async def test_fetch_with_queue_cap_counts_only_queue_time(
    queue: float, work: float, cap: float | None, expect_cap_error: bool
) -> None:
    clock = QueueClock()
    started = time.monotonic()
    if expect_cap_error:
        with pytest.raises(SourceError) as info:
            await fetch_with_queue_cap(lambda: _slow(queue, work), clock, cap, poll=0.05)
        assert info.value.detail == QUEUE_CAP_DETAIL
        assert time.monotonic() - started < LOAD_TOLERANT_TIMEOUT  # 没有等满 60 秒: 取回已被取消
        assert not clock.queueing
    else:
        assert await fetch_with_queue_cap(lambda: _slow(queue, work), clock, cap, poll=0.05) == "ok"


@pytest.mark.asyncio(loop_scope="function")
async def test_fetch_with_queue_cap_cancels_fetch_when_caller_cancelled() -> None:
    clock = QueueClock()
    inner_cancelled = asyncio.Event()

    async def fetch() -> str:
        try:
            with queue_wait():
                await asyncio.sleep(30)
        except asyncio.CancelledError:
            inner_cancelled.set()
            raise
        return "late"

    task = asyncio.create_task(fetch_with_queue_cap(fetch, clock, 100.0, poll=0.05))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inner_cancelled.is_set()


@pytest.mark.parametrize(
    ("site", "enabled", "retry", "expected"),
    [
        ("javdb", True, False, 20.0),
        ("javdb", False, False, None),  # 总开关关: 旧行为
        ("javdb", True, True, None),  # 补抓任务不设上限
        ("minnano", True, False, None),  # 不是按账号限速的站
    ],
)
def test_cap_for(site: str, enabled: bool, retry: bool, expected: float | None) -> None:
    assert cap_for(site, enabled=enabled, seconds=20, retry=retry) == expected


def test_deferred_followups_one_per_actor_and_empty_when_nothing_deferred() -> None:
    assert deferred_followups(7, []) == []
    follow = deferred_followups(7, ["javdb"])
    assert len(follow) == 1
    assert follow[0].task_type is TaskType.ACTOR_SCRAPE
    assert follow[0].payload["no_defer"] is True
    assert follow[0].payload["actor_id"] == 7
    assert follow[0].priority < -1  # 排在推送 (-1) 与新任务后面


def _hot(**kw: object) -> HotSettings:
    return HotSettings(
        actor_scraping=ActorScrapingConfig(
            profile_sites=[SiteName.MINNANO, SiteName.JAVDB],
            image_sites=[SiteName.GFRIENDS],
            download_images=False,
            **{"javdb_mode": "always", "cache_max_age_days": 0, **kw},  # type: ignore[arg-type]
        )
    )


async def _actor(repo: Repository, name: str) -> int:
    await repo.upsert_metadata(number=f"DF-{name}", actors=[name])
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    actor_id = next(a.id for a in actors if a.name == name)
    assert actor_id is not None
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.gender = ActorGender.FEMALE
    await repo.save_actor(actor)
    return actor_id


async def _run(
    handler: ActorScrapeHandler, payload: ActorScrapePayload, hot: HotSettings, tmp_path: Path
) -> TaskResult[ActorScrapeResult]:
    task = Task(id=1, type=TaskType.ACTOR_SCRAPE, status=TaskStatus.RUNNING, payload=payload.model_dump(mode="json"))
    rec = Recorder.begin(tmp_path, task, hot)
    try:
        return await handler.handle(payload)
    finally:
        rec.close()


def _crawlers(javdb: _Fake) -> tuple[dict[str, _Fake], _Fake]:
    minnano = _Fake(ActorMetadata(name="Alice", birthday="2000-01-01", aliases=["ありす"]), work=0.05)
    gfriends = _Fake(ActorMetadata(name="Alice", image_urls=["https://img.example/a.jpg"]))
    return {"minnano": minnano, "javdb": javdb, "gfriends": gfriends}, minnano


@pytest.mark.asyncio(loop_scope="function")
async def test_javdb_queue_over_cap_finishes_others_then_followup_fills_javdb_fields(
    repo: Repository, tmp_path: Path
) -> None:
    """javdb 排队超限: 任务不等它, 其它站的字段照写, javdb 记成没取到并排补抓; 补抓只请求 javdb, 它独有的别名 / 性别补上."""
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(ActorMetadata(name="Alice", aliases=["中文别名"], gender=ActorGender.FEMALE), queue=30.0)
    crawlers, minnano = _crawlers(javdb)
    hot = _hot(defer_max_wait_seconds=1)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)

    started = time.monotonic()
    result = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert time.monotonic() - started < 10.0  # 没有等 javdb 的 30 秒
    assert result.success
    assert result.result is not None
    assert result.result.failed_sites == ["javdb"]
    detail = {row.site: row.detail for row in result.result.outcomes if row.outcome is SiteOutcomeKind.FAILED}
    assert detail["javdb"] == QUEUE_CAP_DETAIL
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert saved.birthday == "2000-03-01"  # 别的站的字段照写
    assert "中文别名" not in await repo.get_actor_aliases(actor_id)
    assert [f.task_type for f in result.followups] == [TaskType.ACTOR_SCRAPE]
    follow_payload = ActorScrapePayload.model_validate(result.followups[0].payload)
    assert follow_payload.no_defer is True

    # 补抓: javdb 这次不再排队 (队列空了), 不设上限; 其它站命中库里快照, 不再请求
    minnano_calls = minnano.calls
    javdb._queue = 0.0
    again = await _run(handler, follow_payload, hot, tmp_path)
    assert again.success
    assert minnano.calls == minnano_calls
    assert "中文别名" in await repo.get_actor_aliases(actor_id)  # javdb 独有字段补上
    assert again.followups == [] or all(f.task_type is not TaskType.ACTOR_SCRAPE for f in again.followups)


@pytest.mark.asyncio(loop_scope="function")
async def test_defer_switch_off_waits_for_javdb_like_before(repo: Repository) -> None:
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(ActorMetadata(name="Alice", aliases=["中文别名"]), queue=1.5)
    crawlers, _ = _crawlers(javdb)
    handler = ActorScrapeHandler(
        repo, _Factory(crawlers), AsyncMock(), _hot(defer_slow_sites=False, defer_max_wait_seconds=1)
    )
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id))
    assert result.success
    assert result.result is not None
    assert result.result.failed_sites == []
    assert "中文别名" in await repo.get_actor_aliases(actor_id)
    assert not any(f.task_type is TaskType.ACTOR_SCRAPE for f in result.followups)


@pytest.mark.asyncio(loop_scope="function")
async def test_no_defer_payload_ignores_cap(repo: Repository) -> None:
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(ActorMetadata(name="Alice", aliases=["中文别名"]), queue=1.5)
    crawlers, _ = _crawlers(javdb)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), _hot(defer_max_wait_seconds=1))
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, no_defer=True))
    assert result.result is not None
    assert result.result.failed_sites == []
    assert "中文别名" in await repo.get_actor_aliases(actor_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_task_naming_javdb_waits_instead_of_deferring_itself(repo: Repository) -> None:
    """点名站的任务 (站点失败重试等, ``only_sites``) 整个任务就是为了请求这个站: 不设排队上限, 否则它只会放弃自己再排一个一样的补抓
    (dev 库 12-17: 697 个这样的重试任务全部 queue_timeout 后又排出 534 个 no_defer 补抓, 白跑整条管线)."""
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(ActorMetadata(name="Alice", aliases=["中文别名"]), queue=1.5)
    crawlers, _ = _crawlers(javdb)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), _hot(defer_max_wait_seconds=1))
    result = await handler.handle(ActorScrapePayload(actor_id=actor_id, only_sites=["javdb"], no_organize=True))
    assert result.result is not None
    assert result.result.failed_sites == []
    assert "中文别名" in await repo.get_actor_aliases(actor_id)
    assert not any(f.task_type is TaskType.ACTOR_SCRAPE for f in result.followups)


@pytest.mark.asyncio(loop_scope="function")
async def test_deferred_javdb_falls_back_to_stored_snapshot_even_without_cache(
    repo: Repository, tmp_path: Path
) -> None:
    """``use_cache=[]`` 的强制刷新里 javdb 被放一边: 退回库里 javdb 旧快照, 头像不丢; 补抓照排, 且不受失败冷却挡 (真的去刷新)."""
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(ActorMetadata(name="Alice", aliases=["中文别名"], image_urls=["https://jdbstatic.example/a.jpg"]))
    crawlers, _ = _crawlers(javdb)
    hot = _hot(defer_max_wait_seconds=1)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)
    first = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert first.result is not None
    assert first.result.image_count == 2  # gfriends + javdb

    javdb._queue = 30.0
    forced = await _run(handler, ActorScrapePayload(actor_id=actor_id, use_cache=set()), hot, tmp_path)
    assert forced.result is not None
    assert forced.result.image_count == 2  # javdb 头像没丢
    assert "javdb" in forced.result.stale_fallback_sites
    assert [f.task_type for f in forced.followups] == [TaskType.ACTOR_SCRAPE]  # 退回旧快照照样排补抓
    follow_payload = ActorScrapePayload.model_validate(forced.followups[0].payload)
    saved = await repo.get_actor(actor_id)
    assert saved is not None
    assert (saved.raw or {})["javdb"]["image_urls"] == ["https://jdbstatic.example/a.jpg"]

    javdb._queue = 0.0
    calls = javdb.calls
    again = await _run(handler, follow_payload, hot, tmp_path)
    assert again.success
    assert javdb.calls == calls + 1  # 刚记过失败冷却也要真的请求一次


class _SearchThenScrape(ActorCrawler):
    """javdb 的形状: 搜索一次请求 (不排队), 取详情页一次请求 (排队); 记录各自的次数."""

    accepts_known_url = True
    detail_url = "https://javdb.example/actors/abc"

    def __init__(self, meta: ActorMetadata, *, scrape_queue: float):
        self._meta = meta
        self.scrape_queue = scrape_queue
        self.searches = 0
        self.scrapes: list[str] = []
        self.name = SiteName.JAVDB
        self.client = None
        self.base_url = "https://javdb.example"

    @classmethod
    def profile(cls) -> CrawlerProfile:  # pragma: no cover - 不用
        raise NotImplementedError

    async def _search(self, name: str) -> str | None:
        self.searches += 1
        return self.detail_url

    async def _scrape(self, url: str) -> ActorMetadata | None:
        self.scrapes.append(url)
        if self.scrape_queue:
            with queue_wait():
                await asyncio.sleep(self.scrape_queue)
        return self._meta

    async def _guarded(self, call):  # type: ignore[no-untyped-def]
        return await call()


@pytest.mark.asyncio(loop_scope="function")
async def test_followup_after_queue_giveup_skips_search_and_fetches_detail_page_only(
    repo: Repository, tmp_path: Path
) -> None:
    """Q230: 搜索已完成、取详情页排队超限而放弃时, 搜到的网址带进补抓任务; 补抓只发详情页请求, 不再搜索."""
    actor_id = await _actor(repo, "Alice")
    javdb = _SearchThenScrape(
        ActorMetadata(
            name="Alice", aliases=["中文别名"], gender=ActorGender.FEMALE, source_url=_SearchThenScrape.detail_url
        ),
        scrape_queue=30.0,
    )
    crawlers, _ = _crawlers(javdb)  # type: ignore[arg-type]
    hot = _hot(defer_max_wait_seconds=1)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)

    first = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert first.result is not None
    assert first.result.failed_sites == ["javdb"]
    assert javdb.searches == 1
    follow_payload = ActorScrapePayload.model_validate(first.followups[0].payload)
    assert follow_payload.known_urls == {"javdb": _SearchThenScrape.detail_url}

    javdb.scrape_queue = 0.0
    again = await _run(handler, follow_payload, hot, tmp_path)
    assert again.success
    assert javdb.searches == 1  # 补抓没有再搜索
    assert javdb.scrapes[-1] == _SearchThenScrape.detail_url
    assert "中文别名" in await repo.get_actor_aliases(actor_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_followup_requests_only_deferred_sites_and_keeps_other_snapshots(
    repo: Repository, tmp_path: Path
) -> None:
    """Q232: 补抓任务 (带 only_sites) 只请求被推迟的 javdb; 其它站有快照按快照参与, 没快照 (查无此人) 不请求、不改标记."""
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(ActorMetadata(name="Alice", aliases=["中文别名"], gender=ActorGender.FEMALE), queue=30.0)
    minnano = _Fake(ActorMetadata(name="Alice", birthday="2000-03-01", aliases=["ありす"]))
    gfriends = _Fake(None)  # 查无此人: 没有可用快照
    crawlers = {"minnano": minnano, "javdb": javdb, "gfriends": gfriends}
    hot = _hot(defer_max_wait_seconds=1)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)

    first = await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert first.result is not None
    follow_payload = ActorScrapePayload.model_validate(first.followups[0].payload)
    assert follow_payload.only_sites == ["javdb"]
    before = await repo.get_actor(actor_id)
    assert before is not None
    raw_before = {site: dict(snap) for site, snap in (before.raw or {}).items() if site != "javdb"}
    minnano_calls, gfriends_calls = minnano.calls, gfriends.calls

    javdb._queue = 0.0
    again = await _run(handler, follow_payload, hot, tmp_path)
    assert again.success
    assert (minnano.calls, gfriends.calls) == (minnano_calls, gfriends_calls)  # 非 javdb 站一次请求都没发
    assert javdb.calls >= 2
    after = await repo.get_actor(actor_id)
    assert after is not None
    assert {
        site: snap for site, snap in (after.raw or {}).items() if site != "javdb"
    } == raw_before  # 快照与 _stale 标记不变
    assert "中文别名" in await repo.get_actor_aliases(actor_id)
    assert after.birthday == "2000-03-01"  # minnano 的旧快照仍参与合并


@pytest.mark.asyncio(loop_scope="function")
async def test_followup_without_only_sites_keeps_old_behavior(repo: Repository, tmp_path: Path) -> None:
    """旧的跟进任务没有站名: 照原行为, 没快照的站也重新请求."""
    actor_id = await _actor(repo, "Alice")
    javdb = _Fake(ActorMetadata(name="Alice", aliases=["中文别名"], gender=ActorGender.FEMALE))
    gfriends = _Fake(None)
    crawlers = {"minnano": _Fake(ActorMetadata(name="Alice")), "javdb": javdb, "gfriends": gfriends}
    hot = _hot(defer_max_wait_seconds=1)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)
    await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    calls = gfriends.calls
    await _run(handler, ActorScrapePayload(actor_id=actor_id, no_defer=True), hot, tmp_path)
    assert gfriends.calls > calls


@pytest.mark.asyncio(loop_scope="function")
async def test_no_defer_task_uses_javdb_url_recorded_in_actor_raw(repo: Repository, tmp_path: Path) -> None:
    """Q232 兜底: 补抓任务没带网址、库里 actor.raw 已有 javdb 网址时直接取详情页, 不搜索."""
    actor_id = await _actor(repo, "Alice")
    javdb = _SearchThenScrape(
        ActorMetadata(
            name="Alice",
            aliases=["中文别名"],
            gender=ActorGender.FEMALE,
            source_url=_SearchThenScrape.detail_url,
        ),
        scrape_queue=0.0,
    )
    crawlers, _ = _crawlers(javdb)  # type: ignore[arg-type]
    hot = _hot(defer_max_wait_seconds=1)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)
    await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert javdb.searches == 1
    await _run(handler, ActorScrapePayload(actor_id=actor_id, no_defer=True), hot, tmp_path)
    assert javdb.searches == 1  # 补抓没有再搜索
    assert len(javdb.scrapes) == 2


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "tamper",
    ["other_host", "not_actor_path", "identity_not_accepted", "stale_refetch"],
)
async def test_javdb_url_fallback_is_validated(repo: Repository, tmp_path: Path, tamper: str) -> None:
    """Q229 复审 4: 库里记的 javdb 网址只在身份 accepted、快照不是待重取 (skip / refetch)、网址是配置的 javdb 站点下的 /actors/ 页时才直接取页."""
    from amane.db.repos import ActorIdentityDraft

    actor_id = await _actor(repo, "Alice")
    javdb = _SearchThenScrape(
        ActorMetadata(name="Alice", gender=ActorGender.FEMALE, source_url=_SearchThenScrape.detail_url),
        scrape_queue=0.0,
    )
    crawlers, _ = _crawlers(javdb)  # type: ignore[arg-type]
    hot = _hot(defer_max_wait_seconds=1)
    handler = ActorScrapeHandler(repo, _Factory(crawlers), AsyncMock(), hot)
    await _run(handler, ActorScrapePayload(actor_id=actor_id), hot, tmp_path)
    assert javdb.searches == 1
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    raw = dict(actor.raw or {})
    snap = dict(raw["javdb"])
    if tamper == "other_host":
        snap["source_url"] = "https://evil.example/actors/abc"
    elif tamper == "not_actor_path":
        snap["source_url"] = "https://javdb.example/v/abc"
    elif tamper == "stale_refetch":
        snap["_stale"] = {
            "at": "2026-12-16T00:00:00+00:00",
            "reason": "ambiguous",  # 同名分不清的快照: 不当缓存, 要重新搜索
        }
    raw["javdb"] = snap
    actor.raw = raw
    await repo.save_actor(actor)
    records = await repo.list_actor_identity_records(actor_id)
    assert any(r.site == "javdb" and r.status == "accepted" for r in records)  # 篡改前的前提: 第一次刮削已记 accepted
    if tamper == "identity_not_accepted":
        await repo.replace_actor_identity_records(
            actor_id,
            [
                ActorIdentityDraft(
                    site="javdb",
                    evidence="x",
                    status="held",
                    common_films=0,
                    listed_films=0,
                    reason="",
                    detail={},
                    snapshot_fetched_at=None,
                )
            ],
        )
    await _run(handler, ActorScrapePayload(actor_id=actor_id, no_defer=True), hot, tmp_path)
    assert javdb.searches == 2  # 没通过校验: 照常搜索, 不直接取页


_JAVDB_SEARCH = '<div class="actor-box"><a href="/actors/AB12" title="Alice"><strong>Alice</strong></a></div>'
_JAVDB_DETAIL = '<span class="actor-section-name">Alice</span>'


class _QueuedJavdbClient:
    """每个请求先在限速门前排 ``waits`` 里的下一个秒数."""

    def __init__(self, *waits: float):
        self._waits = list(waits)
        self.urls: list[str] = []
        self.priorities: list[int] = []

    def login_circuit_open(self) -> bool:
        return False

    async def get_html(self, url: str, **_: object) -> str:
        self.priorities.append(task_priority.get())
        with queue_wait():
            await asyncio.sleep(self._waits.pop(0))
        self.urls.append(url)
        return _JAVDB_SEARCH if "/search" in url else _JAVDB_DETAIL


def _javdb(client: _QueuedJavdbClient) -> JavDBActorCrawler:
    # 间隔 0.01 秒: 搜索命中后允许的排队时间约 5 秒
    return JavDBActorCrawler(client=client, config=SiteConfig(rate_limit=100))  # type: ignore[arg-type]


@pytest.mark.asyncio(loop_scope="function")
async def test_javdb_detail_after_search_hit_outlasts_queue_cap() -> None:
    """Q230: 搜索命中后详情页排队超过上限也不放弃, 且排到同级任务前面; 之后优先级复原."""
    client = _QueuedJavdbClient(0.0, 0.8)
    meta = await fetch_with_queue_cap(lambda: _javdb(client).fetch("Alice"), QueueClock(), 0.2, poll=0.05)
    assert meta is not None
    assert meta.name == "Alice"
    assert len(client.urls) == 2
    assert client.priorities == [0, 1]
    assert task_priority.get() == 0


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("known", [False, True])
async def test_javdb_queue_cap_still_applies_without_fresh_search_hit(known: bool) -> None:
    """搜索请求本身、凭已知网址直接取页: 照排队上限放弃."""
    client = _QueuedJavdbClient(30.0)
    crawler = _javdb(client)

    def fetch():
        return crawler.fetch_known("https://javdb.com/actors/AB12") if known else crawler.fetch("Alice")

    with pytest.raises(SourceError) as info:
        await fetch_with_queue_cap(fetch, QueueClock(), 0.2, poll=0.05)
    assert info.value.detail == QUEUE_CAP_DETAIL
    assert client.urls == []
