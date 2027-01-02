"""(fork, Q623) 媒体库编号只增不复用, 迁移不改已有行."""

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

from amane.db.sqlite_migrate import migrations_dir

_BEFORE, _AFTER = "c556e1a4b8d2", "c623b4d8a1f7"


def _config(db_path: Path) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(migrations_dir()))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def _rows(db_path: Path, sql: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _run(db_path: Path, *statements: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        for statement in statements:
            conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def _add_library(db_path: Path, name: str) -> None:
    """按迁移后的表结构插一行, 非空无默认的列用第一行的值."""
    columns = [str(r[1]) for r in _rows(db_path, "PRAGMA table_info(libraries)") if r[1] not in ("id", "name", "path")]
    listed = ", ".join(columns)
    _run(
        db_path,
        f"INSERT INTO libraries (name, path, {listed}) SELECT '{name}', '/{name}', {listed} FROM libraries LIMIT 1",
    )


def test_ids_of_deleted_libraries_are_not_reused(tmp_path: Path) -> None:
    db_path = tmp_path / "amane.db"
    command.upgrade(_config(db_path), _BEFORE)
    info = _rows(db_path, "PRAGMA table_info(libraries)")
    required = [r for r in info if r[3] and r[4] is None and not r[5]]
    names = ", ".join(str(r[1]) for r in required)
    values = ", ".join("'2026-01-01 00:00:00'" if str(r[1]).endswith("_at") else "'x'" for r in required)
    _run(db_path, f"INSERT INTO libraries (id, {names}) VALUES (2, {values})")
    # 已经删掉的 7 号库留下的整理记录: 7 也不能再发出去
    _run(
        db_path,
        "INSERT INTO organize_history (media_file_id, source_library_id, source_path, dest_path, organized_at) "
        "VALUES (1, 7, '/a', '/b', '2026-01-01 00:00:00')",
        "UPDATE organize_history SET backfilled = 0",
    )
    before = _rows(db_path, "SELECT * FROM libraries")

    command.upgrade(_config(db_path), _AFTER)

    assert _rows(db_path, "SELECT * FROM libraries") == before
    assert _rows(db_path, "PRAGMA table_info(libraries)") == info
    assert _rows(db_path, "SELECT count(*) FROM organize_history") == [(1,)]
    _add_library(db_path, "n1")
    assert _rows(db_path, "SELECT max(id) FROM libraries") == [(8,)]
    _run(db_path, "DELETE FROM libraries WHERE id = 8")
    _add_library(db_path, "n2")
    assert _rows(db_path, "SELECT max(id) FROM libraries") == [(9,)]
