"""详情页原文库: 去重、往返、表结构版本、各导出出口不带 raw-pages.db."""

import hashlib
import io
import sqlite3
import zipfile
from pathlib import Path

import pytest

from amane.db.sqlite_migrate import backup_sqlite_database
from amane.observability.export import build_record_zip
from amane.observability.recorder import task_dir_for
from amane.sources import RAW_PAGES_DB_NAME, RawPageStore, is_raw_pages_file


@pytest.mark.asyncio
async def test_put_get_roundtrip_and_dedup(tmp_path: Path) -> None:
    store = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    body = ("<html>" + "详情" * 1000 + "</html>").encode()
    sha = await store.put(body, "text/html")
    assert sha == hashlib.sha256(body).hexdigest()
    assert await store.put(body, "text/plain") == sha
    assert await store.get(sha) == body
    assert await store.get("0" * 64) is None
    await store.close()
    with sqlite3.connect(tmp_path / RAW_PAGES_DB_NAME) as conn:
        rows = conn.execute("SELECT sha256, size, content_type, length(body_zst) FROM pages").fetchall()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert len(rows) == 1
    assert rows[0][1] == len(body) and rows[0][2] == "text/html"
    assert rows[0][3] < len(body)  # 已压缩


@pytest.mark.asyncio
async def test_lazy_connect_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / RAW_PAGES_DB_NAME
    store = RawPageStore(path)
    assert not path.exists()
    sha = await store.put(b"abc")
    await store.close()
    again = RawPageStore(path)
    assert await again.get(sha) == b"abc"
    await again.close()


@pytest.mark.asyncio
async def test_newer_schema_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / RAW_PAGES_DB_NAME
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version = 99")
    store = RawPageStore(path)
    with pytest.raises(RuntimeError):
        await store.get("x")


def test_is_raw_pages_file() -> None:
    assert all(is_raw_pages_file(n) for n in ("raw-pages.db", "raw-pages.db-wal", "raw-pages.db-shm", "RAW-PAGES.DB"))
    assert not is_raw_pages_file("amane.db")
    assert not is_raw_pages_file("raw-pages.db.bak.txt")


def test_task_record_export_never_contains_raw_pages(tmp_path: Path) -> None:
    root = task_dir_for(tmp_path, 7)
    root.mkdir(parents=True)
    (root / "manifest.json").write_text("{}")
    (root / "events.jsonl").write_text("x")
    (root / RAW_PAGES_DB_NAME).write_bytes(b"secret page")
    (root / (RAW_PAGES_DB_NAME + "-wal")).write_bytes(b"secret page")
    data = build_record_zip(tmp_path, 7)
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert any(n.endswith("manifest.json") for n in names)
    assert not any(is_raw_pages_file(Path(n).name) for n in names)


@pytest.mark.asyncio
async def test_database_backup_is_a_single_file_without_raw_pages(tmp_path: Path) -> None:
    db = tmp_path / "amane.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t (a INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
    store = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    await store.put(b"secret page")
    await store.close()
    dest = tmp_path / "backups"
    backup = backup_sqlite_database(db, dest_dir=dest, label="t")
    assert backup is not None
    beside = {p.name for p in dest.iterdir() if p.name != backup.name}
    assert all(name.endswith((".json", ".jsonl", ".gz")) for name in beside)  # 旁边只有登记、条目清单与清理状态
    assert f"{backup.name}.json" in beside and not any(b"secret page" in p.read_bytes() for p in dest.iterdir())
    assert b"secret page" not in backup.read_bytes()
