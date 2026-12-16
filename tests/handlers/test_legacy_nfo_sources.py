"""旧 NFO 导入记第一层: 读到的文件作为 ``local_nfo`` 观测 (带 FILE 页), 找不到 / 解析不了记一条尝试; 两层哈希对得上."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
import structlog

from amane.lineage import append_only as ao
from amane.lineage import runtime as lineage_runtime
from amane.lineage.store import LineageStore, payload_sha256
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore, decode_payload
from amane.sources import runtime as sources_runtime
from tests.handlers.test_legacy_nfo_import import OnlineCrawler, _handler, _media, _payload

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


@pytest_asyncio.fixture
async def sources(tmp_path: Path) -> AsyncGenerator[tuple[SourcesStore, RawPageStore]]:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    lineage = LineageStore(tmp_path / "lineage.db")
    sources_runtime.set_store(store)
    lineage_runtime.set_store(lineage)
    yield store, pages
    sources_runtime.set_store(None)
    lineage_runtime.set_store(None)
    await store.close()
    await pages.close()
    await lineage.close()


async def _rows(store: SourcesStore, table: str) -> list[dict]:
    return sorted(await ao.history_rows(await store.connection(), table), key=lambda r: r["id"])


@pytest.mark.asyncio
async def test_import_records_the_nfo_file_as_an_observation(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, sources: tuple[SourcesStore, RawPageStore]
) -> None:
    store, pages = sources
    media_id = await _media(repo, tmp_path)
    nfo = tmp_path / "ABC-123" / "ABC-123.nfo"
    with structlog.testing.capture_logs() as logs:
        await _handler(repo, resource_store, OnlineCrawler(), None).handle(_payload(media_id))
    assert not [e for e in logs if "hashes differ" in e["event"]]  # 两层看到的是同一份快照
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None
    snaps = [s for s in await _rows(store, "snapshots") if s["site_key"] == "local_nfo"]
    assert len(snaps) == 1
    assert snaps[0]["payload_sha256"] == payload_sha256(meta.raw["local_nfo"])
    assert decode_payload(snaps[0]["payload"])["plot"] == "旧简介"
    [fetch] = [f for f in await _rows(store, "page_fetches") if f["origin_kind"] == "file"]
    sha = hashlib.sha256(nfo.read_bytes()).hexdigest()
    assert (fetch["url"], fetch["page_sha256"], fetch["size"], fetch["body_stored"]) == (
        str(nfo),
        sha,
        nfo.stat().st_size,
        1,
    )
    assert fetch["snapshot_id"] == snaps[0]["id"] and fetch["method"] == "FILE" and fetch["origin_time"]
    assert await pages.get(sha) == nfo.read_bytes()


@pytest.mark.asyncio
async def test_unchanged_nfo_becomes_a_seen_row_with_the_file_page(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, sources: tuple[SourcesStore, RawPageStore]
) -> None:
    store, _pages = sources
    media_id = await _media(repo, tmp_path)
    for _ in range(2):
        await _handler(repo, resource_store, OnlineCrawler(), None).handle(_payload(media_id))
    snaps = [s for s in await _rows(store, "snapshots") if s["site_key"] == "local_nfo"]
    assert len(snaps) == 1  # 内容没变不追加快照
    seen = [s for s in await _rows(store, "snapshot_seen") if s["snapshot_id"] == snaps[0]["id"]]
    assert len(seen) == 1
    files = [f for f in await _rows(store, "page_fetches") if f["origin_kind"] == "file"]
    assert [(f["seen_id"] is not None, f["body_stored"]) for f in files] == [(False, 1), (True, 0)]
    assert files[0]["page_sha256"] == files[1]["page_sha256"]


@pytest.mark.asyncio
async def test_missing_nfo_records_a_miss_attempt(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, sources: tuple[SourcesStore, RawPageStore]
) -> None:
    store, _pages = sources
    media_id = await _media(repo, tmp_path, with_nfo=False)
    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_payload(media_id))
    [attempt] = [a for a in await _rows(store, "fetch_attempts") if a["site_key"] == "local_nfo"]
    assert (attempt["outcome"], attempt["reason"]) == ("miss", "nfo_not_found")
    assert not [s for s in await _rows(store, "snapshots") if s["site_key"] == "local_nfo"]


@pytest.mark.asyncio
async def test_unparsable_nfo_records_an_error_attempt_with_the_file_page(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, sources: tuple[SourcesStore, RawPageStore]
) -> None:
    store, pages = sources
    media_id = await _media(repo, tmp_path)
    nfo = tmp_path / "ABC-123" / "ABC-123.nfo"
    nfo.write_bytes(b"<movie><num>ABC-123</num><title>broken")
    await _handler(repo, resource_store, OnlineCrawler(), None).handle(_payload(media_id))
    [attempt] = [a for a in await _rows(store, "fetch_attempts") if a["site_key"] == "local_nfo"]
    assert (attempt["outcome"], attempt["reason"]) == ("error", "nfo_unparsable")
    [fetch] = [f for f in await _rows(store, "page_fetches") if f["attempt_id"] == attempt["id"]]
    assert fetch["origin_kind"] == "file" and await pages.get(fetch["page_sha256"]) == nfo.read_bytes()
