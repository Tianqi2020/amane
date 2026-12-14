"""从已有记录取写接口 id: 留存的详情页原文 (``sources.db`` 页面观测 + ``raw-pages.db`` 原文)."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from amane.javlibrary_sync.known import StoredPageReader
from amane.sources import RawPageStore
from amane.sources.store import SourcesStore
from tests.javlibrary_sync.conftest import load_fixture

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest_asyncio.fixture
async def stores(tmp_path: Path) -> AsyncIterator[tuple[SourcesStore, RawPageStore]]:
    pages = RawPageStore(tmp_path / "raw-pages.db")
    sources = SourcesStore(tmp_path / "sources.db", pages)
    yield sources, pages
    await sources.close()
    await pages.close()


async def _observe(
    sources: SourcesStore, pages: RawPageStore, *, metadata_id: int, site: str, body: str, fetched_at: str
) -> None:
    """记一条该片某站的快照与它关联的页面观测 (只写读取方用到的列)."""
    sha = await pages.put(body.encode("utf-8"), "text/html")
    conn = await sources.connection()
    cur = await conn.execute(
        "INSERT INTO snapshots (subject_kind, subject_key, metadata_id, site_key, payload_sha256, payload, fetched_at, "
        "created_at, code_version) VALUES ('movie', 'X', ?, ?, 'p', x'00', ?, ?, 'test')",
        (metadata_id, site, fetched_at, fetched_at),
    )
    await conn.execute(
        "INSERT INTO page_fetches (snapshot_id, method, url, fetched_at, page_sha256, created_at, code_version) "
        "VALUES (?, 'GET', 'u', ?, ?, ?, 'test')",
        (cur.lastrowid, fetched_at, sha, fetched_at),
    )
    await conn.commit()


async def test_reads_ajax_id_from_stored_detail_page_of_the_film(stores: tuple[SourcesStore, RawPageStore]) -> None:
    sources, pages = stores
    await _observe(
        sources, pages, metadata_id=1, site="javlibrary", body=load_fixture("detail.html"), fetched_at="2026-01-01"
    )
    reader = StoredPageReader(sources, pages)

    assert await reader.ajax_id(1, "SSIS-961") == ("585446", "SSIS-961")
    assert await reader.ajax_id(1, "ssis961") == ("585446", "SSIS-961")  # 番号按折叠键比对


async def test_other_films_other_sites_and_pages_without_script_do_not_match(
    stores: tuple[SourcesStore, RawPageStore],
) -> None:
    sources, pages = stores
    await _observe(
        sources, pages, metadata_id=2, site="javlibrary", body=load_fixture("detail.html"), fetched_at="2026-01-01"
    )
    await _observe(
        sources, pages, metadata_id=3, site="javdb", body=load_fixture("detail.html"), fetched_at="2026-01-01"
    )
    await _observe(
        sources, pages, metadata_id=4, site="javlibrary", body="<html>search</html>", fetched_at="2026-01-01"
    )
    reader = StoredPageReader(sources, pages)

    assert await reader.ajax_id(1, "SSIS-961") is None  # 没有这部片
    assert await reader.ajax_id(3, "SSIS-961") is None  # 别的站的页面
    assert await reader.ajax_id(4, "SSIS-961") is None  # 页面里没有脚本 (检索页)


async def test_newest_page_with_the_script_wins(stores: tuple[SourcesStore, RawPageStore]) -> None:
    sources, pages = stores
    page = load_fixture("detail.html")
    await _observe(sources, pages, metadata_id=5, site="javlibrary", body=page, fetched_at="2026-01-01")
    await _observe(
        sources,
        pages,
        metadata_id=5,
        site="javlibrary",
        body=page.replace("585446", "999999"),
        fetched_at="2026-02-01",
    )

    assert await StoredPageReader(sources, pages).ajax_id(5, "SSIS-961") == ("999999", "SSIS-961")


async def test_missing_stores_or_broken_store_fall_back_to_none(stores: tuple[SourcesStore, RawPageStore]) -> None:
    sources, pages = stores
    assert await StoredPageReader(None, None).ajax_id(1, "X-1") is None
    assert await StoredPageReader(sources, None).ajax_id(1, "X-1") is None
    await sources.close()  # 库已关闭: 只记 warning, 由调用方走网络兜底
    assert await StoredPageReader(sources, pages).ajax_id(1, "X-1") is None


async def test_page_of_another_number_is_not_trusted(stores: tuple[SourcesStore, RawPageStore]) -> None:
    sources, pages = stores
    await _observe(
        sources, pages, metadata_id=6, site="javlibrary", body=load_fixture("detail.html"), fetched_at="2026-01-01"
    )

    assert await StoredPageReader(sources, pages).ajax_id(6, "OTHER-777") is None


async def test_superseded_snapshots_are_ignored(stores: tuple[SourcesStore, RawPageStore]) -> None:
    sources, pages = stores
    await _observe(
        sources, pages, metadata_id=7, site="javlibrary", body=load_fixture("detail.html"), fetched_at="2026-01-01"
    )
    conn = await sources.connection()
    await conn.execute("UPDATE snapshots SET superseded_by = 99 WHERE metadata_id = 7")
    await conn.commit()

    assert await StoredPageReader(sources, pages).ajax_id(7, "SSIS-961") is None
