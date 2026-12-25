"""页面原文对账 (SOURCES_PAGES_CHECK): 对构造好的库分出五类, 并能造出 ``lost`` (删掉原文库里的一行)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio

from amane.aggregate.models import FetchAttempt, SiteObservation
from amane.crawlers.http import CapturedPage
from amane.handlers import SourcesPagesCheckHandler, SourcesPagesCheckPayload
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from amane.sources.pages_check import (
    ACTOR_SNAPSHOT_NO_PAGE,
    CATEGORIES,
    HASH_ONLY_ORPHAN,
    HASH_ONLY_UNCHANGED,
    LOST,
    SNAPSHOT_NO_PAGE_BACKFILL,
    SNAPSHOT_NO_PAGE_OBSERVED,
    check_pages,
)

if TYPE_CHECKING:
    from amane.db.repository import Repository

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


def _page(url: str, body: bytes) -> CapturedPage:
    return CapturedPage(
        method="GET",
        url=url,
        final_url=None,
        http_status=200,
        content_type="text/html",
        fetched_at=NOW,
        rendered=False,
        truncated=False,
        body=body,
    )


def _obs(site: str, title: str, body: bytes | None) -> SiteObservation:
    return SiteObservation(
        key=site,
        payload={"number": "AAA-001", "title": title},
        detail_url=f"https://{site}.test/1",
        fetched_at=NOW,
        pages=[_page(f"https://{site}.test/1", body)] if body is not None else [],
    )


@pytest_asyncio.fixture
async def world(tmp_path: Path):
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(store)
    yield store, pages, tmp_path
    sources_runtime.set_store(None)
    await store.close()
    await pages.close()


async def _record(store: SourcesStore, *obs: SiteObservation, key: str = "AAA-001", task_id: int = 1) -> None:
    await store.record_observations(subject_kind="movie", subject_key=key, observations=list(obs), task_id=task_id)


async def _sql(store: SourcesStore, sql: str, args: tuple[Any, ...] = ()) -> None:
    conn = await store.connection()
    await conn.execute(sql, args)
    await conn.commit()


@pytest.mark.asyncio
async def test_a_healthy_library_has_no_findings(world) -> None:
    store, _pages, _ = world
    await _record(store, _obs("dmm", "标题", b"<html>dmm</html>"))
    report = await check_pages(store)
    assert report.totals() == dict.fromkeys(CATEGORIES, 0) and report.items == []


@pytest.mark.asyncio
async def test_unchanged_seen_page_with_changed_bytes_is_hash_only_but_normal(world) -> None:
    """内容没变、页面字节变了 (广告、时间戳): seen 行只记哈希, 同一快照早先存过正文 -> 正常."""
    store, _pages, _ = world
    await _record(store, _obs("dmm", "标题", b"<html>v1</html>"))
    await _record(store, _obs("dmm", "标题", b"<html>v1 + ad</html>"), task_id=2)
    report = await check_pages(store)
    assert report.totals()[HASH_ONLY_UNCHANGED] == 1 and report.totals()[LOST] == 0
    assert report.counts[HASH_ONLY_UNCHANGED] == {"dmm": 1}
    (item,) = report.items
    assert (item.category, item.site_key, item.subject_key) == (HASH_ONLY_UNCHANGED, "dmm", "AAA-001")


@pytest.mark.asyncio
async def test_orphan_hash_only_without_any_body_in_the_snapshot(world, tmp_path: Path) -> None:
    """进程没接原文库时只算哈希: 一份正文都没有, 且没有同快照的存过正文的页 -> 可以补抓."""
    store, pages, _ = world
    bare = SourcesStore(tmp_path / "bare.db", None)
    await bare.record_observations(
        subject_kind="movie",
        subject_key="BBB-002",
        observations=[_obs("javbus", "无正文", b"<html>x</html>")],
        task_id=1,
    )
    # 同一张库换成接了原文库的存储去核对
    conn_path = str(tmp_path / "bare.db")
    checker = SourcesStore(conn_path, pages)
    report = await check_pages(checker)
    assert report.totals()[HASH_ONLY_ORPHAN] == 1
    assert report.counts[HASH_ONLY_ORPHAN] == {"javbus": 1}
    await bare.close()
    await checker.close()
    assert store is not None


@pytest.mark.asyncio
async def test_lost_when_a_claimed_body_is_missing_from_the_page_store(world) -> None:
    store, pages, _ = world
    await _record(store, _obs("dmm", "标题", b"<html>gone</html>"))
    conn = await store.connection()
    async with conn.execute("SELECT page_sha256 FROM page_fetches") as cur:
        (sha,) = (row[0] for row in await cur.fetchall())
    assert await pages.delete([sha]) == 1
    report = await check_pages(store)
    assert report.totals()[LOST] >= 1 and set(report.counts[LOST]) == {"dmm"}
    assert {i.page_sha256 for i in report.items if i.category == LOST} == {sha}


@pytest.mark.asyncio
async def test_current_snapshots_without_pages_split_by_time_basis(world) -> None:
    store, _pages, _ = world
    await _record(store, _obs("sougouwiki_film", "实时没页", None), key="CCC-003")  # 实时观测、没有页面 -> 爬虫漏洞
    await _sql(
        store,
        "INSERT INTO snapshots (subject_kind, subject_key, site_key, payload_sha256, payload, fetched_at, time_basis, "
        "created_at, code_version, source) VALUES ('movie','DDD-004','javlibrary','h',x'00','2026-12-01T00:00:00+00:00',"
        "'import_inferred','2026-12-01T00:00:00+00:00','t','backfill')",
    )
    await _record(store, _obs("r18dev", "镜像库行", None), key="EEE-005")  # r18dev 另有来源页, 不在此列
    report = await check_pages(store)
    assert report.counts[SNAPSHOT_NO_PAGE_OBSERVED] == {"sougouwiki_film": 1}
    assert report.counts[SNAPSHOT_NO_PAGE_BACKFILL] == {"javlibrary": 1}
    assert "r18dev" not in report.counts[SNAPSHOT_NO_PAGE_OBSERVED]


@pytest.mark.asyncio
async def test_actor_snapshots_are_counted_apart_and_only_where_pages_are_expected(world) -> None:
    store, _pages, _ = world
    for site, key in (("minnano", "甲"), ("gfriends", "乙")):
        await store.record_observations(
            subject_kind="actor", subject_key=key, observations=[_obs(site, "演员", None)], task_id=1
        )
    report = await check_pages(store)
    assert report.counts[ACTOR_SNAPSHOT_NO_PAGE] == {"minnano": 1}  # 其它演员来源按设计不存页面
    assert report.totals()[SNAPSHOT_NO_PAGE_OBSERVED] == 0


@pytest.mark.asyncio
async def test_filters_and_paging_apply_to_items_but_not_to_counts(world) -> None:
    store, _pages, _ = world
    for i in range(3):
        await _record(store, _obs("sougouwiki_film", f"t{i}", None), key=f"FFF-00{i}")
    full = await check_pages(store, limit=None)
    assert full.totals()[SNAPSHOT_NO_PAGE_OBSERVED] == 3 and len(full.items) == 3
    page = await check_pages(store, category=SNAPSHOT_NO_PAGE_OBSERVED, site="sougouwiki_film", limit=2, offset=2)
    assert len(page.items) == 1 and page.totals()[SNAPSHOT_NO_PAGE_OBSERVED] == 3
    other = await check_pages(store, site="dmm", limit=None)
    assert other.items == []


@pytest.mark.asyncio
async def test_failed_attempt_without_a_stored_body_is_an_orphan(world, tmp_path: Path) -> None:
    store, pages, _ = world
    bare = SourcesStore(tmp_path / "bare2.db", None)
    attempt = FetchAttempt(
        key="aurora",
        outcome="miss",
        fetched_at=NOW,
        reason="nfo_not_found",
        pages=[_page("https://aurora.test/s", b"<html>miss</html>")],
    )
    await bare.record_observations(
        subject_kind="movie", subject_key="GGG-007", observations=[], attempts=[attempt], task_id=1
    )
    await bare.close()
    checker = SourcesStore(str(tmp_path / "bare2.db"), pages)
    report = await check_pages(checker)
    assert report.counts[HASH_ONLY_ORPHAN] == {"aurora": 1}
    await checker.close()
    assert store is not None


@pytest.mark.asyncio
async def test_task_handler_reports_totals_by_site_and_caps_items(world, repo: Repository) -> None:
    store, _pages, _ = world
    await _record(store, _obs("sougouwiki_film", "无页", None), key="HHH-008")
    result = await SourcesPagesCheckHandler(repo).handle(SourcesPagesCheckPayload())
    assert result.success and result.result is not None
    r = result.result
    assert r.totals[SNAPSHOT_NO_PAGE_OBSERVED] == 1 and r.totals[LOST] == 0
    assert r.by_site[SNAPSHOT_NO_PAGE_OBSERVED] == {"sougouwiki_film": 1}
    assert [(i.category, i.site_key) for i in r.items] == [(SNAPSHOT_NO_PAGE_OBSERVED, "sougouwiki_film")]
    assert r.pages_without_store is False


@pytest.mark.asyncio
async def test_without_a_page_store_the_check_says_so(tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / "s.db", None)
    report = await check_pages(store)
    assert report.pages_without_store is True and report.items == []
    await store.close()
