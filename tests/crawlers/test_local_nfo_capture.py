"""旧 NFO 来源作为第一层的「页面」: 爬虫读到文件就记 FILE 页 (路径、大小、修改时间、哈希); 找不到不记."""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from amane.aggregate.engine import aggregate, compile_priority
from amane.aggregate.models import ObservationCollector
from amane.crawlers.http import HttpClient, collect_details
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.local_nfo import LocalNfoCrawler, find_legacy_nfo, nfo_source_page
from amane.enums import SiteName
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources.store import ORIGIN_DETAIL_KEYS

NFO = """<?xml version="1.0" encoding="UTF-8"?>
<movie><num>ABC-123</num><title>ABC-123 标题</title><plot>简介</plot></movie>
"""
MTIME = datetime(2021, 3, 5, 12, 0, 0, tzinfo=UTC)


def _write(tmp_path: Path, text: str = NFO, name: str = "ABC-123.nfo") -> Path:
    path = tmp_path / name
    path.write_bytes(text.encode())
    stamp = MTIME.timestamp()
    os.utime(path, (stamp, stamp))
    return path


@pytest.mark.asyncio
async def test_find_legacy_nfo_returns_file_facts(tmp_path: Path) -> None:
    path = _write(tmp_path)
    found = await find_legacy_nfo(tmp_path / "ABC-123.mp4", "ABC-123")
    assert found is not None
    assert found.path == path and found.content == NFO.encode()
    assert found.size == len(NFO.encode()) == path.stat().st_size
    assert found.sha256 == hashlib.sha256(NFO.encode()).hexdigest()
    assert found.mtime == MTIME and found.mtime_ns == path.stat().st_mtime_ns and not found.is_backup
    page = nfo_source_page(found)
    assert (page.method, page.url, page.content_type, page.origin_kind) == (
        "FILE",
        str(path),
        "application/xml",
        "file",
    )
    assert page.origin_time == MTIME and page.body == NFO.encode() and not page.truncated
    assert page.origin_detail == {"size": found.size, "mtime_ns": found.mtime_ns, "is_backup": False}
    assert set(page.origin_detail or {}) <= ORIGIN_DETAIL_KEYS["file"]


@pytest.mark.asyncio
async def test_backup_file_is_flagged(tmp_path: Path) -> None:
    _write(tmp_path, name="ABC-123.nfo.bak")
    found = await find_legacy_nfo(tmp_path / "ABC-123.mp4", "ABC-123")
    assert found is not None and found.is_backup


@pytest.mark.asyncio
async def test_crawler_fetch_puts_the_file_page_in_the_details(http_client: HttpClient, tmp_path: Path) -> None:
    _write(tmp_path)
    crawler = LocalNfoCrawler(client=http_client)
    with collect_details() as collector:
        meta = await crawler.fetch(SearchQuery(number="ABC-123", file_path=str(tmp_path / "ABC-123.mp4")))
    assert meta is not None and meta.title == "标题"
    (page,) = collector.pages
    assert page.origin_kind == "file" and page.url == str(tmp_path / "ABC-123.nfo") and page.body == NFO.encode()


@pytest.mark.asyncio
async def test_crawler_miss_records_no_page(http_client: HttpClient, tmp_path: Path) -> None:
    crawler = LocalNfoCrawler(client=http_client)
    with collect_details() as collector:
        assert await crawler.fetch(SearchQuery(number="ABC-123", file_path=str(tmp_path / "ABC-123.mp4"))) is None
    assert collector.pages == []


@pytest.mark.asyncio
async def test_engine_observation_carries_the_file_page_and_lands_in_sources(
    http_client: HttpClient, tmp_path: Path
) -> None:
    """引擎路径 (旧 NFO 兜底): 观测带 FILE 页, 写进来源库后原文在原文库、页面行的大小 / 哈希 / 修改时间都对; 内容没变再来一次落成 seen 行加页面."""
    _write(tmp_path)
    crawlers = {"local_nfo": LocalNfoCrawler(client=http_client)}
    query = SearchQuery(number="ABC-123", file_path=str(tmp_path / "ABC-123.mp4"))
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    collector = ObservationCollector()
    for _ in range(2):
        result = await aggregate(query, crawlers, compile_priority([SiteName.LOCAL_NFO], {}, {}), {}, None)
        collector.absorb(result)
        await store.record_observations(
            subject_kind="movie",
            subject_key="ABC-123",
            observations=result.observations,
            attempts=result.attempts,
            task_id=1,
        )
    assert collector.pages_missing_sites == []  # 非 HTTP 站自己记页面, 不算漏截
    conn = await store.connection()
    snaps = await ao.history_rows(conn, "snapshots")
    seen = await ao.history_rows(conn, "snapshot_seen")
    fetches = sorted(await ao.history_rows(conn, "page_fetches"), key=lambda r: r["id"])
    assert len(snaps) == 1 and len(seen) == 1 and len(fetches) == 2
    sha = hashlib.sha256(NFO.encode()).hexdigest()
    assert [(f["page_sha256"], f["size"], f["origin_kind"], f["body_stored"]) for f in fetches] == [
        (sha, len(NFO.encode()), "file", 1),
        (sha, len(NFO.encode()), "file", 0),
    ]
    assert (
        fetches[0]["url"] == str(tmp_path / "ABC-123.nfo") and fetches[0]["origin_time"] == "2021-03-05T12:00:00+00:00"
    )
    assert fetches[1]["seen_id"] == seen[0]["id"]
    assert await pages.get(sha) == NFO.encode()
    await store.close()
    await pages.close()
