"""N3: 坏库保护. sources.db / raw-pages.db 打开前预检, 坏库不被旁路写入越写越坏."""

import os
import sqlite3
import sys
from pathlib import Path, PureWindowsPath

import aiosqlite
import pytest
import structlog

from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore, safeopen
from amane.sources.safeopen import DatabaseUnavailable

from .test_store import _obs, _record


def _make(kind: str, tmp_path: Path):
    if kind == "sources":
        return SourcesStore(tmp_path / SOURCES_DB_NAME), tmp_path / SOURCES_DB_NAME
    return RawPageStore(tmp_path / RAW_PAGES_DB_NAME), tmp_path / RAW_PAGES_DB_NAME


async def _touch(kind: str, store) -> None:
    if kind == "sources":
        await store.connection()
    else:
        await store.put(b"x")


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir())}


KINDS = pytest.mark.parametrize("kind", ["sources", "pages"])


def _real_wal(directory: Path) -> bytes:
    """造一份真的、非空的 -wal (关闭自动检查点, 连接不关就留在盘上), 返回它的字节; 主文件随后由调用方决定删不删."""
    source = directory / "origin.db"
    conn = sqlite3.connect(source)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("CREATE TABLE t (a INTEGER)")
        conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
        conn.commit()
        wal = (directory / "origin.db-wal").read_bytes()
    finally:
        conn.close()
    assert wal
    return wal


@KINDS
@pytest.mark.asyncio
async def test_a_garbage_main_file_is_refused_and_untouched(kind: str, tmp_path: Path) -> None:
    store, path = _make(kind, tmp_path)
    path.write_bytes(b"this is not sqlite at all" * 10)
    before = _snapshot(tmp_path)
    with pytest.raises(DatabaseUnavailable, match="不是 SQLite"):
        await _touch(kind, store)
    assert _snapshot(tmp_path) == before


@KINDS
@pytest.mark.asyncio
async def test_b_empty_main_with_nonempty_wal_is_refused(kind: str, tmp_path: Path) -> None:
    store, path = _make(kind, tmp_path)
    path.write_bytes(b"")
    wal = path.with_name(path.name + "-wal")
    wal.write_bytes(b"w" * 64)
    before = _snapshot(tmp_path)
    with pytest.raises(DatabaseUnavailable, match="-wal"):
        await _touch(kind, store)
    assert _snapshot(tmp_path) == before


@KINDS
@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
@pytest.mark.asyncio
async def test_b_zero_byte_main_with_nonempty_sidecar_is_refused_and_untouched(
    kind: str, suffix: str, tmp_path: Path
) -> None:
    store, path = _make(kind, tmp_path)
    path.write_bytes(b"")
    side = path.with_name(path.name + suffix)
    side.write_bytes(b"s" * 64)
    before = _snapshot(tmp_path)
    with pytest.raises(DatabaseUnavailable, match=suffix):
        await _touch(kind, store)
    assert _snapshot(tmp_path) == before and path.stat().st_size == 0


@KINDS
@pytest.mark.asyncio
async def test_c_missing_main_with_a_real_wal_is_refused_and_not_created(kind: str, tmp_path: Path) -> None:
    """主文件丢了、只剩真的 -wal (不是随手写的几个字节): 拒绝, 不新建, 不动 -wal."""
    store, path = _make(kind, tmp_path)
    wal = _real_wal(tmp_path)
    side = path.with_name(path.name + "-wal")
    side.write_bytes(wal)
    for leftover in ("origin.db", "origin.db-wal", "origin.db-shm"):
        (tmp_path / leftover).unlink(missing_ok=True)
    with pytest.raises(DatabaseUnavailable, match="-wal"):
        await _touch(kind, store)
    assert not path.exists() and side.read_bytes() == wal


@KINDS
@pytest.mark.asyncio
async def test_d_existing_file_opens_rw_and_new_file_opens_rwc(kind: str, tmp_path: Path, monkeypatch) -> None:
    store, _path = _make(kind, tmp_path)
    seen: list[str] = []
    real = aiosqlite.connect

    def spy(database, *args, **kw):
        seen.append(str(database))
        return real(database, *args, **kw)

    monkeypatch.setattr(safeopen.aiosqlite, "connect", spy)
    await _touch(kind, store)  # 新建
    await store.close()
    again, _ = _make(kind, tmp_path)
    await _touch(kind, again)  # 已存在
    await again.close()
    assert seen[0].endswith("mode=rwc")
    assert seen[1].endswith("mode=rw")


@KINDS
@pytest.mark.asyncio
async def test_d_existing_file_that_vanishes_after_precheck_is_not_recreated(
    kind: str, tmp_path: Path, monkeypatch
) -> None:
    """已存在的文件走 mode=rw: 预检之后、连接之前被删掉, 打开失败而不是悄悄建个空库."""
    first, path = _make(kind, tmp_path)
    await _touch(kind, first)
    await first.close()
    store, _ = _make(kind, tmp_path)
    real = safeopen.precheck

    def precheck_then_delete(*a, **kw):
        result = real(*a, **kw)
        for leftover in tmp_path.iterdir():
            leftover.unlink()
        return result

    monkeypatch.setattr(safeopen, "precheck", precheck_then_delete)
    with pytest.raises(DatabaseUnavailable):
        await _touch(kind, store)
    assert not path.exists()


@KINDS
@pytest.mark.asyncio
async def test_e_open_failure_logged_once_then_cooldown(kind: str, tmp_path: Path, monkeypatch) -> None:
    store, path = _make(kind, tmp_path)
    path.with_name(path.name + "-wal").write_bytes(_real_wal(tmp_path))  # 真的 -wal、没有主文件: 打开被拒
    for leftover in ("origin.db", "origin.db-wal", "origin.db-shm"):
        (tmp_path / leftover).unlink(missing_ok=True)
    calls = 0
    real = safeopen.precheck

    def counting(*a, **kw):
        nonlocal calls
        calls += 1
        return real(*a, **kw)

    monkeypatch.setattr(safeopen, "precheck", counting)
    with structlog.testing.capture_logs() as logs:
        for _ in range(5):
            with pytest.raises(DatabaseUnavailable):
                await _touch(kind, store)
    assert calls == 1
    assert [e["log_level"] for e in logs].count("error") == 1
    # 冷却过后才重试
    now = safeopen.time.monotonic()
    monkeypatch.setattr(safeopen.time, "monotonic", lambda: now + safeopen.COOLDOWN_SECONDS + 1)
    with pytest.raises(DatabaseUnavailable):
        await _touch(kind, store)
    assert calls == 2


@KINDS
@pytest.mark.asyncio
async def test_f_version_zero_with_unknown_tables_is_refused(kind: str, tmp_path: Path) -> None:
    store, path = _make(kind, tmp_path)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE someone_elses (a INTEGER)")
    before = _snapshot(tmp_path)
    with pytest.raises(DatabaseUnavailable, match="不认识的表"):
        await _touch(kind, store)
    assert _snapshot(tmp_path) == before  # 主文件和旁路文件都没变, 也没多出 -wal / -shm
    with sqlite3.connect(path) as conn:  # 别人的表原样还在, 版本号还是 0
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("someone_elses",)]


@KINDS
@pytest.mark.asyncio
async def test_g_version_zero_with_only_known_tables_still_opens(kind: str, tmp_path: Path) -> None:
    first, path = _make(kind, tmp_path)
    await _touch(kind, first)
    await first.close()
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version = 0")
    store, _ = _make(kind, tmp_path)
    await _touch(kind, store)  # 建表中断后的库: 认识, 可继续
    if isinstance(store, SourcesStore):
        assert await _record(store, [_obs()])  # 能写
    else:
        assert await store.get(await store.put(b"body")) == b"body"
    await store.close()
    with sqlite3.connect(path) as conn:  # 版本号补回来了
        assert conn.execute("PRAGMA user_version").fetchone()[0] > 0


@pytest.mark.asyncio
async def test_side_channel_record_on_bad_db_is_silent_noop(tmp_path: Path) -> None:
    path = tmp_path / SOURCES_DB_NAME
    store = SourcesStore(path)
    path.write_bytes(b"junk" * 30)
    before = _snapshot(tmp_path)
    with structlog.testing.capture_logs() as logs:
        assert await _record(store, [_obs()]) == {}
        assert await _record(store, [_obs()]) == {}
        assert await store.record_resource_fetch(url="https://x.test/a.jpg", outcome="ok") is None
    assert [e["log_level"] for e in logs].count("error") == 1  # 只记一次
    assert _snapshot(tmp_path) == before


def test_unc_paths_become_sqlite_uris_with_an_empty_authority() -> None:
    """清理审核第 3 轮建议 5: ``as_uri()`` 给 UNC 的 ``file://server/share`` SQLite 不认; 要 ``file:////server/share/...``."""
    assert safeopen._uri_of(PureWindowsPath(r"\\srv\sh re\a b.db"), "rw") == "file:////srv/sh%20re/a%20b.db?mode=rw"
    assert safeopen._uri_of(PureWindowsPath(r"\\?\UNC\srv\sh\a.db"), "rwc") == "file:////srv/sh/a.db?mode=rwc"
    assert safeopen._uri_of(PureWindowsPath(r"C:\x y\a.db"), "rw") == "file:///C:/x%20y/a.db?mode=rw"


@pytest.mark.skipif(sys.platform != "win32", reason="UNC 管理共享只有 Windows 有")
@KINDS
@pytest.mark.asyncio
async def test_a_database_on_a_unc_path_really_opens(kind: str, tmp_path: Path) -> None:
    drive, rest = os.path.splitdrive(str(tmp_path.resolve()))
    unc = Path(rf"\\localhost\{drive[0]}$" + rest)
    if not unc.exists():
        pytest.skip("本机没开管理共享")
    store = SourcesStore(unc / SOURCES_DB_NAME) if kind == "sources" else RawPageStore(unc / RAW_PAGES_DB_NAME)
    await _touch(kind, store)
    await store.close()
    assert (tmp_path / (SOURCES_DB_NAME if kind == "sources" else RAW_PAGES_DB_NAME)).exists()
