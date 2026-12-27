"""图片 / 预告的第一层记录 (``resource_fetches``): 每种下载结果与 HEAD 核对都留一行, 站键与对象取自调用方的上下文,
写失败不影响取图, ``derived:`` 不记, 同网址新观测取代旧行."""

import asyncio
import hashlib
import io
import json
import sqlite3
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
import pytest_asyncio
from PIL import Image
from sqlmodel import select

from amane.crawlers.http import capture_detail, collect_details
from amane.db.models import Resource
from amane.lineage import append_only as ao
from amane.media import ResourceStore
from amane.media import placeholders as ph
from amane.media.cover_ratio import SizeReader
from amane.media.placeholders import HostRule, SizePolicy
from amane.net.http import PeekResult, RemoteInfo
from amane.sources import SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from amane.sources.resource_context import (
    HEAD_CHANGED,
    HEAD_SOURCE_GONE,
    HEAD_UNCHANGED,
    HEAD_UNVERIFIABLE,
    ResourceSites,
    current_context,
    note_resource_fetch,
    resource_context,
)
from amane.sources.store import RESOURCE_FETCHES, SCHEMA_VERSION
from tests.media.test_resource_recheck import IMG, VID, _age_check, _Client, _png, _wc

if TYPE_CHECKING:
    from amane.net.http import WebClient

pytestmark = pytest.mark.placeholder_size


class _PeekOnce:
    def __init__(self, result: PeekResult) -> None:
        self._result = result

    async def peek_bytes(self, *_a: object, **_k: object) -> PeekResult:
        return self._result


def _jpeg_bytes(size: tuple[int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, "blue").save(buf, "JPEG")
    return buf.getvalue()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _img(size: int, color: str = "red") -> bytes:
    data = _png(color)
    return data + b"\0" * (size - len(data))


@pytest_asyncio.fixture
async def sources(tmp_path: Path) -> AsyncGenerator[SourcesStore]:
    pages = RawPageStore(tmp_path / "pages.db")
    store = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(store)
    yield store
    sources_runtime.set_store(None)
    await store.close()
    await pages.close()


async def rows(store: SourcesStore, url: str | None = None, *, method: str | None = None) -> list[dict[str, Any]]:
    conn = await store.connection()
    found = await ao.history_rows(conn, RESOURCE_FETCHES, {"url": url} if url else None)
    return [r for r in found if method is None or r["method"] == method]


@pytest.fixture
def fake_placeholder(monkeypatch: pytest.MonkeyPatch) -> bytes:
    content = _img(300, "green")
    rule = HostRule(hosts=("s",), source="test", sha256={_sha(content): len(content)})
    monkeypatch.setattr(ph, "HOST_RULES", (*ph.HOST_RULES, rule))
    return content


# ---------------------------------------------------------------- 表结构


@pytest.mark.asyncio
async def test_table_exists_with_spec_columns(sources: SourcesStore) -> None:
    await sources.connection()
    with sqlite3.connect(sources.path) as conn:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({RESOURCE_FETCHES})")}
    assert {
        "url",
        "site_key",
        "kind",
        "method",
        "subject_kind",
        "subject_key",
        "metadata_id",
        "fetched_at",
        "time_basis",
        "task_id",
        "http_status",
        "content_type",
        "size",
        "sha256",
        "outcome",
        "prior_sha256",
    } <= cols
    assert set(ao.COMMON_COLUMNS) <= cols


@pytest.mark.asyncio
async def test_v3_database_is_upgraded_in_place(tmp_path: Path) -> None:
    """v3 的库 (没有 resource_fetches) 打开后补上表、版本升到 4, 旧表里的行原样保留."""
    path = tmp_path / SOURCES_DB_NAME
    first = SourcesStore(path)
    await first.connection()
    await first.close()
    with sqlite3.connect(path) as conn:
        conn.execute(f"DROP TABLE {RESOURCE_FETCHES}")
        conn.execute("INSERT INTO purge_log (action, created_at, code_version, source) VALUES ('purge','t','t','x')")
        conn.execute("PRAGMA user_version = 3")
    store = SourcesStore(path)
    conn2 = await store.connection()
    async with conn2.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone() or (0,))[0] == SCHEMA_VERSION == 10
    assert await rows(store) == []
    assert await store.record_resource_fetch(url=IMG, outcome="ok") is not None
    async with conn2.execute("SELECT COUNT(*) FROM purge_log") as cur:
        assert (await cur.fetchone() or (0,))[0] == 1
    await store.close()


# ---------------------------------------------------------------- 下载结果


@pytest.mark.asyncio
async def test_first_download_is_ok_with_hash_size_and_status(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    content = _png()
    assert await resource_store.acquire(IMG, _wc(_Client(content)), kind="cover") is not None
    (row,) = await rows(sources, IMG)
    assert (row["outcome"], row["method"], row["kind"], row["sha256"], row["size"]) == (
        "ok",
        "GET",
        "cover",
        _sha(content),
        len(content),
    )
    assert row["time_basis"] == "observed" and row["superseded_by"] is None and row["prior_sha256"] is None
    assert row["content_type"] and row["site_key"] is None and row["subject_kind"] is None


@pytest.mark.asyncio
async def test_redownload_after_missing_file_is_redownloaded_or_content_unchanged(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    client = _Client(_png())
    path = await resource_store.acquire(IMG, _wc(client))
    assert path is not None
    path.unlink()
    assert await resource_store.acquire(IMG, _wc(client)) is not None  # 同内容: 文件丢了重下
    got = await rows(sources, IMG)
    assert [r["outcome"] for r in got] == ["ok", "content_unchanged"]
    assert got[1]["prior_sha256"] == _sha(_png()) == got[1]["sha256"]
    assert got[0]["superseded_by"] == got[1]["id"] and got[1]["superseded_by"] is None  # 同网址只有一条当前行

    # 内容真的变了: redownloaded, prior_sha256 是旧哈希
    client.content = _png("blue")
    path = resource_store.full_path(await _resource(resource_store, IMG))
    path.write_bytes(path.read_bytes()[:-3])
    assert await resource_store.acquire(IMG, _wc(client)) is not None
    last = (await rows(sources, IMG))[-1]
    assert (
        last["outcome"] == "redownloaded"
        and last["prior_sha256"] == _sha(_png())
        and last["sha256"] == _sha(_png("blue"))
    )
    assert '"reason"' in (last["detail"] or "")


async def _resource(store: ResourceStore, url: str) -> Resource:
    row = await store.get_by_url(url)
    assert row is not None
    return row


@pytest.mark.asyncio
async def test_known_placeholder_is_rejected_and_recorded(
    resource_store: ResourceStore, sources: SourcesStore, fake_placeholder: bytes
) -> None:
    assert await resource_store.acquire(IMG, _wc(_Client(fake_placeholder))) is None
    (row,) = await rows(sources, IMG)
    assert row["outcome"] == "placeholder_rejected" and row["sha256"] == _sha(fake_placeholder)
    assert await resource_store.get_by_url(IMG) is None  # 判定不变: 没有写资源记录


@pytest.mark.asyncio
async def test_placeholder_redirect_is_rejected_and_recorded(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    client = _Client(_png())
    client.redirect_to = "https://pics.dmm.com/mono/noimage/x.jpg"
    assert await resource_store.acquire("https://pics.dmm.co.jp/a.jpg", _wc(client)) is None
    (row,) = await rows(sources)
    assert row["outcome"] == "placeholder_rejected" and row["sha256"] is None and "noimage" in (row["detail"] or "")


@pytest.mark.asyncio
async def test_too_small_image_is_suspect_rejected(resource_store: ResourceStore, sources: SourcesStore) -> None:
    content = _img(900)
    assert await resource_store.acquire(IMG, _wc(_Client(content)), kind="cover", size_policy=SizePolicy()) is None
    (row,) = await rows(sources, IMG)
    assert (row["outcome"], row["size"], row["sha256"], row["kind"]) == (
        "suspect_rejected",
        900,
        _sha(content),
        "cover",
    )
    assert "min_bytes" in (row["detail"] or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("statuses", [[404], [503], []])
async def test_download_failure_is_http_error(
    resource_store: ResourceStore, sources: SourcesStore, statuses: list[int]
) -> None:
    client = _Client(_png())
    client.fail_status = statuses
    assert await resource_store.acquire("https://s/missing.jpg", _wc(client)) is None
    (row,) = await rows(sources)
    assert row["outcome"] == "http_error" and row["http_status"] == (statuses[-1] if statuses else None)


@pytest.mark.asyncio
async def test_not_an_image_is_recorded(resource_store: ResourceStore, sources: SourcesStore) -> None:
    assert await resource_store.acquire(IMG, _wc(_Client(b"<html>no</html>")), image_only=True) is None
    (row,) = await rows(sources, IMG)
    assert row["outcome"] == "not_image"


@pytest.mark.asyncio
async def test_trailer_records_address_size_type_and_hash_but_no_file(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    video = b"\x00\x00\x00\x18ftypmp42" + b"x" * 64
    assert await resource_store.acquire(VID, _wc(_Client(video)), kind="video") is not None
    (row,) = await rows(sources, VID)
    assert (row["kind"], row["size"], row["sha256"]) == ("video", len(video), _sha(video))
    assert set(row).isdisjoint({"body", "file", "payload"})  # 只记元信息, 不存文件


# ---------------------------------------------------------------- HEAD 核对


async def _stored(store: ResourceStore, url: str = IMG) -> tuple[_Client, Path]:
    client = _Client(_png())
    path = await store.acquire(url, _wc(client))
    assert path is not None
    await _age_check(store, url, 48)
    return client, path


@pytest.mark.asyncio
async def test_head_unchanged_is_recorded_as_head_method(resource_store: ResourceStore, sources: SourcesStore) -> None:
    client, _ = await _stored(resource_store)
    await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
    head = await rows(sources, IMG, method="HEAD")
    assert [r["outcome"] for r in head] == [HEAD_UNCHANGED]
    assert head[0]["size"] == len(_png()) and head[0]["sha256"] is None
    allrows = await rows(sources, IMG)
    get_rows = [r for r in allrows if r["method"] == "GET"]
    assert len(get_rows) == 1 and get_rows[0]["superseded_by"] is None  # HEAD 核对不顶替 GET 行: GET 仍是内容的当前记录
    assert head[0]["superseded_by"] is None  # HEAD 自己的最新一条也是当前行


@pytest.mark.asyncio
async def test_head_changed_then_redownload_is_recorded(resource_store: ResourceStore, sources: SourcesStore) -> None:
    client, _ = await _stored(resource_store)
    client.head = RemoteInfo(len(_png()) + 9, "e2", "lm1", None)
    client.content = _png("blue")
    await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
    assert [(r["method"], r["outcome"]) for r in await rows(sources, IMG)] == [
        ("GET", "ok"),
        ("HEAD", HEAD_CHANGED),
        ("GET", "redownloaded"),
    ]


@pytest.mark.asyncio
async def test_head_changed_but_same_content_is_content_unchanged(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    client, _ = await _stored(resource_store)
    client.head = RemoteInfo(len(_png()) + 9, "e2", "lm1", None)  # HEAD 说变了, 实际内容没变
    await resource_store.acquire(IMG, _wc(client), recheck_hours=24)
    assert (await rows(sources, IMG))[-1]["outcome"] == "content_unchanged"


@pytest.mark.asyncio
async def test_head_source_gone_and_unverifiable(resource_store: ResourceStore, sources: SourcesStore) -> None:
    gone_url = "https://awsimgsrc.dmm.co.jp/a.jpg"
    client, _ = await _stored(resource_store, gone_url)
    client.head = RemoteInfo(None, None, None, None, 404, "image/jpeg")
    await resource_store.acquire(gone_url, _wc(client), recheck_hours=24)
    assert [r["outcome"] for r in await rows(sources, gone_url, method="HEAD")] == [HEAD_SOURCE_GONE]

    client2, _ = await _stored(resource_store, "https://s/b.jpg")
    client2.head_error = True  # HEAD 抛错 -> 无法核对
    await resource_store.acquire("https://s/b.jpg", _wc(client2), recheck_hours=24)
    assert [r["outcome"] for r in await rows(sources, "https://s/b.jpg", method="HEAD")] == [HEAD_UNVERIFIABLE]

    client3, _ = await _stored(resource_store, "https://s/c.jpg")
    client3.head = RemoteInfo(None, None, None, None, 500)
    await resource_store.acquire("https://s/c.jpg", _wc(client3), recheck_hours=24)
    (row,) = await rows(sources, "https://s/c.jpg", method="HEAD")
    assert row["outcome"] == HEAD_UNVERIFIABLE and row["http_status"] == 500


# ---------------------------------------------------------------- 取回原图


async def _legacy_row(store: ResourceStore, url: str, content: bytes) -> Resource:
    """一行带旧就地超分标记 (有 sr 无 file) 的资源; 盘上是 ``content`` (8x8, 倍率 2 -> 原图应是 4x4 的同长宽比)."""
    assert await store.acquire(url, _wc(_Client(content))) is not None
    assert await store.patch_meta(url, set_={"sr": {"scale": 2}})
    return await _resource(store, url)


@pytest.mark.asyncio
async def test_restore_original_success_and_failures_are_recorded(
    resource_store: ResourceStore, sources: SourcesStore, fake_placeholder: bytes
) -> None:
    record = await _legacy_row(resource_store, IMG, _png())
    old_hash = record.content_hash
    ok = _Client(_png("blue"))
    assert await resource_store.restore_original(record, _wc(ok)) is None
    last = (await rows(sources, IMG))[-1]
    assert last["outcome"] == "restored" and last["prior_sha256"] == old_hash and last["sha256"] == _sha(_png("blue"))

    url = "https://s/legacy2.jpg"
    record = await _legacy_row(resource_store, url, _png())
    # 404
    gone = _Client(_png())
    gone.fail_status = [404]
    assert (await resource_store.restore_original(record, _wc(gone))) is not None
    assert (await rows(sources, url))[-1]["outcome"] == "http_error"
    # 占位图
    assert (await resource_store.restore_original(record, _wc(_Client(fake_placeholder)))) is not None
    assert (await rows(sources, url))[-1]["outcome"] == "placeholder_rejected"
    # 不是图片
    assert (await resource_store.restore_original(record, _wc(_Client(b"<html>x</html>")))) is not None
    assert (await rows(sources, url))[-1]["outcome"] == "not_image"
    # 尺寸与原图对不上 (长宽比不同)
    buf = io.BytesIO()
    Image.new("RGB", (40, 2), "red").save(buf, format="PNG")
    assert (await resource_store.restore_original(record, _wc(_Client(buf.getvalue())))) is not None
    last = (await rows(sources, url))[-1]
    assert last["outcome"] == "size_mismatch" and last["prior_sha256"] == record.content_hash


@pytest.mark.asyncio
async def test_restore_failure_rows_carry_the_kind_of_the_resource(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    """小问题: 取回原图失败 / 成功的记录也带 ``kind`` (视频记 video), 与别处的下载记录同一口径."""
    url = "https://s/legacy-video.jpg"
    record = await _legacy_row(resource_store, url, _png())
    async with resource_store._session() as session:
        row = (await session.exec(select(Resource).where(Resource.url == url))).one()
        row.mime_type = "video/mp4"
        session.add(row)
        await session.commit()
    gone = _Client(_png())
    gone.fail_status = [404]
    assert (await resource_store.restore_original(record, _wc(gone))) is not None
    assert (await rows(sources, url))[-1]["kind"] == "video"


@pytest.mark.asyncio
async def test_restore_original_rows_inherit_the_kind_of_the_latest_get_row(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    """第 2 轮建议 5: 取回原图的记录沿用这个网址最近一条 GET 行的 kind (当初下载时记的是 poster), 失败与成功都一样."""
    url = "https://s/legacy-poster.jpg"
    assert await resource_store.acquire(url, _wc(_Client(_png())), kind="poster") is not None
    assert (await rows(sources, url))[-1]["kind"] == "poster"
    assert await resource_store.patch_meta(url, set_={"sr": {"scale": 2}})
    record = await _resource(resource_store, url)
    gone = _Client(_png())
    gone.fail_status = [404]
    assert (await resource_store.restore_original(record, _wc(gone))) is not None
    assert (await rows(sources, url))[-1]["outcome"] == "http_error" and (await rows(sources, url))[-1][
        "kind"
    ] == "poster"
    assert await resource_store.restore_original(record, _wc(_Client(_png("blue")))) is None
    last = (await rows(sources, url))[-1]
    assert last["outcome"] == "restored" and last["kind"] == "poster"


# ---------------------------------------------------------------- 站键与对象 / 旁路 / derived


@pytest.mark.asyncio
async def test_site_key_comes_from_item_sources_via_item_origins(
    resource_store: ResourceStore, sources: SourcesStore
) -> None:
    sites = ResourceSites.build(
        item_sources={"thumb_urls": {IMG: "dmm"}, "poster_urls": {"local:/p": "javbus"}},
        item_origins={"local:/p": "https://s/p.jpg"},
        extrafanart_urls={"javdb": ["https://s/e1.jpg"]},
        extra={"https://s/fb.jpg": "mgstage"},
    )
    assert sites.site_of(IMG) == "dmm"
    assert sites.site_of("local:/p") == "javbus"  # 本地地址本身在 item_sources 里 (物化时补记的) 也认
    assert sites.site_of("https://s/e1.jpg") == "javdb" and sites.site_of("https://s/fb.jpg") == "mgstage"
    sites2 = ResourceSites.build(
        item_sources={"poster_urls": {"https://s/p.jpg": "javbus"}}, item_origins={"local:/p": "https://s/p.jpg"}
    )
    assert sites2.site_of("local:/p") == "javbus"
    with resource_context(subject_kind="movie", subject_key="AAA-001", metadata_id=7, task_id=3, sites=sites):
        await resource_store.acquire(IMG, _wc(_Client(_png())), kind="cover")
        await resource_store.acquire("https://s/e1.jpg", _wc(_Client(_png("blue"))), kind="fanart")
        await resource_store.acquire("https://s/unknown.jpg", _wc(_Client(_png("green"))))
    got = {r["url"]: r for r in await rows(sources)}
    assert (got[IMG]["site_key"], got[IMG]["subject_kind"], got[IMG]["subject_key"], got[IMG]["metadata_id"]) == (
        "dmm",
        "movie",
        "AAA-001",
        7,
    )
    assert got[IMG]["task_id"] == 3 and got["https://s/e1.jpg"]["site_key"] == "javdb"
    assert got["https://s/unknown.jpg"]["site_key"] is None and got["https://s/unknown.jpg"]["subject_key"] == "AAA-001"


@pytest.mark.asyncio
async def test_without_store_nothing_is_written_and_fetch_works(resource_store: ResourceStore) -> None:
    sources_runtime.set_store(None)
    assert await resource_store.acquire(IMG, _wc(_Client(_png()))) is not None


@pytest.mark.asyncio
async def test_record_failure_never_affects_the_result(
    resource_store: ResourceStore, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    broken = SourcesStore(tmp_path / "no-such-dir" / "deeper" / SOURCES_DB_NAME)  # 打不开
    sources_runtime.set_store(broken)
    try:
        assert await resource_store.acquire(IMG, _wc(_Client(_png()))) is not None
        row = await resource_store.get_by_url(IMG)
        assert row is not None and row.content_hash == _sha(_png())
    finally:
        sources_runtime.set_store(None)


@pytest.mark.asyncio
async def test_derived_locators_are_not_recorded(sources: SourcesStore) -> None:
    await note_resource_fetch("derived:abc:crop:0.7", "ok")
    assert await sources.record_resource_fetch(url="derived:abc:crop:0.7", outcome="ok") is None
    assert await rows(sources) == []


@pytest.mark.asyncio
async def test_acquire_derived_does_not_write_a_row(resource_store: ResourceStore, sources: SourcesStore) -> None:
    async def producer(dest: Path) -> bool:
        dest.write_bytes(b"cropped")
        return True

    assert await resource_store.acquire_derived("https://s/t.jpg", "crop", "0.7", producer) is not None
    assert await rows(sources) == []


@pytest.mark.asyncio
async def test_current_rows_are_per_url_and_method(sources: SourcesStore) -> None:
    for outcome, method in (("ok", "GET"), ("unchanged", "HEAD"), ("redownloaded", "GET"), ("changed", "HEAD")):
        await sources.record_resource_fetch(
            url=IMG, outcome=outcome, method=method, sha256=None if method == "HEAD" else "h"
        )
    found = await rows(sources, IMG)
    current = {(r["method"], r["outcome"]) for r in found if r["superseded_by"] is None}
    assert current == {("GET", "redownloaded"), ("HEAD", "changed")}
    by_outcome = {r["outcome"]: r for r in found}
    assert by_outcome["ok"]["superseded_by"] == by_outcome["redownloaded"]["id"]
    assert by_outcome["unchanged"]["superseded_by"] == by_outcome["changed"]["id"]


@pytest.mark.asyncio
async def test_migration_4_to_5_rebuilds_chains_per_method(tmp_path: Path) -> None:
    path = tmp_path / SOURCES_DB_NAME
    store = SourcesStore(path)
    await store.connection()
    await store.close()
    cols = (
        "(url, method, outcome, fetched_at, superseded_at, superseded_by, time_basis, created_at, code_version, source)"
    )

    def ins(
        conn: sqlite3.Connection, url: str, method: str, outcome: str, at: str, sup: tuple[str, int] | None
    ) -> None:
        conn.execute(
            f"INSERT INTO resource_fetches {cols} VALUES (?,?,?,?,?,?,'observed','2026-12-01T00:00:00+00:00','t','resource')",
            (url, method, outcome, at, sup[0] if sup else None, sup[1] if sup else None),
        )

    with sqlite3.connect(path) as conn:  # v4 的样子: 每个网址一条链, HEAD 顶掉了 GET
        ins(conn, "https://s/a.jpg", "GET", "ok", "2026-12-01T00:00:00+00:00", ("2026-12-02T00:00:00+00:00", 2))
        ins(conn, "https://s/a.jpg", "HEAD", "unchanged", "2026-12-02T00:00:00+00:00", ("2026-12-03T00:00:00+00:00", 3))
        ins(conn, "https://s/a.jpg", "GET", "redownloaded", "2026-12-03T00:00:00+00:00", None)
        ins(conn, "https://s/b.jpg", "GET", "ok", "2026-12-01T00:00:00+00:00", ("2026-12-05T00:00:00+00:00", 5))
        ins(conn, "https://s/b.jpg", "HEAD", "unchanged", "2026-12-05T00:00:00+00:00", None)
        conn.execute("PRAGMA user_version = 4")
    store = SourcesStore(path)
    conn2 = await store.connection()
    async with conn2.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone() or (0,))[0] == SCHEMA_VERSION == 10
    got = {r["id"]: r for r in await ao.history_rows(conn2, RESOURCE_FETCHES)}
    assert (
        got[1]["superseded_by"] == 3 and got[1]["superseded_at"] == "2026-12-03T00:00:00+00:00"
    )  # GET 被下一条 GET 取代
    assert got[3]["superseded_by"] is None and got[3]["superseded_at"] is None
    assert got[2]["superseded_by"] is None  # HEAD 单独成链, 是当前行
    assert got[4]["superseded_by"] is None and got[5]["superseded_by"] is None  # b.jpg: 两条都是当前行
    await store.close()
    again = SourcesStore(path)  # 重复执行不再改动
    before = [tuple(r.items()) for r in await ao.history_rows(await again.connection(), RESOURCE_FETCHES)]
    await again._migrate_4_to_5(await again.connection())
    assert before == [tuple(r.items()) for r in await ao.history_rows(await again.connection(), RESOURCE_FETCHES)]
    await again.close()


@pytest.mark.asyncio
async def test_concurrent_scrapes_do_not_mix_resource_context_or_captured_pages() -> None:
    """小问题: 两个刮削任务并发时, 各自的 resource_context 与详情页截取互不串 (ContextVar 按任务隔离)."""

    gate = asyncio.Event()

    async def task(name: str) -> tuple[str | None, list[str]]:
        with resource_context(subject_kind="movie", subject_key=name), collect_details() as collector:
            with capture_detail() as capture:
                capture(
                    method="GET",
                    url=f"https://{name}.test/d",
                    final_url=None,
                    http_status=200,
                    content_type="text/html",
                    body=b"<html></html>",
                    rendered=False,
                )
            await gate.wait()  # 两个任务都停在这里, 交错后才继续
            ctx = current_context()
            return (ctx.subject_key if ctx else None), [page.url for page in collector.pages]

    first, second = asyncio.create_task(task("AAA-001")), asyncio.create_task(task("BBB-002"))
    await asyncio.sleep(0.05)
    gate.set()
    assert await first == ("AAA-001", ["https://AAA-001.test/d"])
    assert await second == ("BBB-002", ["https://BBB-002.test/d"])


@pytest.mark.asyncio
async def test_size_probe_row_does_not_supersede_the_download_row(
    sources: SourcesStore, resource_store: ResourceStore
) -> None:
    """读尺寸 (只读文件头) 记成 ``method = PEEK`` / ``kind = size_probe``: 同网址的 GET 下载行与 HEAD 核对行仍是当前行, 站键取自上下文."""
    await sources.record_resource_fetch(url=IMG, outcome="ok", sha256="h")
    await sources.record_resource_fetch(url=IMG, outcome="unchanged", method="HEAD")
    client = _PeekOnce(PeekResult(_jpeg_bytes((640, 480)), 206, IMG))
    with resource_context(subject_kind="movie", subject_key="ABC-001", sites=ResourceSites({IMG: "mgs"})):
        result = await SizeReader(resource_store, cast("WebClient", client)).read(IMG)
    assert result.size == (640, 480)
    found = await rows(sources, IMG)
    current = {(r["method"], r["outcome"]) for r in found if r["superseded_by"] is None}
    assert current == {("GET", "ok"), ("HEAD", "unchanged"), ("PEEK", "size_read")}
    peek = next(r for r in found if r["method"] == "PEEK")
    assert (peek["kind"], peek["site_key"], peek["subject_key"], peek["http_status"]) == (
        "size_probe",
        "mgs",
        "ABC-001",
        206,
    )
    assert json.loads(peek["detail"]) == {"width": 640, "height": 480, "status": "ok", "final_url": IMG}
