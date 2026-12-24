"""(fork) 一份 SQLite 备份好不好: ``PRAGMA quick_check``、各表行数、内容指纹. 只读."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import stat
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from urllib.parse import quote

from .backup_judge import FILLED_COLUMNS

_SQLITE_MAGIC = b"SQLite format 3\x00"
_MINOR = re.compile(r"(NULL|NUMERIC|TEXT|non-\w+) value in |CHECK constraint failed in ")
"""``quick_check`` 报的内容小毛病 (某一行的值不合约束): 库的结构是好的, 备份照实抄了原库, 不算损坏."""


class CheckState(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    """能打开, 但里面没有任何表."""
    BAD = "bad"
    UNKNOWN = "unknown"
    """这次没能检查 (被占用、读不开); 不当作损坏, 下次清理再查."""


@dataclass(frozen=True)
class CheckResult:
    state: CheckState
    sha256: str | None = None
    rows: dict[str, int] = field(default_factory=dict)
    detail: str = ""
    """``quick_check`` 报的问题 (损坏的, 或 ``state`` 仍是 ``OK`` 的小毛病)."""
    version: str = ""
    """库结构版本: alembic 版本号, 没有就是 ``user_version``."""


def _sqlite_uri(path: Path) -> str:
    posix = path.absolute().as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return f"file://{quote(posix, safe='/:')}?mode=ro"


def _count(conn: sqlite3.Connection, table: str) -> int:
    quoted = table.replace('"', '""')
    return conn.execute(f'SELECT count(*) FROM "{quoted}"').fetchone()[0]


def row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """每张普通表的行数; 虚拟表与它的影子表不算 (行数随内部合并变动, 有的模块这里也打不开)."""
    names = [
        row[0]
        for row in conn.execute("SELECT name FROM pragma_table_list WHERE schema = 'main' AND type = 'table'")
        if not row[0].startswith("sqlite_")
    ]
    return {name: _count(conn, name) for name in names} | filled_counts(conn, names)


def filled_counts(conn: sqlite3.Connection, tables: Collection[str]) -> dict[str, int]:
    """``FILLED_COLUMNS`` 里各列有值的行数; 没有的列不算."""
    found: dict[str, int] = {}
    for table, columns in FILLED_COLUMNS.items():
        if table not in tables:
            continue
        present = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        for column in columns:
            if column not in present:
                continue
            query = f'SELECT count(*) FROM "{table}" WHERE "{column}" IS NOT NULL AND "{column}" NOT IN (\'\', \'[]\')'
            found[f"{table}#{column}"] = conn.execute(query).fetchone()[0]
    return found


def _version(conn: sqlite3.Connection, rows: dict[str, int]) -> str:
    if "alembic_version" in rows:
        return ",".join(sorted(str(row[0]) for row in conn.execute("SELECT version_num FROM alembic_version")))
    return str(conn.execute("PRAGMA user_version").fetchone()[0])


def live_table_counts(db_path: Path, tables: Sequence[str]) -> dict[str, int] | None:
    """正在用的库里这些表的行数 (表不存在记 0); 库读不到返回 ``None``."""
    try:
        conn = sqlite3.connect(_sqlite_uri(db_path), uri=True)
        try:
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            return {name: _count(conn, name) if name in present else 0 for name in tables}
        finally:
            conn.close()
    except OSError, sqlite3.Error:
        return None


def _wal(path: Path) -> Path | None:
    """旁边有内容的 ``-wal`` 普通文件."""
    wal = path.with_name(path.name + "-wal")
    try:
        st = wal.lstat()
    except OSError:
        return None
    return wal if stat.S_ISREG(st.st_mode) and st.st_size > 0 else None


def digest_of(path: Path) -> str | None:
    """内容指纹 (主文件与 ``-wal``); 读不开返回 ``None``."""
    wal = _wal(path)
    digest = hashlib.sha256()
    try:
        for part in [path, wal] if wal is not None else [path]:
            with part.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def check_backup(path: Path, *, with_digest: bool = True) -> CheckResult:
    """只读打开, 跑 ``PRAGMA quick_check``、数各表行数; ``with_digest`` 时顺手算指纹.

    没有 ``-wal`` 时按不可变文件打开, 不在旁边生成任何文件.
    """
    try:
        with path.open("rb") as handle:
            if handle.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
                return CheckResult(CheckState.BAD, detail="file is not a database")
        has_wal = _wal(path) is not None
        conn = sqlite3.connect(_sqlite_uri(path) + ("" if has_wal else "&immutable=1"), uri=True)
        try:
            problems = [str(row[0]) for row in conn.execute("PRAGMA quick_check").fetchall()]
            if problems == ["ok"]:
                problems = []
            detail = "; ".join(problems[:5])
            if not all(_MINOR.match(problem) for problem in problems):
                return CheckResult(CheckState.BAD, detail=detail)
            rows = row_counts(conn)
            version = _version(conn, rows)
        finally:
            conn.close()
    except (OSError, sqlite3.OperationalError) as exc:
        return CheckResult(CheckState.UNKNOWN, detail=str(exc))
    except sqlite3.DatabaseError as exc:
        return CheckResult(CheckState.BAD, detail=str(exc))
    sha256 = digest_of(path) if with_digest else None
    return CheckResult(
        CheckState.OK if rows else CheckState.EMPTY, sha256=sha256, rows=rows, detail=detail, version=version
    )
