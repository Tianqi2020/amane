"""(fork) 写整库备份前看剩余空间: 要留出备份大小加余量, 不够就不写; 每日备份进告警栏, 迁移停在备份之前."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from amane import failures
from amane.app import backup_janitor
from amane.app.alerts import AlertBoard
from amane.config import HotSettings
from amane.config.manager import ColdSettings, ConfigManager
from amane.db import backup_trash, sqlite_migrate
from amane.db.sqlite_migrate import BACKUP_FREE_MARGIN, BackupSpaceError, backup_sqlite_database

GIB = 1024**3


def _db(path: Path) -> Path:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("INSERT INTO t VALUES (zeroblob(100000))")
        conn.commit()
    return path


class _Idle:
    async def list_tasks(self, **_filters: object) -> list[object]:
        return []


def test_backup_needs_its_size_plus_margin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _db(tmp_path / "amane.db")
    monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: BACKUP_FREE_MARGIN + database.stat().st_size - 1)
    with pytest.raises(BackupSpaceError, match="还差"):
        backup_sqlite_database(database, dest_dir=tmp_path / "backups", label="daily")
    assert list((tmp_path / "backups").glob("*")) == []

    monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: BACKUP_FREE_MARGIN + database.stat().st_size)
    assert backup_sqlite_database(database, dest_dir=tmp_path / "backups", label="daily") is not None


def test_unknown_free_space_does_not_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: None)
    assert backup_sqlite_database(_db(tmp_path / "amane.db"), label="x") is not None


def test_migration_stops_before_touching_the_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    database = _db(tmp_path / "amane.db")
    before = database.read_bytes()
    monkeypatch.setattr(sqlite_migrate, "needs_upgrade", lambda *_a, **_k: True)
    monkeypatch.setattr(sqlite_migrate, "current_revision", lambda _p: "old")
    monkeypatch.setattr(sqlite_migrate.command, "upgrade", lambda *_a: pytest.fail("没有备份就迁移了"))
    monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: GIB)
    with pytest.raises(RuntimeError, match=r"升级没有开始.*还差"):
        sqlite_migrate.upgrade_sqlite_database(database)
    assert database.read_bytes() == before
    assert list(tmp_path.glob("*.bak*")) == []


@pytest.mark.asyncio
async def test_daily_backup_is_skipped_and_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _db(tmp_path / "amane.db")
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())
    board = AlertBoard()
    failures.bind(board)
    try:
        monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: GIB)
        for _ in range(2):
            await backup_janitor.run_daily_backup(config, _Idle(), board)  # pyright: ignore[reportArgumentType]
        assert list(tmp_path.glob("backups/*.bak*")) == []
        [alert] = [a for a in board.items() if a.code == "background_failure"]
        assert "还差" in alert.params["reason"]
        assert not [a for a in board.items() if a.code == "database_backup_cleanup"]

        monkeypatch.setattr(backup_trash, "free_bytes", lambda _folder: 100 * GIB)
        await backup_janitor.run_daily_backup(config, _Idle(), board)  # pyright: ignore[reportArgumentType]
        assert board.items() == []
        assert list(tmp_path.glob("backups/*.bak"))
    finally:
        failures.bind(None)
