"""内容没变的重查不再追加 ``page_fetches`` (本机镜像库页面); 内容变了、库版本变了、正文要补存时照常追加."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from amane.aggregate.models import SiteObservation
from amane.crawlers.http import CapturedPage
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore

NOW = datetime(2026, 12, 17, 1, 0, tzinfo=UTC)
URL = "r18dev://ssis00497?lang=jp"


def _db_page(body: bytes = b'{"title":"a"}', *, version: str = "100", at: datetime = NOW, **kw) -> CapturedPage:
    return CapturedPage(
        method="DB",
        url=URL,
        final_url=None,
        http_status=None,
        content_type="application/json",
        fetched_at=at,
        rendered=False,
        truncated=False,
        body=body,
        origin_kind="db",
        origin_version=version,
        origin_detail={"content_id": "ssis00497", "dvd_id": "SSIS-497"},
        **kw,
    )


def _obs(page: CapturedPage, title: str = "标题", at: datetime = NOW) -> SiteObservation:
    return SiteObservation(
        key="r18dev:jp", payload={"number": "SSIS-497", "title": title}, detail_url=None, fetched_at=at, pages=[page]
    )


async def _record(store: SourcesStore, obs: SiteObservation, source: str = "r18dev_recheck") -> None:
    await store.record_observations(
        subject_kind="movie", subject_key="SSIS-497", observations=[obs], task_id=1, source=source
    )


async def _counts(store: SourcesStore) -> tuple[int, int, int]:
    conn = await store.connection()
    snapshots, seen, pages = [
        len(await ao.history_rows(conn, t)) for t in ("snapshots", "snapshot_seen", "page_fetches")
    ]
    return snapshots, seen, pages


@pytest_asyncio.fixture
async def store(tmp_path: Path):
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    sources = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    yield sources
    await sources.close()
    await pages.close()


@pytest.mark.asyncio
async def test_same_content_rechecked_twice_keeps_the_page_records(store: SourcesStore) -> None:
    await _record(store, _obs(_db_page()))
    assert await _counts(store) == (1, 0, 1)
    for n in (1, 2):  # 内容没变: 只多 seen 行, 页面记录不增长
        later = NOW + timedelta(hours=n)
        await _record(store, _obs(_db_page(at=later), at=later))
        assert await _counts(store) == (1, n, 1)


@pytest.mark.asyncio
async def test_changed_content_adds_a_snapshot_and_its_page(store: SourcesStore) -> None:
    await _record(store, _obs(_db_page()))
    await _record(store, _obs(_db_page(b'{"title":"b"}'), title="新标题"))
    assert await _counts(store) == (2, 0, 2)


@pytest.mark.asyncio
async def test_new_mirror_version_with_same_content_is_still_recorded(store: SourcesStore) -> None:
    """库重新导入后内容没变: 页面元信息 (库指纹) 变了, 是新信息, 照常追加一条."""
    await _record(store, _obs(_db_page()))
    await _record(store, _obs(_db_page(version="200")))
    assert await _counts(store) == (1, 1, 2)


@pytest.mark.asyncio
async def test_page_whose_body_was_never_stored_is_still_recorded_with_the_body(store: SourcesStore) -> None:
    """当前行没存过正文 (回填出来的行): 这次补存正文, 页面记录要写 (带 ``body_stored = 1``)."""
    await _record(
        store, _obs(CapturedPage("DB", URL, None, None, "application/json", NOW, False, False, b"")), source="backfill"
    )
    await _record(store, _obs(_db_page()))
    conn = await store.connection()
    rows = await ao.history_rows(conn, "page_fetches")
    assert [r["body_stored"] for r in rows][-1] == 1
    await _record(store, _obs(_db_page()))  # 正文已存: 再重查不再追加
    assert len(await ao.history_rows(conn, "page_fetches")) == len(rows)


@pytest.mark.asyncio
async def test_http_pages_are_not_deduplicated(store: SourcesStore) -> None:
    def http(at: datetime) -> CapturedPage:
        return CapturedPage("GET", "https://x.test/d/1", None, 200, "text/html", at, False, False, b"<html>x</html>")

    for n in range(2):
        at = NOW + timedelta(hours=n)
        await _record(store, _obs(http(at), at=at), source="scrape")
    assert await _counts(store) == (1, 1, 2)
