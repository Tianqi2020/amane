"""amane.db.script_writes: 脚本直接写库前要有操作者与原话、拿得到并一直持有独占锁、已备份; 开写前与写完后记修改记录."""

import os
import sqlite3
import subprocess
import sys
from contextlib import AbstractContextManager, closing
from pathlib import Path, PureWindowsPath

import pytest

from amane.db import script_writes
from amane.sources.safeopen import _uri_of

from ..schema_template import copy_schema

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _db(tmp_path: Path) -> Path:
    db = tmp_path / "amane.db"
    copy_schema(db)
    with closing(sqlite3.connect(db)) as con:
        con.execute("PRAGMA journal_mode=WAL")  # 应用建库后就是 WAL
    return db


def _log(db: Path) -> list[tuple[str, str, str, int, str]]:
    with closing(sqlite3.connect(db)) as con:
        return con.execute("SELECT operator, method, path, status, approval FROM operation_log").fetchall()


def _open(
    db: Path, operator: str | None = "甲 50%", approval: str | None = "同意改这一次"
) -> AbstractContextManager[script_writes.Gate]:
    return script_writes.open_gate(db, script="demo", params="--apply", operator=operator, approval=approval)


def _touch(gate: script_writes.Gate) -> None:
    gate.connection.execute("CREATE TABLE touched (x)")
    gate.connection.commit()


def _touched(db: Path) -> bool:
    with closing(sqlite3.connect(db)) as con:
        return con.execute("SELECT count(*) FROM sqlite_master WHERE name = 'touched'").fetchone() != (0,)


def _other_can_read(db: Path) -> bool:
    try:
        with closing(sqlite3.connect(db, timeout=0.1)) as con:
            con.execute("SELECT count(*) FROM actors").fetchone()
    except sqlite3.OperationalError:
        return False
    return True


@pytest.mark.parametrize(
    ("operator", "approval", "message"),
    [
        (None, "同意改这一次", "--operator"),
        ("  ", "同意改这一次", "--operator"),
        ("长" * 61, "同意改这一次", "--operator"),
        ("甲", None, "--approval"),
        ("甲", "好的", "--approval"),
        ("甲", "长" * 501, "--approval"),
    ],
)
def test_refuses_without_operator_or_approval(
    tmp_path: Path, operator: str | None, approval: str | None, message: str
) -> None:
    with pytest.raises(SystemExit, match=message), _open(_db(tmp_path), operator, approval):
        pytest.fail("不该放行")


def test_refuses_while_another_process_holds_the_database(tmp_path: Path) -> None:
    """应用连接池里空闲的连接也算开着."""
    db = _db(tmp_path)
    code = (
        "import sqlite3, sys\n"
        "con = sqlite3.connect(sys.argv[1])\n"
        "con.execute('SELECT count(*) FROM actors').fetchone()\n"
        "print('ready', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code, str(db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        creationflags=_NO_WINDOW,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == b"ready"
        with pytest.raises(SystemExit, match="独占锁"), _open(db):
            pytest.fail("不该放行")
    finally:
        holder.communicate(b"\n", timeout=30)
    with _open(db):
        pass
    assert _log(db) == []


def test_lock_is_held_from_the_check_until_the_record_is_written(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with _open(db) as gate:
        assert not _other_can_read(db)
        with script_writes.gated_write(gate):
            assert not _other_can_read(db)  # 「进行中」那行写完后锁还在
            _touch(gate)
            assert not _other_can_read(db)
        assert not _other_can_read(db)
    assert _other_can_read(db)


def test_missing_database_is_not_created(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="找不到数据库"), _open(tmp_path / "none.db"):
        pytest.fail("不该放行")
    assert not (tmp_path / "none.db").exists()


def test_backs_up_first_and_records_who_why_and_what(tmp_path: Path) -> None:
    db = _db(tmp_path)
    approval = "  同意\n改这一次\t\u200b "  # 会被清洗改动的也原样记
    with _open(db, approval=approval) as gate, script_writes.gated_write(gate) as log:
        _touch(gate)
        log.notes.append("改 1 行")
    assert log.backup.parent == tmp_path / "backups"
    assert log.backup.name.startswith("amane.db.pre-migrate-script-demo-")
    assert not _touched(log.backup)  # 备份是改之前的库
    path = f"scripts/demo.py --apply [完成; 备份 {log.backup.name}; 改 1 行]"
    assert _log(db) == [("api:甲 50%", "SCRIPT", path, 200, approval)]


def test_failed_write_is_recorded_as_failed(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(ValueError, match="boom"), _open(db) as gate, script_writes.gated_write(gate):
        raise ValueError("boom")
    assert [row[3] for row in _log(db)] == [500]


def test_nothing_is_written_when_the_backup_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    db = _db(tmp_path)
    monkeypatch.setattr(script_writes, "backup_sqlite_database", fail)
    with pytest.raises(OSError, match="disk full"), _open(db) as gate, script_writes.gated_write(gate):
        pytest.fail("不该放行")
    assert _log(db) == []


def test_nothing_is_written_when_the_record_cannot_be_started(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_args: object) -> int:
        raise sqlite3.OperationalError("disk I/O error")

    db = _db(tmp_path)
    monkeypatch.setattr(script_writes, "_begin", fail)
    with pytest.raises(SystemExit, match="没有写库"), _open(db) as gate, script_writes.gated_write(gate):
        pytest.fail("不该放行")


def test_says_so_when_the_result_cannot_be_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_args: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    db = _db(tmp_path)
    monkeypatch.setattr(script_writes, "_finish", fail)
    with pytest.raises(SystemExit, match="已写库"), _open(db) as gate, script_writes.gated_write(gate):
        _touch(gate)
    assert _touched(db)
    assert [row[3] for row in _log(db)] == [script_writes.IN_PROGRESS]


def test_killed_script_leaves_an_in_progress_record(tmp_path: Path) -> None:
    db = _db(tmp_path)
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "from amane.db import script_writes as s\n"
        "with s.open_gate(Path(sys.argv[1]), script='demo', params='--apply', operator='a',\n"
        "                 approval='approved by test') as gate, s.gated_write(gate):\n"
        "    os._exit(9)\n"
    )
    env = os.environ | {"PYTHONUTF8": "1"}
    done = subprocess.run([sys.executable, "-c", code, str(db)], env=env, creationflags=_NO_WINDOW, timeout=120)
    assert done.returncode == 9
    [row] = _log(db)
    assert row[3] == script_writes.IN_PROGRESS
    assert "进行中" in row[2]


def test_uncommitted_writes_are_not_recorded_as_done(tmp_path: Path) -> None:
    db = _db(tmp_path)
    with pytest.raises(SystemExit, match="没提交"), _open(db) as gate, script_writes.gated_write(gate):
        gate.connection.execute("CREATE TABLE touched (x)")
        gate.connection.commit()
        gate.connection.execute("INSERT INTO touched VALUES (1)")  # 不提交
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT count(*) FROM touched").fetchone() == (0,)
    assert [row[3] for row in _log(db)] == [500]


@pytest.mark.parametrize(("code", "status"), [(0, 200), (None, 200), (2, 500), ("错误", 500)])
def test_exit_inside_the_write_is_recorded_by_its_code(tmp_path: Path, code: int | str | None, status: int) -> None:
    db = _db(tmp_path)
    with pytest.raises(SystemExit), _open(db) as gate, script_writes.gated_write(gate):
        sys.exit(code)
    assert [row[3] for row in _log(db)] == [status]


def test_long_parameters_do_not_push_the_result_out_of_the_record(tmp_path: Path) -> None:
    db = _db(tmp_path)
    opened = script_writes.open_gate(db, script="demo", params="p" * 600, operator="甲", approval="同意改这一次")
    with opened as gate, script_writes.gated_write(gate) as log:
        log.notes.append("改 3 行")
    [row] = _log(db)
    assert len(row[2]) == 500
    assert row[2].endswith(f"[完成; 备份 {log.backup.name}; 改 3 行]")


@pytest.mark.skipif(sys.platform != "win32", reason="网络路径是 Windows 的写法")
def test_a_database_on_a_network_share_gets_a_uri_sqlite_accepts(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []

    def refuse(address: str, **_kwargs: object) -> None:
        opened.append(address)
        raise sqlite3.OperationalError("没有这台机器")

    monkeypatch.setattr(script_writes.sqlite3, "connect", refuse)
    share = PureWindowsPath(r"\\server\share\amane.db")
    monkeypatch.setattr("amane.sources.safeopen._uri", lambda path, mode: _uri_of(share, mode))

    with pytest.raises(SystemExit):
        script_writes._hold(Path("amane.db"))

    assert opened == ["file:////server/share/amane.db?mode=rw"]
