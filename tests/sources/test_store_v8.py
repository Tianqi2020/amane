"""来源库 v8: ``page_fetches`` 的原始来源列 (``origin_*``) 与 ``body_stored``; 非 HTTP 页面不进快照键."""

import dataclasses
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import structlog

from amane.aggregate.engine import _http_page_url
from amane.aggregate.models import FetchAttempt, SiteObservation
from amane.crawlers.http import CapturedPage, capture_detail, record_source_page
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources.store import ORIGIN_DETAIL_KEYS, SCHEMA_VERSION

NOW = datetime(2026, 12, 16, 1, 0, tzinfo=UTC)
V8_COLUMNS = ("origin_kind", "origin_time", "origin_version", "origin_detail", "body_stored")


def _page(body: bytes = b"<html>detail</html>", **kw) -> CapturedPage:
    return CapturedPage(
        method="GET",
        url="https://x.test/d/1",
        final_url=None,
        http_status=200,
        content_type="text/html",
        fetched_at=NOW,
        rendered=False,
        truncated=False,
        body=body,
        **kw,
    )


def _obs(pages: list[CapturedPage], title: str = "标题", key: str = "dmm") -> SiteObservation:
    return SiteObservation(
        key=key,
        payload={"number": "AAA-001", "title": title},
        detail_url="https://x.test/d/1",
        fetched_at=NOW,
        pages=pages,
    )


async def _record(store: SourcesStore, observations=(), attempts=()) -> dict[str, str]:
    return await store.record_observations(
        subject_kind="movie", subject_key="AAA-001", observations=observations, attempts=attempts, task_id=1
    )


async def _fetches(store: SourcesStore) -> list[dict]:
    return await ao.history_rows(await store.connection(), "page_fetches")


@pytest.mark.asyncio
async def test_v7_database_upgrades_to_v8_and_reopens(tmp_path: Path) -> None:
    path = tmp_path / SOURCES_DB_NAME
    first = SourcesStore(path)
    await first.connection()
    await first.close()
    with sqlite3.connect(path) as raw:  # 退回 v7: 去掉 v8 补的列, 留一行旧页面记录
        for column in V8_COLUMNS:
            raw.execute(f"ALTER TABLE page_fetches DROP COLUMN {column}")
        raw.execute(
            "INSERT INTO page_fetches (method, url, fetched_at, page_sha256, created_at, code_version, source) "
            "VALUES ('GET', 'https://x.test/old', 't', 'abc', 't', 't', 'x')"
        )
        raw.execute("PRAGMA user_version = 7")
    for _ in range(2):  # 第二次打开: 不再升级也不报错
        store = SourcesStore(path)
        conn = await store.connection()
        async with conn.execute("PRAGMA user_version") as cur:
            assert (await cur.fetchone() or (0,))[0] == SCHEMA_VERSION == 10
        async with conn.execute("PRAGMA table_info(page_fetches)") as cur:
            assert set(V8_COLUMNS) <= {r[1] for r in await cur.fetchall()}
        (row,) = await _fetches(store)
        assert row["url"] == "https://x.test/old" and row["body_stored"] is None and row["origin_kind"] is None
        await store.close()


@pytest.mark.asyncio
async def test_body_stored_distinguishes_stored_hash_only_and_unavailable(tmp_path: Path) -> None:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    await _record(store, [_obs([_page(b"<html>one</html>")])])  # 新快照: 存了正文
    await _record(store, [_obs([_page(b"<html>one, new ad</html>")])])  # 内容没变: seen 行, 只记哈希
    rows = sorted(await _fetches(store), key=lambda r: r["id"])
    assert [r["body_stored"] for r in rows] == [1, 0]
    assert all(r["page_sha256"] for r in rows)
    await store.close()
    await pages.close()

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / RAW_PAGES_DB_NAME).write_bytes(b"garbage" * 30)  # 原文库不可用: 页面只记元信息
    broken_pages = RawPageStore(bad / RAW_PAGES_DB_NAME)
    broken = SourcesStore(bad / SOURCES_DB_NAME, broken_pages)
    with structlog.testing.capture_logs():
        await _record(broken, [_obs([_page(b"x")])], [FetchAttempt("javdb", "miss", NOW, pages=[_page(b"y")])])
    assert [r["body_stored"] for r in await _fetches(broken)] == [0, 0]
    await broken.close()
    await broken_pages.close()


@pytest.mark.asyncio
async def test_attempt_pages_record_body_stored(tmp_path: Path) -> None:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    await _record(store, attempts=[FetchAttempt("javdb", "miss", NOW, pages=[_page(b"<html>s</html>"), _page(b"")])])
    assert sorted(r["body_stored"] for r in await _fetches(store)) == [0, 1]  # 空正文没有可存的
    await store.close()
    await pages.close()


@pytest.mark.asyncio
async def test_origin_pages_keep_their_url_and_only_whitelisted_detail(tmp_path: Path) -> None:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    secret = "postgresql://amane:hunter2@db.internal/r18"
    files = _page(
        b"<movie/>",
        origin_kind="file",
        origin_time=NOW,
        origin_detail={"size": 8, "mtime_ns": 5, "is_backup": False, "password": "hunter2"},
    )
    files = dataclasses.replace(files, method="FILE", url="C:/lib/ABC-123/ABC-123.nfo?token=abc")
    db = _page(
        b"{}",
        origin_kind="db",
        origin_version="42",
        origin_detail={"content_id": "abc00123", "dsn": secret, "dump_etag": "e1"},
    )
    db = dataclasses.replace(db, method="DB", url="r18dev://abc00123?lang=ja", content_type="application/json")
    with structlog.testing.capture_logs() as logs:  # 白名单外的键被丢掉并记 error (全局守卫在这里让位给这条断言)
        await _record(store, [_obs([files], key="local_nfo"), _obs([db], key="r18dev:jp")])
    dropped = {
        e["origin_kind"]: e["dropped"] for e in logs if e["event"] == "origin_detail keys outside whitelist dropped"
    }
    assert dropped == {"file": ["password"], "db": ["dsn"]}
    by_kind = {r["origin_kind"]: r for r in await _fetches(store)}
    assert by_kind["file"]["url"] == "C:/lib/ABC-123/ABC-123.nfo?token=abc"  # 原样, 不打码
    assert by_kind["db"]["url"] == "r18dev://abc00123?lang=ja"
    assert by_kind["file"]["origin_time"] == "2026-12-16T01:00:00+00:00"
    assert by_kind["db"]["origin_version"] == "42"
    for kind, row in by_kind.items():
        detail = json.loads(row["origin_detail"])
        assert set(detail) <= ORIGIN_DETAIL_KEYS[kind], detail
        assert "hunter2" not in json.dumps(row, default=str)
    assert json.loads(by_kind["file"]["origin_detail"]) == {"size": 8, "mtime_ns": 5, "is_backup": False}
    await store.close()
    await pages.close()


def test_http_page_url_ignores_non_http_pages() -> None:
    http = dataclasses.replace(_page(), url="https://x.test/d/9?token=abc", final_url=None)
    local = _page(origin_kind="file")
    local = dataclasses.replace(local, url="C:/lib/a.nfo")
    mirror = dataclasses.replace(_page(origin_kind="db"), url="r18dev://abc?lang=ja")
    assert _http_page_url([http, local, mirror]) == "https://x.test/d/9?token=***"
    assert _http_page_url([local, mirror]) is None
    assert _http_page_url([]) is None


def test_record_source_page_needs_a_capture_and_marks_truncation() -> None:
    assert (
        record_source_page(method="DB", url="r18dev://a", body=b"{}", content_type="application/json", origin_kind="db")
        is None
    )
    with capture_detail() as capture:
        record_source_page(method="DB", url="r18dev://a", body=b"{}", content_type="application/json", origin_kind="db")
        big = record_source_page(
            method="FILE", url="/x", body=b"x" * (6 * 1024 * 1024), content_type="text/plain", origin_kind="file"
        )
    assert [p.origin_kind for p in capture.pages] == ["db", "file"]
    assert big is not None and big.truncated and big.body == b""
