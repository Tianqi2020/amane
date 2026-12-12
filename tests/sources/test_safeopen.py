"""N3: 坏库保护. sources.db / raw-pages.db 打开前预检, 坏库不被旁路写入越写越坏."""

import sqlite3
from pathlib import Path

import aiosqlite
import pytest
import structlog

from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import safeopen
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
@pytest.mark.asyncio
async def test_c_missing_main_with_nonempty_journal_is_refused(kind: str, tmp_path: Path) -> None:
    store, path = _make(kind, tmp_path)
    journal = path.with_name(path.name + "-journal")
    journal.write_bytes(b"j" * 64)
    with pytest.raises(DatabaseUnavailable, match="-journal"):
        await _touch(kind, store)
    assert not path.exists()  # 没有悄悄新建


@KINDS
@pytest.mark.asyncio
async def test_d_existing_file_opens_rw_and_new_file_opens_rwc(kind: str, tmp_path: Path, monkeypatch) -> None:
    store, path = _make(kind, tmp_path)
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
async def test_e_open_failure_logged_once_then_cooldown(kind: str, tmp_path: Path, monkeypatch) -> None:
    store, path = _make(kind, tmp_path)
    path.write_bytes(b"garbage" * 20)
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
    before = path.read_bytes()
    with pytest.raises(DatabaseUnavailable, match="不认识的表"):
        await _touch(kind, store)
    assert path.read_bytes() == before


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
    await store.close()


@pytest.mark.asyncio
async def test_side_channel_record_on_bad_db_is_silent_noop(tmp_path: Path) -> None:
    store, path = _make("sources", tmp_path)
    path.write_bytes(b"junk" * 30)
    before = _snapshot(tmp_path)
    with structlog.testing.capture_logs() as logs:
        assert await _record(store, [_obs()]) == {}
        assert await _record(store, [_obs()]) == {}
        assert await store.record_resource_fetch(url="https://x.test/a.jpg", outcome="ok") is None
    assert [e["log_level"] for e in logs].count("error") == 1  # 只记一次
    assert _snapshot(tmp_path) == before
