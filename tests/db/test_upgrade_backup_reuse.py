"""(fork, Q615) 迁移失败后重启复用备份, 不一次写一份."""

import sqlite3
from pathlib import Path

import pytest

from amane import store_backup
from amane.db import sqlite_migrate


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()


def _backups(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in tmp_path.glob("amane.db.pre-migrate-*.bak"))


def _fail(*_args: object, **_kwargs: object) -> None:
    raise RuntimeError("boom in migration")


def test_failed_upgrade_reuses_the_backup_until_the_database_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = tmp_path / "amane.db"
    _make_db(db)
    monkeypatch.setattr(sqlite_migrate, "needs_upgrade", lambda *_a, **_k: True)
    monkeypatch.setattr(sqlite_migrate.command, "upgrade", _fail)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="boom"):
            sqlite_migrate.upgrade_sqlite_database(db)
    first = _backups(tmp_path)
    assert len(first) == 1

    def full(*_a: object, **_k: object) -> None:
        raise sqlite_migrate.BackupSpaceError("放不下")

    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()
    with monkeypatch.context() as patch:  # 库变了要重新备份; 放不下时带上上次迁移的错误
        patch.setattr(sqlite_migrate, "backup_sqlite_database", full)
        with pytest.raises(sqlite_migrate.BackupSpaceError, match="boom in migration"):
            sqlite_migrate.upgrade_sqlite_database(db)
    with pytest.raises(RuntimeError, match="boom"):
        sqlite_migrate.upgrade_sqlite_database(db)
    assert len(_backups(tmp_path)) == 2

    monkeypatch.setattr(sqlite_migrate.command, "upgrade", lambda *_a, **_k: None)
    assert sqlite_migrate.upgrade_sqlite_database(db) is not None
    assert len(_backups(tmp_path)) == 2
    assert not (tmp_path / "amane.db.upgrade-pending.json").exists()


def test_independent_store_reuses_the_backup_too(tmp_path: Path) -> None:
    """主库以外的库升级没做成时, 下次打开不再抄一份; 库变了才重抄."""
    db = tmp_path / "sources.db"
    _make_db(db)
    first = store_backup.backup_if_columns_missing(db, {"t": ("x", "y")})
    assert first is not None
    assert store_backup.backup_if_columns_missing(db, {"t": ("x", "y")}) == first
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()
    assert store_backup.backup_if_columns_missing(db, {"t": ("x", "y")}) != first
    assert len(list((tmp_path / "backups").glob("sources.db.pre-migrate-*.bak"))) == 2
