"""来源库 (sources.db): 建表、同哈希只写 seen、内容变化取代旧行、失败不顶替、事务、返回哈希、表结构版本."""

import asyncio
import dataclasses
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import structlog

from amane.aggregate.models import FetchAttempt, SiteObservation
from amane.crawlers.http import CapturedPage
from amane.db import raw_archive
from amane.lineage import append_only as ao
from amane.lineage.store import payload_sha256
from amane.net.urls import normalize_detail_url
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore, decode_payload
from amane.sources import store as store_module
from amane.sources.backfill import BackfillItem, write_snapshots
from amane.sources.film_delete import delete_film_sources
from amane.sources.store import SCHEMA_VERSION, StoreClosedError, is_empty_snapshot, is_sources_file, redact_url
from amane.undo.discard import _insert_rows, encode_row

NOW = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)


def _page(body: bytes = b"<html>detail</html>", status: int = 200, **kw) -> CapturedPage:
    return CapturedPage(
        method="GET",
        url="https://x.test/d/1",
        final_url=None,
        http_status=status,
        content_type="text/html",
        fetched_at=NOW,
        rendered=False,
        truncated=False,
        body=body,
        **kw,
    )


def _obs(key: str = "dmm", title: str = "标题", pages: list[CapturedPage] | None = None, **extra) -> SiteObservation:
    return SiteObservation(
        key=key,
        payload={"number": "AAA-001", "title": title, **extra},
        detail_url="https://x.test/d/1",
        fetched_at=NOW,
        pages=pages if pages is not None else [_page()],
        duration_ms=12,
    )


@pytest.fixture
def stores(tmp_path: Path) -> tuple[SourcesStore, RawPageStore]:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    return SourcesStore(tmp_path / SOURCES_DB_NAME, pages), pages


async def _record(store: SourcesStore, observations=(), attempts=(), **kw) -> dict[str, str]:
    return await store.record_observations(
        subject_kind="movie",
        subject_key="AAA-001",
        observations=observations,
        attempts=attempts,
        task_id=kw.pop("task_id", 7),
        **kw,
    )


async def _all(store: SourcesStore, table: str) -> list[dict]:
    conn = await store.connection()
    return await ao.history_rows(conn, table)


@pytest.mark.asyncio
async def test_creates_tables_and_version(tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    assert not (tmp_path / SOURCES_DB_NAME).exists()  # 惰性建连
    await store.connection()
    await store.close()
    with sqlite3.connect(tmp_path / SOURCES_DB_NAME) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        cols = {r[1] for r in conn.execute("PRAGMA table_info(snapshots)")}
    assert {"snapshots", "snapshot_seen", "page_fetches", "fetch_attempts"} <= tables
    assert {"purge_log", "purged_snapshots"} <= tables
    assert "resource_fetches" in tables
    assert set(ao.COMMON_COLUMNS) <= cols and {"payload_sha256", "payload", "time_basis", "page_shas"} <= cols


@pytest.mark.asyncio
async def test_newer_schema_version_is_refused(tmp_path: Path) -> None:
    with sqlite3.connect(tmp_path / SOURCES_DB_NAME) as conn:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    with pytest.raises(RuntimeError, match="比本程序认识的新"):
        await store.connection()
    # 记录接口不抛 (旁路): 只记 error, 返回空
    assert await _record(store, [_obs()]) == {}


@pytest.mark.asyncio
async def test_first_write_returns_hashes_and_stores_canonical_payload(stores) -> None:
    store, pages = stores
    hashes = await _record(store, [_obs("dmm"), _obs("javdb:zh_cn", title="另一个")], metadata_id=5)
    assert set(hashes) == {"dmm", "javdb:zh_cn"}
    rows = {r["site_key"]: r for r in await _all(store, "snapshots")}
    assert (
        rows["dmm"]["payload_sha256"]
        == hashes["dmm"]
        == raw_archive.payload_sha256({"number": "AAA-001", "title": "标题"})
    )
    assert decode_payload(rows["dmm"]["payload"]) == {"number": "AAA-001", "title": "标题"}
    assert rows["dmm"]["metadata_id"] == 5 and rows["dmm"]["task_id"] == 7 and rows["dmm"]["time_basis"] == "observed"
    assert rows["dmm"]["superseded_by"] is None and rows["dmm"]["http_status"] == 200
    fetches = await _all(store, "page_fetches")
    assert len(fetches) == 2 and fetches[0]["snapshot_id"] == rows["dmm"]["id"]
    assert await pages.get(fetches[0]["page_sha256"]) == b"<html>detail</html>"
    await store.close()
    await pages.close()


@pytest.mark.asyncio
async def test_marks_do_not_change_hash(stores) -> None:
    store, _ = stores
    a = await _record(store, [_obs()])
    b = await _record(store, [_obs(_identity={"state": "held"})])
    assert a == b
    assert len(await _all(store, "snapshots")) == 1


@pytest.mark.asyncio
async def test_same_hash_only_writes_seen(stores) -> None:
    store, _ = stores
    first = await _record(store, [_obs()])
    second = await _record(store, [_obs()])
    assert first == second
    snaps = await _all(store, "snapshots")
    seen = await _all(store, "snapshot_seen")
    assert len(snaps) == 1 and len(seen) == 1
    assert seen[0]["snapshot_id"] == snaps[0]["id"] and seen[0]["task_id"] == 7
    # 页面观测照记, 指向当前快照与 seen 行
    fetches = await _all(store, "page_fetches")
    assert len(fetches) == 2 and fetches[1]["seen_id"] == seen[0]["id"] and fetches[1]["snapshot_id"] == snaps[0]["id"]
    assert fetches[0]["page_sha256"] == fetches[1]["page_sha256"]


@pytest.mark.asyncio
async def test_changed_content_supersedes_old_row(stores) -> None:
    store, _ = stores
    await _record(store, [_obs(title="旧")])
    await _record(store, [_obs(title="新")])
    old, new = await _all(store, "snapshots")
    assert old["superseded_by"] == new["id"] and old["superseded_at"] is not None
    assert new["superseded_by"] is None
    assert decode_payload(old["payload"])["title"] == "旧"  # 旧行保留
    conn = await store.connection()
    current = await ao.current_rows(conn, "snapshots", {"subject_key": "AAA-001", "site_key": "dmm"})
    assert [r["id"] for r in current] == [new["id"]]
    # 别的站互不影响
    await _record(store, [_obs("javdb", title="旧")])
    assert len([r for r in await _all(store, "snapshots") if r["superseded_by"] is None]) == 2


@pytest.mark.asyncio
async def test_failed_or_empty_never_supersede(stores) -> None:
    store, _ = stores
    await _record(store, [_obs()])
    empty = SiteObservation("dmm", {"number": "AAA-001", "title": None, "actors": [], "tags": []}, None, NOW, [_page()])
    attempts = [
        FetchAttempt("javdb", "miss", NOW, pages=[_page(status=404)]),
        FetchAttempt("javbus", "clue_mismatch", NOW),
        FetchAttempt("r18dev", "error", NOW, reason="timeout"),
        FetchAttempt("heyzo", "miss", NOW, pages=[_page(status=503)]),
    ]
    hashes = await _record(store, [empty], attempts)
    assert hashes == {}
    snaps = await _all(store, "snapshots")
    assert len(snaps) == 1 and snaps[0]["superseded_by"] is None
    got = {r["site_key"]: r for r in await _all(store, "fetch_attempts")}
    assert got["dmm"]["outcome"] == "empty"
    assert got["javdb"]["outcome"] == "miss" and got["javdb"]["http_status"] == 404
    assert got["javbus"]["outcome"] == "clue_mismatch"
    assert got["r18dev"]["outcome"] == "error" and got["r18dev"]["reason"] == "timeout"
    assert got["heyzo"]["outcome"] == "http_error" and got["heyzo"]["http_status"] == 503
    assert len(await _all(store, "snapshot_seen")) == 0


@pytest.mark.asyncio
async def test_truncated_page_is_recorded_without_body(stores) -> None:
    store, pages = stores
    big = dataclasses.replace(_page(body=b""), truncated=True)
    await _record(store, [_obs(pages=[big])])
    (fetch,) = await _all(store, "page_fetches")
    assert fetch["truncated"] == 1 and fetch["page_sha256"] is None
    (snap,) = await _all(store, "snapshots")
    assert snap["page_shas"] is None
    await pages.close()


@pytest.mark.asyncio
async def test_one_transaction_rolls_back_everything(stores, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ = stores
    await _record(store, [_obs("dmm")])
    real = ao.append_row
    calls = {"n": 0}

    async def flaky(conn, table, values, **kw):
        if table == "snapshots":
            calls["n"] += 1
            if calls["n"] == 2:
                raise sqlite3.OperationalError("disk full")
        return await real(conn, table, values, **kw)

    monkeypatch.setattr(ao, "append_row", flaky)
    result = await _record(store, [_obs("dmm", title="变了"), _obs("javdb")], [FetchAttempt("heyzo", "miss", NOW)])
    assert result == {}  # 失败只记 error, 不抛
    monkeypatch.undo()
    snaps = await _all(store, "snapshots")
    assert [(r["site_key"], r["superseded_by"]) for r in snaps] == [("dmm", None)]  # 第一个站的改动也回滚了
    assert await _all(store, "fetch_attempts") == []
    # 之后仍可正常写
    assert set(await _record(store, [_obs("javdb")])) == {"javdb"}


def test_is_sources_file() -> None:
    assert is_sources_file("sources.db") and is_sources_file("SOURCES.DB-wal") and not is_sources_file("raw-pages.db")


@pytest.mark.asyncio
async def test_sibling_entries_do_not_supersede_each_other(stores) -> None:
    """同号兄弟条目 (同站、不同详情页) 的快照键不同, 各自是当前行."""
    store, _ = stores
    a = dataclasses.replace(_obs("dmm", title="版本甲"), detail_url="https://x.test/d/a")
    b = dataclasses.replace(_obs("dmm", title="版本乙"), detail_url="https://x.test/d/b")
    await _record(store, [a])
    await _record(store, [b])
    snaps = await _all(store, "snapshots")
    assert [(r["detail_url"], r["superseded_by"]) for r in snaps] == [
        ("https://x.test/d/a", None),
        ("https://x.test/d/b", None),
    ]
    # 同一详情页内容变了才取代自己那一行
    await _record(store, [dataclasses.replace(a, payload={**a.payload, "title": "版本甲 改"})])
    snaps = await _all(store, "snapshots")
    assert [(r["detail_url"], r["superseded_by"] is None) for r in snaps] == [
        ("https://x.test/d/a", False),
        ("https://x.test/d/b", True),
        ("https://x.test/d/a", True),
    ]


@pytest.mark.asyncio
async def test_empty_detail_url_takes_part_as_empty_string(stores) -> None:
    store, _ = stores
    none_url = dataclasses.replace(_obs("dmm", title="甲"), detail_url=None)
    await _record(store, [none_url])
    await _record(store, [dataclasses.replace(none_url, payload={**none_url.payload, "title": "乙"}, detail_url="")])
    snaps = await _all(store, "snapshots")
    assert [(r["detail_url"], r["superseded_by"] is None) for r in snaps] == [("", False), ("", True)]
    await _record(
        store, [dataclasses.replace(none_url, payload={**none_url.payload, "title": "乙"})]
    )  # 同内容: 只写 seen
    assert len(await _all(store, "snapshots")) == 2 and len(await _all(store, "snapshot_seen")) == 1


@pytest.mark.asyncio
async def test_migration_1_to_2_normalizes_detail_url_and_replaces_key_index(tmp_path: Path) -> None:
    path = tmp_path / SOURCES_DB_NAME
    store = SourcesStore(path)
    await store.connection()
    await store.close()
    sha = raw_archive.payload_sha256({"number": "AAA-001", "title": "旧"})
    with sqlite3.connect(path) as conn:  # 退回 v1 的样子: 旧三列键索引、空 detail_url 为 NULL
        conn.execute("DROP INDEX IF EXISTS ix_snapshots_key2")
        conn.execute("CREATE INDEX ix_snapshots_key ON snapshots(subject_kind, subject_key, site_key)")
        conn.execute("DROP TABLE purge_log")
        conn.execute("DROP TABLE purged_snapshots")
        conn.execute(
            "INSERT INTO snapshots (subject_kind, subject_key, site_key, payload_sha256, payload, detail_url, fetched_at,"
            " time_basis, created_at, code_version, source) VALUES ('movie','AAA-001','dmm',?,x'00',NULL,'2026-12-01T00:00:00+00:00',"
            "'observed','2026-12-01T00:00:00+00:00','t','scrape')",
            (sha,),
        )
        conn.execute("PRAGMA user_version = 1")
    store = SourcesStore(path)
    conn2 = await store.connection()
    async with conn2.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone() or (0,))[0] == SCHEMA_VERSION
    async with conn2.execute("SELECT detail_url FROM snapshots") as cur:
        assert [r[0] for r in await cur.fetchall()] == [""]
    async with conn2.execute("SELECT name FROM sqlite_master WHERE type IN ('index','table')") as cur:
        names = {r[0] for r in await cur.fetchall()}
    assert (
        "ix_snapshots_key" not in names and "ix_snapshots_key2" in names and {"purge_log", "purged_snapshots"} <= names
    )
    await store.close()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        (
            "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc00001/?i3_ref=search&i3_ord=3",
            "https://www.dmm.co.jp/mono/dvd/-/detail/=/cid=abc00001/",
        ),
        ("https://x.test/d?id=7&utm_source=a&UTM_medium=b&dmmref=zz&i3_ord=1", "https://x.test/d?id=7"),
        ("https://x.test/d?b=2&a=1", "https://x.test/d?b=2&a=1"),  # 参数顺序原样, 不排序
        ("https://x.test/d?a=1&b=2#top", "https://x.test/d?a=1&b=2"),  # 去掉 #fragment
        ("HTTPS://X.Test/Path?Id=5", "https://x.test/Path?Id=5"),  # 协议与主机转小写, 路径与标识参数的大小写不动
        ("https://x.test/d?id=1&id=2", "https://x.test/d?id=1&id=2"),  # 重复的标识参数都留着
        ("https://x.test/d?flag=&id=1", "https://x.test/d?flag=&id=1"),  # 空值参数保留
        ("AAA-001", "AAA-001"),  # 不是网址的原样返回
        # 建议 2: 只删跟踪参数, 其余字节原样 (不重新编码)
        (
            "https://x.test/d?q=%82%A0%82%A2&i3_ord=1&id=7",
            "https://x.test/d?q=%82%A0%82%A2&id=7",
        ),  # 非 UTF-8 的百分号编码
        ("https://x.test/d?q=%E3%81%82&utm_x=1", "https://x.test/d?q=%E3%81%82"),
        ("https://x.test/d?flag&id=1&dmmref=a", "https://x.test/d?flag&id=1"),  # 只有键没有值
        ("https://x.test/d?a=1&&b&c=%2f%2F", "https://x.test/d?a=1&&b&c=%2f%2F"),  # 空段、大小写不同的编码都原样
        ("https://x.test/d?I3_ORD=1&Fbclid=2&k=v+w", "https://x.test/d?k=v+w"),  # 跟踪参数名不分大小写; + 不动
        # 建议 7: 只把主机名转小写, userinfo 原样 (区分大小写)
        ("HTTPS://UsEr:PaSs@X.Test/p?i3_ord=1", "https://UsEr:PaSs@x.test/p"),
        ("https://x.test/p@q?a=b@C", "https://x.test/p@q?a=b@C"),
    ],
)
def test_normalize_detail_url(raw: str | None, expected: str) -> None:
    assert normalize_detail_url(raw) == expected
    assert normalize_detail_url(expected) == expected  # 幂等


@pytest.mark.asyncio
async def test_same_film_with_different_search_position_records_one_seen_not_a_new_row(stores) -> None:
    """dmm 的详情页网址都带 ``i3_ref`` / ``i3_ord`` (搜索结果里的位置): 同一部片位置不同, 不能当成新条目."""
    store, _ = stores
    base = "https://x.test/detail/cid=abc00001/"
    first = dataclasses.replace(_obs("dmm", title="同一部"), detail_url=f"{base}?i3_ref=search&i3_ord=1")
    second = dataclasses.replace(_obs("dmm", title="同一部"), detail_url=f"{base}?i3_ref=search&i3_ord=7")
    await _record(store, [first])
    await _record(store, [second])
    snaps = await _all(store, "snapshots")
    assert [(r["detail_url"], r["superseded_by"]) for r in snaps] == [(base, None)]
    assert len(await _all(store, "snapshot_seen")) == 1
    # 内容变了: 取代同一行, 同键仍只有一条当前行 (原来会变成两条当前行)
    third = dataclasses.replace(
        _obs("dmm", title="同一部 改"), detail_url=f"{base}?i3_ref=search&i3_ord=9&utm_campaign=x"
    )
    await _record(store, [third])
    snaps = await _all(store, "snapshots")
    assert [(r["detail_url"], r["superseded_by"] is None) for r in snaps] == [(base, False), (base, True)]
    # 标识参数不同才是不同条目
    other = dataclasses.replace(_obs("dmm", title="另一条"), detail_url=f"{base}?id=2&i3_ord=1")
    await _record(store, [other])
    assert sorted(r["detail_url"] for r in await _all(store, "snapshots") if r["superseded_by"] is None) == [
        base,
        f"{base}?id=2",
    ]


@pytest.mark.asyncio
async def test_migration_2_to_3_renormalizes_detail_url_and_merges_current_rows(tmp_path: Path) -> None:
    path = tmp_path / SOURCES_DB_NAME
    store = SourcesStore(path)
    await store.connection()
    await store.close()
    base = "https://x.test/detail/cid=abc00001/"
    sha1 = raw_archive.payload_sha256({"number": "AAA-001", "title": "一"})
    sha2 = raw_archive.payload_sha256({"number": "AAA-001", "title": "二"})

    def row(url: str, sha: str, fetched: str, superseded: tuple[str, int] | None = None) -> tuple:
        return (sha, url, fetched, superseded[0] if superseded else None, superseded[1] if superseded else None)

    with sqlite3.connect(path) as conn:  # 退回 v2 的样子: 网址带跟踪参数, 同一部片有两条当前行
        for params in (
            row(f"{base}?i3_ord=1", sha1, "2026-12-01T00:00:00+00:00"),
            row(f"{base}?i3_ord=5", sha2, "2026-12-03T00:00:00+00:00"),
            row(f"{base}?i3_ord=2", sha1, "2026-11-01T00:00:00+00:00", ("2026-11-02T00:00:00+00:00", 1)),
            row("", sha1, "2026-12-02T00:00:00+00:00"),
        ):
            conn.execute(
                "INSERT INTO snapshots (subject_kind, subject_key, site_key, payload_sha256, payload, detail_url, fetched_at,"
                " superseded_at, superseded_by, time_basis, created_at, code_version, source) VALUES "
                "('movie','AAA-001','dmm',?,x'00',?,?,?,?,'observed','2026-12-01T00:00:00+00:00','t','scrape')",
                params,
            )
        conn.execute("PRAGMA user_version = 2")
    store = SourcesStore(path)
    conn2 = await store.connection()
    async with conn2.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone() or (0,))[0] == SCHEMA_VERSION == 10
    rows = {r["id"]: r for r in await ao.history_rows(conn2, "snapshots")}
    assert [rows[i]["detail_url"] for i in (1, 2, 3, 4)] == [base, base, base, ""]
    # 同键两条当前行: 抓取时间最晚的 (2) 留作当前行, 另一条 (1) 被它取代, superseded_at 不早于自己的 fetched_at
    assert rows[2]["superseded_by"] is None
    assert (rows[1]["superseded_by"], rows[1]["superseded_at"]) == (2, "2026-12-03T00:00:00+00:00")
    assert (rows[3]["superseded_by"], rows[3]["superseded_at"]) == (1, "2026-11-02T00:00:00+00:00")  # 已被取代的不动
    assert rows[4]["superseded_by"] is None  # 空网址是另一个键
    for r in rows.values():
        assert r["superseded_at"] is None or r["superseded_at"] >= r["fetched_at"]
    await store.close()
    # 重开不重复迁移
    store = SourcesStore(path)
    again = await ao.history_rows(await store.connection(), "snapshots")
    assert [(r["id"], r["superseded_by"]) for r in again] == [(r["id"], r["superseded_by"]) for r in rows.values()]
    await store.close()


@pytest.mark.asyncio
async def test_same_film_with_different_search_rank_only_records_seen(tmp_path: Path) -> None:
    """同一部片、内容完全一样, 只有 dmm 详情网址里的 ``i3_ord`` 不同: 规范化后哈希相同, 只记 seen; 第二层现算的哈希与第一层返回的一致."""

    def observation(rank: int) -> SiteObservation:
        meta = {
            "number": "AAA-001",
            "title": "T",
            "source_url": f"https://dmm.test/d/?id=abc&i3_ref=search&i3_ord={rank}",
        }
        normalized = {**meta, "source_url": normalize_detail_url(str(meta["source_url"]))}
        return SiteObservation(key="dmm", payload=normalized, detail_url=normalized["source_url"], fetched_at=NOW)

    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    first = await store.record_observations(subject_kind="movie", subject_key="AAA-001", observations=[observation(1)])
    second = await store.record_observations(subject_kind="movie", subject_key="AAA-001", observations=[observation(9)])
    assert first == second
    conn = await store.connection()
    assert len(await ao.history_rows(conn, "snapshots")) == 1
    assert len(await ao.history_rows(conn, "snapshot_seen")) == 1
    assert first["dmm"] == payload_sha256(observation(3).payload)  # 第二层按 raw 现算的哈希
    await store.close()


def test_is_empty_snapshot_ignores_number_and_source_url() -> None:
    """小问题: 只有番号与详情网址 (没有任何内容字段) 的结果不算快照."""

    assert is_empty_snapshot({"number": "AAA-001", "source_url": "https://x/1", "title": None, "actors": []})
    assert is_empty_snapshot({"number": "AAA-001", "_stale": True})
    assert not is_empty_snapshot({"number": "AAA-001", "source_url": "https://x/1", "title": "t"})


@pytest.mark.asyncio
async def test_unchanged_observation_keeps_page_metadata_but_not_the_body(stores) -> None:
    """建议: 内容没变、只写 seen 的观测记页面元信息 (含大小) 与哈希, 不再存正文; ``snapshot_seen.page_shas`` 只记真存进原文库的."""
    store, pages = stores
    await _record(store, [_obs()])
    stored_before = await pages.list_shas(None, 100)
    again = _obs(pages=[_page(b"<html>detail, rendered again with a different banner</html>")])
    await _record(store, [again])
    assert await pages.list_shas(None, 100) == stored_before  # 原文库没有增长
    (seen,) = await _all(store, "snapshot_seen")
    assert not seen["page_shas"]  # 没存的不写进 seen
    fetches = [f for f in await _all(store, "page_fetches") if f["seen_id"] is not None]
    assert len(fetches) == 1 and fetches[0]["page_sha256"] and fetches[0]["size"] == len(again.pages[0].body)


@pytest.mark.asyncio
async def test_page_fetch_urls_are_redacted_but_keep_everything_else(stores) -> None:
    """建议: 页面网址里像凭据的参数 (token / session / key ...) 入库前把值换成 ***, 其余参数原样."""
    store, _ = stores
    page = dataclasses.replace(
        _page(),
        url="https://x.test/d/1?cid=abc&token=SECRET&SessionId=S2&i3_ord=1#frag",
        final_url="https://x.test/final?api_key=K&page=2",
    )
    await _record(store, [_obs(pages=[page])])
    (row,) = await _all(store, "page_fetches")
    assert row["url"] == "https://x.test/d/1?cid=abc&token=***&SessionId=***&i3_ord=1#frag"
    assert row["final_url"] == "https://x.test/final?api_key=***&page=2"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 名字按词边界判, 不误伤 author / keyword / side / design / monkey
        (
            "https://x.test/d?author=A&keyword=K&side=1&design=D&monkey=M",
            "https://x.test/d?author=A&keyword=K&side=1&design=D&monkey=M",
        ),
        (
            "https://x.test/d?api_key=1&apikey=2&access_token=3&Auth=4&SessionId=5&sid=6&key=7",
            "https://x.test/d?api_key=***&apikey=***&access_token=***&Auth=***&SessionId=***&sid=***&key=***",
        ),
        (
            "https://x.test/d?sig=1&signature=2&session=3&x-amz-signature=4&cid=abc",
            "https://x.test/d?sig=***&signature=***&session=***&x-amz-signature=***&cid=abc",
        ),
        ("https://x.test/d?cid=abc&token=SECRET&i3_ord=1", "https://x.test/d?cid=abc&token=***&i3_ord=1"),
        # userinfo
        ("https://user:pw@x.test/d?cid=1", "https://***@x.test/d?cid=1"),
        ("https://x.test/d@e?cid=a@b", "https://x.test/d@e?cid=a@b"),  # 路径 / 查询里的 @ 不是 userinfo
        # fragment
        ("https://x.test/d?cid=1#access_token=ABC&view=2", "https://x.test/d?cid=1#access_token=***&view=2"),
        ("https://x.test/d#section-2", "https://x.test/d#section-2"),
        # 按字节原样: 非 UTF-8 百分号编码、只有键没有值、空段、大小写不同的编码都不动
        ("https://x.test/d?q=%82%A0&flag&&c=%2f%2F&token=t", "https://x.test/d?q=%82%A0&flag&&c=%2f%2F&token=***"),
        ("https://x.test/d?to%6Ben=SECRET&a=1", "https://x.test/d?to%6Ben=***&a=1"),  # 名字里的百分号编码也认
        ("AAA-001", "AAA-001"),
        ("", ""),
    ],
)
def test_redact_url(raw: str, expected: str) -> None:
    assert redact_url(raw) == expected


@pytest.mark.asyncio
async def test_put_many_stores_a_batch_in_one_transaction(tmp_path: Path) -> None:
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    first = await pages.put_many([(b"a", "text/html"), (b"b", "text/html"), (b"a", "text/html")])
    assert first[0] == first[2] and first[0] != first[1] and len(await pages.list_shas(None, 100)) == 2
    assert await pages.put_many([]) == []
    await pages.close()


@pytest.mark.asyncio
async def test_resource_fetch_is_queued_while_the_write_lock_is_held_and_drained_after(stores) -> None:
    """建议 6: 写入锁被占着 (清理 / 回填) 时 ``record_resource_fetch`` 不等锁, 放进内存队列, 锁释放后补写, 先后顺序不变."""
    store, _ = stores
    await store.connection()
    async with store.write_lock:
        rid = await asyncio.wait_for(store.record_resource_fetch(url="https://s/a.jpg", outcome="ok"), timeout=2)
        assert rid is None  # 没当场写
        assert (
            await asyncio.wait_for(store.record_resource_fetch(url="https://s/a.jpg", outcome="redownloaded"), 2)
            is None
        )
    await store.flush()
    rows = await _all(store, "resource_fetches")
    assert [r["outcome"] for r in rows] == ["ok", "redownloaded"] and rows[0]["superseded_by"] == rows[1]["id"]


@pytest.mark.asyncio
async def test_resource_fetch_queue_overflow_drops_new_rows_and_logs_an_error(stores, monkeypatch) -> None:
    monkeypatch.setattr(store_module, "PENDING_RESOURCE_FETCHES_MAX", 2)
    store, _ = stores
    await store.connection()
    with structlog.testing.capture_logs() as logs:
        async with store.write_lock:
            for index in range(5):
                await asyncio.wait_for(store.record_resource_fetch(url=f"https://s/{index}.jpg", outcome="ok"), 2)
        await store.flush()
    assert [r["url"] for r in await _all(store, "resource_fetches")] == ["https://s/0.jpg", "https://s/1.jpg"]
    errors = [e for e in logs if e["log_level"] == "error"]
    assert [e["event"] for e in errors if "dropped" in e] == [
        "sources resource fetch queue overflowed: records dropped"
    ]
    assert next(e for e in errors if "dropped" in e)["dropped"] == 3  # 5 行进来, 2 行排上, 丢了 3 行
    assert any(e["event"] == "sources resource fetch queue full, dropping records" for e in errors)  # 溢出当场也记一次


@pytest.mark.asyncio
async def test_resource_fetch_queue_is_written_in_batches_releasing_the_lock_between(stores, monkeypatch) -> None:
    """清理审核第 3 轮建议 3: 补写队列每次拿锁只写一批 (一个事务), 批与批之间放锁, 别的写入能插进来."""
    monkeypatch.setattr(store_module, "RESOURCE_FETCH_BATCH", 2)
    store, _ = stores
    await store.connection()
    events: list[str] = []
    real = store._write_resource_batch

    async def spy(conn, batch):
        events.append(f"batch{len(batch)}")
        await real(conn, batch)

    monkeypatch.setattr(store, "_write_resource_batch", spy)

    async def competitor() -> None:
        async with store.write_lock:
            events.append("competitor")

    async with store.write_lock:
        for index in range(5):
            await store.record_resource_fetch(url=f"https://s/{index}.jpg", outcome="ok")
        rival = asyncio.get_running_loop().create_task(competitor())  # 清理 / 回填之类的别的写入, 排在补写之后拿锁
        await asyncio.sleep(0)
    await store.flush()
    await rival
    assert events[0] == "batch2" and events.count("batch2") == 2 and events[-1] == "batch1"
    assert "competitor" in events[1:-1]  # 补写没有一口气占着锁写完
    assert len(await _all(store, "resource_fetches")) == 5


@pytest.mark.asyncio
async def test_queue_drain_with_unavailable_db_logs_how_many_were_dropped(tmp_path: Path) -> None:
    """清理审核第 3 轮建议 4: 补写时库打不开, 清队列前记 error 并写明丢了几条."""
    path = tmp_path / SOURCES_DB_NAME
    path.write_bytes(b"not sqlite" * 20)
    store = SourcesStore(path)
    with structlog.testing.capture_logs() as logs:
        async with store.write_lock:
            for index in range(3):
                await store.record_resource_fetch(url=f"https://s/{index}.jpg", outcome="ok")
        await store.flush()
    dropped = [e for e in logs if e["log_level"] == "error" and e.get("dropped") == 3]
    assert len(dropped) == 1 and "queued resource fetch records dropped" in dropped[0]["event"]


@pytest.mark.asyncio
async def test_raw_pages_unavailable_degrades_to_metadata_only_snapshots(tmp_path: Path) -> None:
    """清理审核第 3 轮建议 1: raw-pages.db 不可用时快照照写, 页面只记元信息, 正文哈希记空, 并记 error."""
    pages_path = tmp_path / RAW_PAGES_DB_NAME
    pages_path.write_bytes(b"garbage" * 30)
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, RawPageStore(pages_path))
    with structlog.testing.capture_logs() as logs:
        hashes = await _record(store, [_obs()], [FetchAttempt("r18dev", "miss", NOW, pages=[_page(b"x")])])
    assert set(hashes) == {"dmm"}
    (snap,) = await _all(store, "snapshots")
    assert snap["page_shas"] is None
    fetches = await _all(store, "page_fetches")
    assert len(fetches) == 2 and all(f["page_sha256"] is None and f["size"] for f in fetches)
    assert any(e["log_level"] == "error" and "raw pages store unavailable" in e["event"] for e in logs)
    await store.close()


@pytest.mark.asyncio
async def test_a_snapshot_that_never_had_a_body_gets_one_the_next_time_even_if_unchanged(stores) -> None:
    """第 2 轮必修 1: 回填出来的行 (没有原文) 之后实时刮到同样内容: 存 1 份原文并记进 seen; 再来一次内容没变, 原文库不再增长."""
    store, pages = stores
    await _record(store, [_obs(pages=[])])  # 回填: 有快照, 没有页面
    assert await pages.list_shas(None, 100) == []
    await _record(store, [_obs()])  # 实时, 同内容
    first = await pages.list_shas(None, 100)
    assert len(first) == 1
    seen = await _all(store, "snapshot_seen")
    assert len(seen) == 1 and seen[0]["page_shas"]  # 这次存了, 记进这条 seen
    await _record(store, [_obs(pages=[_page(b"<html>another render</html>")])])  # 再来一次, 内容没变
    assert await pages.list_shas(None, 100) == first
    assert not (await _all(store, "snapshot_seen"))[1]["page_shas"]


@pytest.mark.asyncio
async def test_unchanged_in_one_batch_stores_the_body_once_when_nothing_was_stored_before(stores) -> None:
    store, pages = stores
    await _record(store, [_obs(pages=[])])
    await _record(store, [_obs(pages=[_page(b"A")]), _obs(pages=[_page(b"B")])])  # 同一批里两条同键同内容
    assert len(await pages.list_shas(None, 100)) == 1


@pytest.mark.asyncio
async def test_close_closes_the_connection_even_when_cancelled(stores, monkeypatch) -> None:
    """第 3 轮建议 7: close() 在 flush 时被取消, 连接照样关掉."""
    store, _ = stores
    await store.connection()

    async def hang() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(store, "flush", hang)
    task = asyncio.get_running_loop().create_task(store.close())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store._conn is None


@pytest.mark.asyncio
async def test_migration_5_to_6_adds_the_columns_and_keeps_rows(tmp_path: Path) -> None:
    path = tmp_path / SOURCES_DB_NAME
    store = SourcesStore(path)
    await store.connection()
    await store.close()
    with sqlite3.connect(path) as conn:  # 退回 v5: 去掉 v6 补的列 (SQLite 3.35+ 支持 DROP COLUMN)
        conn.execute("ALTER TABLE snapshots DROP COLUMN restored_at")
        conn.execute("ALTER TABLE resource_fetches DROP COLUMN restored_at")
        conn.execute("ALTER TABLE page_fetches DROP COLUMN size")
        conn.execute("PRAGMA user_version = 5")
    store = SourcesStore(path)
    conn2 = await store.connection()
    async with conn2.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone() or (0,))[0] == SCHEMA_VERSION
    for table, column in (("snapshots", "restored_at"), ("resource_fetches", "restored_at"), ("page_fetches", "size")):
        async with conn2.execute(f"PRAGMA table_info({table})") as cur:
            assert column in {r[1] for r in await cur.fetchall()}, (table, column)
    await store.close()


@pytest.mark.asyncio
async def test_only_miss_attempts_keep_search_pages(stores) -> None:
    """没找到的尝试带搜索页 (记元信息与正文); 出错与线索对不上的尝试不带 (引擎只在 miss 时把搜索页交过来)."""
    store, pages = stores
    attempts = [
        FetchAttempt("javdb", "miss", NOW, pages=[_page(b"<html>search</html>", status=200)]),
        FetchAttempt("javbus", "clue_mismatch", NOW),
        FetchAttempt("r18dev", "error", NOW, reason="timeout"),
    ]
    await _record(store, attempts=attempts)
    fetches = await _all(store, "page_fetches")
    by_attempt = {a["site_key"]: a["id"] for a in await _all(store, "fetch_attempts")}
    assert [f["attempt_id"] for f in fetches] == [by_attempt["javdb"]]
    assert await pages.get(fetches[0]["page_sha256"]) == b"<html>search</html>"


@pytest.mark.asyncio
async def test_repeated_miss_same_url_different_body_keeps_both(stores) -> None:
    """同一网址、正文不同 (页面改版或后来出现了这部片): 两份正文都存, 两次尝试的 page_shas 都取得到."""
    store, pages = stores
    url = "https://x.test/s?q=1"

    def miss(body: bytes) -> FetchAttempt:
        return FetchAttempt("javdb", "miss", NOW, pages=[dataclasses.replace(_page(body), url=url)])

    await _record(store, attempts=[miss(b"first")])
    await _record(store, attempts=[miss(b"second")])
    attempts = await _all(store, "fetch_attempts")
    assert len(attempts) == 2
    got = []
    for attempt in attempts:
        shas = json.loads(attempt["page_shas"])
        assert len(shas) == 1
        got.append(await pages.get(shas[0]))
    assert got == [b"first", b"second"]


@pytest.mark.asyncio
async def test_repeated_miss_same_url_same_body_dedups_in_raw_pages(stores) -> None:
    """同一网址、正文相同: 原文库按 sha 去重只存一份, 两次尝试的 page_shas 都指向它."""
    store, pages = stores
    page = dataclasses.replace(_page(b"same"), url="https://x.test/s?q=1")
    await _record(store, attempts=[FetchAttempt("javdb", "miss", NOW, pages=[page])])
    await _record(store, attempts=[FetchAttempt("javdb", "miss", NOW, pages=[page])])
    shas = [json.loads(a["page_shas"]) for a in await _all(store, "fetch_attempts")]
    assert len(shas) == 2 and shas[0] == shas[1] and len(shas[0]) == 1
    assert await pages.get(shas[0][0]) == b"same"
    assert len({f["page_sha256"] for f in await _all(store, "page_fetches")}) == 1


@pytest.mark.asyncio
async def test_close_is_idempotent_and_blocks_reuse(tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    await store.connection()
    await store.close()
    await store.close()  # 重复关闭: 不报错, 什么也不做
    assert store.closed
    with pytest.raises(StoreClosedError):
        await store.connection()  # 关闭后不悄悄重新打开
    assert store._conn is None
    # 关闭后写入走旁路, 不抛 (第一层不挡刮削), 也不重新建连
    assert await store.record_observations(subject_kind="movie", subject_key="X", observations=[_obs()]) == {}
    assert store._conn is None


@pytest.mark.asyncio
async def test_close_without_open_then_reuse_raises(tmp_path: Path) -> None:
    store = SourcesStore(tmp_path / SOURCES_DB_NAME)
    await store.close()
    assert not (tmp_path / SOURCES_DB_NAME).exists()
    with pytest.raises(StoreClosedError):
        await store.connection()


@pytest.mark.asyncio
async def test_movie_actor_credits_reads_the_latest_snapshot_per_site(stores) -> None:
    store, _ = stores
    kinds = {"subject_kind": "movie", "subject_key": "AAA-001"}
    first = _obs(key="javdb", actors=[{"name": "旧名", "gender": "female"}])
    await store.record_observations(**kinds, metadata_id=7, observations=[first])
    second = _obs(key="javdb", actors=[{"name": "新名", "gender": "female"}, {"name": "另一人", "gender": "male"}])
    await store.record_observations(
        **kinds, metadata_id=7, observations=[second, _obs(key="dmm", actors=["字符串名"]), _obs(key="r18dev")]
    )
    other = {"subject_kind": "actor", "subject_key": "AAA-001"}
    await store.record_observations(**other, observations=[_obs(key="minnano", actors=[{"name": "x"}])])
    credits = await store.movie_actor_credits({7: "AAA-001", 8: "NONE-001"})
    assert credits == {7: {"javdb": (("新名", "female"), ("另一人", "male")), "dmm": (("字符串名", None),)}}
    assert await store.movie_actor_credits({}) == {}


@pytest.mark.asyncio
async def test_movie_actor_credits_falls_back_to_the_number_when_metadata_id_was_not_recorded(stores) -> None:
    store, _ = stores
    await store.record_observations(
        subject_kind="movie", subject_key="AAA-002", observations=[_obs(key="javdb", actors=[{"name": "某人"}])]
    )
    credits = await store.movie_actor_credits({9: "AAA-002"})
    assert credits == {9: {"javdb": (("某人", None),)}}


@pytest.mark.asyncio
async def test_movie_actor_credits_merges_sites_with_and_without_metadata_id(stores) -> None:
    """同一部片: 有的站快照记了 metadata_id, 有的站是 NULL, 两边都取到; 记着别的影片 id 的行不取."""
    store, _ = stores
    kinds = {"subject_kind": "movie", "subject_key": "AAA-003"}
    await store.record_observations(**kinds, metadata_id=5, observations=[_obs(key="javdb", actors=[{"name": "甲"}])])
    await store.record_observations(**kinds, observations=[_obs(key="javbus", actors=[{"name": "乙"}])])
    await store.record_observations(**kinds, metadata_id=99, observations=[_obs(key="dmm", actors=[{"name": "别片"}])])
    credits = await store.movie_actor_credits({5: "AAA-003"})
    assert credits == {5: {"javdb": (("甲", None),), "javbus": (("乙", None),)}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("writes", "expect"),
    [
        ([], None),  # 空库
        ([("snapshot", "backfill")], None),  # 只有回填写的行, 不算实时记录
        ([("attempt", "scrape")], "attempt"),  # 只有失败尝试也算启用
        ([("snapshot", "scrape")], "snapshot"),
        ([("snapshot", "backfill"), ("attempt", "scrape"), ("snapshot", "scrape")], "attempt"),  # 取两表里最早的
    ],
)
async def test_live_since_is_the_first_scrape_write(stores, writes: list[tuple[str, str]], expect: str | None) -> None:
    store, _ = stores
    stamps: dict[str, datetime] = {}
    for i, (kind, source) in enumerate(writes):
        if kind == "snapshot":
            await _record(store, [_obs(f"site{i}")], source=source)
        else:
            await _record(store, attempts=[FetchAttempt(f"site{i}", "miss", NOW)], source=source)
        table = "snapshots" if kind == "snapshot" else "fetch_attempts"
        row = (await _all(store, table))[-1]
        stamps.setdefault(kind, datetime.fromisoformat(row["created_at"]))
    got = await store.live_since()
    assert got == (stamps[expect] if expect else None)


@pytest.mark.asyncio
async def test_live_since_is_none_when_the_store_cannot_open(tmp_path: Path) -> None:
    (tmp_path / SOURCES_DB_NAME).write_bytes(b"not a sqlite file")
    assert await SourcesStore(tmp_path / SOURCES_DB_NAME).live_since() is None


@pytest.mark.asyncio
async def test_attempt_note_wins_over_batch_note(stores) -> None:
    store, _ = stores
    attempts = [FetchAttempt("javdb", "miss", NOW, note="单条"), FetchAttempt("javbus", "miss", NOW)]
    await _record(store, attempts=attempts, note="整批")
    rows = await _all(store, "fetch_attempts")
    assert {r["site_key"]: r["note"] for r in rows} == {"javdb": "单条", "javbus": "整批"}
    await store.close()


async def _raw_title(store: SourcesStore, film_id: int) -> str | None:
    raw = await store.current_movie_raw(film_id, "AAA-001", by_number=False)
    return raw["dmm"]["title"] if "dmm" in raw else None


async def _dangling(store: SourcesStore) -> list[int]:
    rows = await _all(store, "snapshots")
    ids = {r["id"] for r in rows}
    return [r["id"] for r in rows if r["superseded_by"] and r["superseded_by"] not in ids]


@pytest.fixture
def archive(tmp_path: Path):
    raw_archive.set_archive_dir(tmp_path / "archive")  # 没设归档目录时删片按「备份失败」拒删
    yield
    raw_archive.set_archive_dir(None)


async def _delete_film(store: SourcesStore, film_id: int, *, alive=(1,)) -> None:
    await delete_film_sources(
        store,
        [(film_id, "AAA-001")],
        numbers_with_siblings=("AAA-001",),
        urls_still_used=(),
        lineage_shas=(),
        films_alive=alive,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("second_title", ["乙", "甲"])
@pytest.mark.usefixtures("archive")
async def test_same_number_films_on_one_page_each_keep_their_own_snapshot(stores, second_title: str) -> None:
    store, _ = stores
    await _record(store, [_obs(title="甲")], metadata_id=1)
    await _record(store, [_obs(title=second_title)], metadata_id=2)
    assert await _raw_title(store, 1) == "甲"
    assert await _raw_title(store, 2) == second_title
    await _record(store, [_obs(title="甲改")], metadata_id=1)  # 各自的链各自取代
    assert await _raw_title(store, 1) == "甲改"
    assert await _raw_title(store, 2) == second_title
    await _delete_film(store, 2)
    assert await _raw_title(store, 1) == "甲改"
    assert await _dangling(store) == []
    await store.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_owned_content_replaces_unowned_row_and_delete_leaves_it_replaced_by_nothing(stores) -> None:
    store, _ = stores
    await _record(store, [_obs(title="旧")])
    await _record(store, [_obs(title="新")], metadata_id=2)
    old, new = await _all(store, "snapshots")
    assert old["superseded_by"] == new["id"]
    await _delete_film(store, 2)
    (row,) = await _all(store, "snapshots")
    assert row["id"] == old["id"] and row["superseded_by"] == 0 and row["superseded_at"] is not None
    await store.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_delete_restores_rows_an_older_version_let_a_sibling_supersede(stores) -> None:
    store, _ = stores
    await _record(store, [_obs(title="甲")], metadata_id=1)
    await _record(store, [_obs(title="乙")], metadata_id=2)
    first, second = await _all(store, "snapshots")
    conn = await store.connection()
    await conn.execute(
        "UPDATE snapshots SET superseded_by = ?, superseded_at = ? WHERE id = ?",
        [second["id"], second["created_at"], first["id"]],
    )
    await conn.commit()
    await _delete_film(store, 2)
    assert await _raw_title(store, 1) == "甲"
    assert await _dangling(store) == []
    await store.close()


@pytest.mark.asyncio
async def test_backfill_keeps_same_number_films_apart(stores) -> None:
    store, _ = stores
    items = [
        BackfillItem(
            subject_kind="movie",
            subject_key="AAA-001",
            site_key="dmm",
            payload={"number": "AAA-001", "title": title},
            detail_url="https://x.test/d/1",
            fetched_at=NOW,
            time_basis="task",
            metadata_id=film_id,
        )
        for film_id, title in ((1, "甲"), (2, "乙"))
    ]
    await write_snapshots(store, items)
    assert [await _raw_title(store, 1), await _raw_title(store, 2)] == ["甲", "乙"]
    await store.close()


async def _rows(store: SourcesStore) -> list[tuple[int, int | None, int | None]]:
    return [(r["id"], r["metadata_id"], r["superseded_by"]) for r in await _all(store, "snapshots")]


async def _point(store: SourcesStore, row_id: int, by: int) -> None:
    """造旧数据: 让 ``row_id`` 被 ``by`` 取代."""
    conn = await store.connection()
    await conn.execute("UPDATE snapshots SET superseded_by = ?, superseded_at = created_at WHERE id = ?", [by, row_id])
    await conn.commit()


async def _sha_of(store: SourcesStore, row_id: int) -> str:
    return next(r["payload_sha256"] for r in await _all(store, "snapshots") if r["id"] == row_id)


async def _delete(store: SourcesStore, films, *, lineage=(), alive=(), siblings=("AAA-001",), keep=None) -> None:
    shas = {await _sha_of(store, row_id) for row_id in lineage}
    await delete_film_sources(
        store,
        [(film, "AAA-001") for film in films],
        numbers_with_siblings=siblings,
        urls_still_used=(),
        lineage_shas=shas,
        films_alive=alive,
        keep=keep,
    )


@pytest.mark.asyncio
async def test_first_scrape_rows_are_claimed_once_the_film_exists(stores) -> None:
    store, _ = stores
    first: list[int] = []
    await _record(store, [_obs(title="甲")], unowned=first, siblings=False)  # 条目还没建
    await _record(store, [_obs(title="甲")], unowned=first, siblings=False)  # 又看到一次
    await store.claim_movie_snapshots(1, first)
    assert await _rows(store) == [(first[0], 1, None)]
    await _record(store, [_obs(title="乙")], metadata_id=2, siblings=True)  # 拆出来的同号片
    assert [await _raw_title(store, 1), await _raw_title(store, 2)] == ["甲", "乙"]
    await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["旧", "新"])
async def test_sibling_write_leaves_unowned_rows_alone(stores, title: str) -> None:
    store, _ = stores
    await _record(store, [_obs(title="旧")])
    await _record(store, [_obs(title=title)], metadata_id=2, siblings=True)
    assert [(m, by) for _, m, by in await _rows(store)] == [(None, None), (2, None)]
    assert await _raw_title(store, 2) == title
    await store.close()


@pytest.mark.asyncio
async def test_sole_film_claims_the_unowned_row_it_sees_again(stores) -> None:
    store, _ = stores
    await _record(store, [_obs(title="甲")])
    await _record(store, [_obs(title="甲")], metadata_id=1, siblings=False)
    assert [(m, by) for _, m, by in await _rows(store)] == [(1, None)]
    assert await _raw_title(store, 1) == "甲"
    await store.close()


@pytest.mark.asyncio
async def test_write_without_film_id_only_compares_and_replaces_unowned_rows(stores) -> None:
    store, _ = stores
    await _record(store, [_obs(title="甲")], metadata_id=1)
    await _record(store, [_obs(title="甲")])  # 内容与别的片相同也另起一行
    await _record(store, [_obs(title="乙")])
    first, second, third = await _rows(store)
    assert first[1:] == (1, None) and second[1:] == (None, third[0]) and third[1:] == (None, None)
    await store.close()


@pytest.mark.asyncio
async def test_unchanged_is_judged_against_the_films_own_row(stores) -> None:
    store, _pages = stores
    await _record(store, [_obs(title="甲", pages=[_page(b"<a>")])], metadata_id=1)
    await _record(store, [_obs(title="乙", pages=[_page(b"<b>")])], metadata_id=2)
    await _record(store, [_obs(title="甲", pages=[_page(b"<c>")])], metadata_id=2)  # 与别的片相同, 与自己的不同
    last = (await _all(store, "snapshots"))[-1]
    assert last["metadata_id"] == 2 and last["page_shas"] not in (None, "", "[]")
    await store.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_delete_does_not_let_the_other_film_read_revived_rows(stores) -> None:
    """S1: 删掉的片取代过的没归属行不改回当前."""
    store, _ = stores
    await _record(store, [dataclasses.replace(_obs(title="B二刮"), fetched_at=NOW)], metadata_id=2)
    await _record(store, [dataclasses.replace(_obs(title="A首刮"), fetched_at=NOW.replace(month=12, day=20))])
    await _record(store, [_obs(title="A二刮")], metadata_id=1)
    await _delete(store, [1], alive=(2,))
    raw = await store.current_movie_raw(2, "AAA-001", by_number=True)
    assert raw["dmm"]["title"] == "B二刮"
    assert await _dangling(store) == []
    await store.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_deleting_several_films_revives_nothing_of_theirs(stores) -> None:
    """S5: 一起删两部, 第 1 部留下的行不因第 2 部的行被删而改回当前."""
    store, _ = stores
    await _record(store, [_obs(title="甲")], metadata_id=1)
    await _record(store, [_obs(title="乙")], metadata_id=2)
    first, second = await _rows(store)
    await _point(store, first[0], second[0])
    await _delete(store, [1, 2], lineage=[first[0]], siblings=())
    assert await _rows(store) == [(first[0], 1, 0)]
    await store.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_delete_relinks_past_the_deleted_row_and_to_the_same_films_current_row(stores) -> None:
    store, _ = stores
    for title in ("一", "二", "三"):
        await _record(store, [_obs(title=title)], metadata_id=1)
    one, _two, three = await _rows(store)
    # 只删中间那行: 第一行改指第三行 (用番号归属的方式让两端留下)
    await _delete(store, [1], lineage=[one[0], three[0]], siblings=())
    assert await _rows(store) == [(one[0], 1, three[0]), (three[0], 1, None)]
    # 别的片的当前行被删, 本片另有当前行: 指向它
    await _record(store, [_obs(title="别")], metadata_id=2)
    other = (await _rows(store))[-1]
    await _point(store, one[0], other[0])
    await _delete(store, [2], alive=(1,))
    assert await _rows(store) == [(one[0], 1, three[0]), (three[0], 1, None)]
    await store.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_delete_revives_one_row_per_film_and_survives_a_loop(stores) -> None:
    store, _ = stores
    await _record(store, [_obs(title="一")], metadata_id=1)
    await _record(store, [_obs(title="二")], metadata_id=1)
    await _record(store, [_obs(title="别")], metadata_id=2)
    one, two, other = await _rows(store)
    await _point(store, one[0], other[0])
    await _point(store, two[0], other[0])
    await _delete(store, [2], alive=(1,))
    assert await _rows(store) == [(one[0], 1, two[0]), (two[0], 1, None)]

    await _record(store, [_obs(title="环甲")], metadata_id=3)
    await _record(store, [_obs(title="环乙")], metadata_id=3)
    a, b = (await _rows(store))[-2:]
    await _point(store, b[0], a[0])
    await _point(store, one[0], a[0])
    await _delete(store, [3], alive=(1,))
    assert await _dangling(store) == []
    await store.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_undo_of_a_film_delete_puts_the_pointers_back(stores) -> None:
    store, _ = stores
    await _record(store, [_obs(title="甲")], metadata_id=1)
    await _record(store, [_obs(title="甲改")], metadata_id=1)
    before = await _rows(store)
    kept: list = []

    async def keep(found) -> None:
        kept.extend(found)

    await _delete(store, [1], lineage=[before[0][0]], siblings=(), keep=keep)
    assert await _rows(store) == [(before[0][0], 1, 0)]
    for path, tables in kept:
        _insert_rows(str(path), {table: [encode_row(r) for r in rows] for table, rows in tables.items()})
    assert await _rows(store) == before
    await store.close()


@pytest.mark.asyncio
async def test_backfill_links_across_owned_and_unowned_rows(stores) -> None:
    store, _ = stores

    def item(title: str, film_id: int | None, month: int) -> BackfillItem:
        return BackfillItem(
            subject_kind="movie",
            subject_key="AAA-001",
            site_key="dmm",
            payload={"number": "AAA-001", "title": title},
            detail_url="https://x.test/d/1",
            fetched_at=NOW.replace(month=month),
            time_basis="task",
            metadata_id=film_id,
        )

    await write_snapshots(store, [item("无归属旧", None, 1)])
    await write_snapshots(store, [item("甲", 1, 2)])  # 更新的带归属项接到没归属的回填当前行上
    old, new = await _rows(store)
    assert old[2] == new[0] and new[1:] == (1, None)
    await write_snapshots(store, [item("无归属新", None, 3)])  # 键里只剩别的片名下的当前行: 另起一行, 不取代它
    assert (await _rows(store))[1:] == [new, (new[0] + 1, None, None)]
    await store.close()


@pytest.mark.asyncio
async def test_new_sibling_does_not_claim_an_old_row_it_only_sees_again(stores) -> None:
    """S6: 旧片的存量没归属行, 新同号片首刮看到同一份内容, 不认给新片; 它自己新写的行照认."""
    store, _ = stores
    await _record(store, [_obs(title="旧")])  # 旧片的存量行
    first: list[int] = []
    await _record(store, [_obs(title="旧")], unowned=first, siblings=True)  # 新片条目还没建
    await _record(store, [_obs(key="javbus", title="新站")], unowned=first, siblings=True)
    await store.claim_movie_snapshots(2, first)
    assert [(r["site_key"], r["metadata_id"]) for r in await _all(store, "snapshots")] == [("dmm", None), ("javbus", 2)]
    assert (await store.current_movie_raw(1, "AAA-001", by_number=True))["dmm"]["title"] == "旧"
    await store.close()


@pytest.mark.asyncio
async def test_claim_logs_each_row_once(stores) -> None:
    store, _ = stores
    first: list[int] = []
    await _record(store, [_obs(title="甲")], unowned=first, siblings=False)
    with structlog.testing.capture_logs() as logs:
        await store.claim_movie_snapshots(1, first)
        await store.claim_movie_snapshots(1, first)  # 归属只填一次
    claimed = [e for e in logs if e["event"] == "sources snapshot claimed"]
    assert [(e["number"], e["site"], e["snapshot"], e["metadata_id"]) for e in claimed] == [
        ("AAA-001", "dmm", first[0], 1)
    ]
    await store.close()


@pytest.mark.asyncio
async def test_q411_q499_same_number_films_keep_their_own_current_snapshot(stores) -> None:
    """(Q411 / Q499) 同号两部片同站同页内容不同: 当前行各有归属、互不取代, 删一部不留悬空指针."""
    store, _pages = stores
    await _record(store, [_obs("dmm", "甲片")], metadata_id=1)
    await _record(store, [_obs("dmm", "乙片")], metadata_id=2)

    current = [r for r in await _all(store, "snapshots") if r["superseded_by"] is None]
    assert sorted(r["metadata_id"] for r in current) == [1, 2]
    assert (await store.current_movie_raw(1, "AAA-001", by_number=False))["dmm"]["title"] == "甲片"
    assert await _dangling(store) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("archive")
async def test_write_during_film_delete_leaves_no_orphan_seen_rows(stores) -> None:
    """(fork, Q464) 删片备份期间同号又写进来: 删完不能留下指着已删快照的行."""
    store, _ = stores
    await _record(store, [_obs(title="甲")], metadata_id=2)
    writes: list[asyncio.Task] = []

    async def keep(_rows: object) -> None:
        writes.append(asyncio.create_task(_record(store, [_obs(title="甲")], metadata_id=2)))
        await asyncio.wait(writes, timeout=1)

    await _delete(store, [2], alive=(), siblings=(), keep=keep)
    await writes[0]

    snapshots = {r["id"] for r in await _all(store, "snapshots")}
    conn = await store.connection()
    async with conn.execute("SELECT snapshot_id FROM snapshot_seen") as cur:
        orphans = [r[0] async for r in cur if r[0] not in snapshots]
    assert orphans == []
    await store.close()


@pytest.mark.asyncio
async def test_two_same_number_first_scrapes_do_not_take_each_others_rows(stores) -> None:
    """Q545: 同号两部片并发首刮看到同一份内容: 先写下的任务认领, 后来的任务不抢."""
    store, _ = stores
    one: list[int] = []
    two: list[int] = []
    await _record(store, [_obs(title="甲")], unowned=one, siblings=False, task_id=1)
    await _record(store, [_obs(title="甲")], unowned=two, siblings=False, task_id=2)
    assert one and not two
    await store.claim_movie_snapshots(2, two)
    await store.claim_movie_snapshots(1, one)
    assert await _rows(store) == [(one[0], 1, None)]
    await store.close()


@pytest.mark.asyncio
async def test_second_first_scrape_with_changed_content_keeps_the_others_row_current(stores) -> None:
    """Q545: 后来的任务看到的内容变了时, 新写一行, 不取代交给先来任务、还没认领的那行."""
    store, _ = stores
    one: list[int] = []
    two: list[int] = []
    await _record(store, [_obs(title="甲")], unowned=one, siblings=False, task_id=1)
    await _record(store, [_obs(title="乙")], unowned=two, siblings=False, task_id=2)
    await store.claim_movie_snapshots(1, one)
    await store.claim_movie_snapshots(2, two)
    assert await _rows(store) == [(one[0], 1, None), (two[0], 2, None)]
    await store.close()


@pytest.mark.asyncio
async def test_a_reused_film_id_does_not_read_the_deleted_films_snapshots(stores) -> None:
    """(fork, Q544) 影片编号会复用: 按编号认归属时番号也要对得上."""
    store, _ = stores
    snapshot = _obs(key="javdb", actors=[{"name": "旧片演员", "gender": "female"}])
    await store.record_observations(subject_kind="movie", subject_key="OLD-001", metadata_id=7, observations=[snapshot])
    assert await store.current_movie_raw(7, "NEW-002") == {}
    assert await store.movie_actor_credits({7: "NEW-002"}) == {}
    assert await store.movie_snapshot_versions(7, "NEW-002") == []
    assert set(await store.current_movie_raw(7, "old-001", by_number=False)) == {"javdb"}
