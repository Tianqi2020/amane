"""amane.db.script_writes: 脚本直接写库前要有操作者与原话、库没人开着、已备份; 写完记一行修改记录."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from amane.db import script_writes

from ..schema_template import copy_schema


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "amane.db"
    copy_schema(db)
    with closing(sqlite3.connect(db)) as con:
        con.execute("PRAGMA journal_mode=WAL")  # 应用建库后就是 WAL
    return db


def _log(db: Path) -> list[tuple[str, str, str, int, str]]:
    with closing(sqlite3.connect(db)) as con:
        return con.execute("SELECT operator, method, path, status, approval FROM operation_log").fetchall()


def _open(db: Path, operator: str | None = "甲 50%", approval: str | None = "同意改这一次") -> script_writes.Gate:
    return script_writes.open_gate(db, script="demo", operator=operator, approval=approval)


@pytest.mark.parametrize(
    ("operator", "approval", "message"),
    [
        (None, "同意改这一次", "--operator"),
        ("  ", "同意改这一次", "--operator"),
        ("甲", None, "--approval"),
        ("甲", "好的", "--approval"),
        ("甲", "长" * 501, "--approval"),
    ],
)
def test_refuses_without_operator_or_approval(
    tmp_path: Path, operator: str | None, approval: str | None, message: str
) -> None:
    with pytest.raises(SystemExit, match=message):
        _open(_db(tmp_path), operator, approval)


def test_refuses_while_another_connection_holds_the_database(tmp_path: Path) -> None:
    """应用的连接池里空闲的连接也算开着."""
    db = _db(tmp_path)
    with closing(sqlite3.connect(db)) as holder:
        holder.execute("SELECT count(*) FROM actors").fetchone()
        assert script_writes.database_busy(db) is not None
        with pytest.raises(SystemExit, match="独占锁"):
            _open(db)
    assert script_writes.database_busy(db) is None


def test_refuses_when_the_application_opens_it_after_the_first_check(tmp_path: Path) -> None:
    db = _db(tmp_path)
    gate = _open(db)
    with closing(sqlite3.connect(db)) as holder:
        holder.execute("SELECT count(*) FROM actors").fetchone()
        with pytest.raises(SystemExit, match="独占锁"), script_writes.gated_write(gate):
            pytest.fail("不该放行")
    assert not (tmp_path / "backups").exists()


def test_missing_database_is_not_created(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="找不到数据库"):
        _open(tmp_path / "none.db")
    assert not (tmp_path / "none.db").exists()


def test_backs_up_first_and_records_who_and_why(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with script_writes.gated_write(_open(db)) as backup, closing(sqlite3.connect(db)) as con, con:
        con.execute("CREATE TABLE touched (x)")
    assert backup.parent == tmp_path / "backups"
    assert backup.name.startswith("amane.db.pre-migrate-script-demo-")
    with closing(sqlite3.connect(backup)) as con:  # 备份是改之前的库
        assert con.execute("SELECT count(*) FROM sqlite_master WHERE name = 'touched'").fetchone() == (0,)
    assert _log(db) == [("api:甲 50%", "SCRIPT", "scripts/demo.py", 200, "同意改这一次")]


def test_failed_write_is_recorded_as_failed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="boom"), script_writes.gated_write(_open(db)):
        raise ValueError("boom")
    assert [row[3] for row in _log(db)] == [500]
