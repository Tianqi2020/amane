"""(fork, Q468) 维护脚本 (``scripts/``) 直接写库前后的统一处理: 不经接口, 中间件与总记录管不到, 在这里补上.

``open_gate``: 要有操作者与用户同意原话 (长度限制同接口的请求头, ``amane.operator_context``)、库没有别的程序开着、库已迁移到最新;
只检查, 不写. ``gated_write``: 再查一次占用, 在 ``backups/`` 做在线备份, 写入期间绑定操作者与原话, 结束后 (含中途出错)
往 ``operation_log`` 记一行. 任一项不满足抛 ``SystemExit``.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from ..operator_context import (
    APPROVAL_HEADER,
    APPROVAL_MAX,
    APPROVAL_MIN,
    NAME_MAX,
    OPERATOR_HEADER,
    approval_text,
    as_operator,
    classify,
    declared_name,
)
from .backup_new import BACKUP_DIRNAME
from .engine import create_async_engine_from_path
from .operation_log_models import OperationLog
from .repository import Repository
from .sqlite_migrate import backup_sqlite_database, needs_upgrade

_PROBE_SECONDS = 1.0


@dataclass(frozen=True)
class Gate:
    db: Path
    script: str
    operator: str
    approval: str


def add_gate_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--operator", help=f"写库时必填: 谁在改 (最长 {NAME_MAX} 字), 记进修改记录")
    parser.add_argument(
        "--approval", help=f"写库时必填: 用户同意这次改动的原话 ({APPROVAL_MIN}～{APPROVAL_MAX} 字), 记进修改记录"
    )


def database_busy(db: Path) -> str | None:
    """库正被别的连接开着时返回原因, 否则 None. 不创建库, 不改数据.

    判据是能不能拿到 SQLite 的独占锁: 应用的库是 WAL 模式, 任何进程里的任何连接 (含连接池里空闲的) 都持有共享锁,
    与应用监听哪个端口、由谁启动无关. 打不开或读不了也按不可写处理.
    """
    try:
        uri = f"{db.resolve().as_uri()}?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=_PROBE_SECONDS, isolation_level=None)) as con:
            con.execute("PRAGMA locking_mode=EXCLUSIVE")
            con.execute("BEGIN EXCLUSIVE")
            con.execute("SELECT count(*) FROM sqlite_master")
            con.execute("ROLLBACK")
    except sqlite3.Error as exc:
        return str(exc)
    return None


def _refuse_busy(db: Path) -> None:
    if (reason := database_busy(db)) is not None:
        raise SystemExit(
            f"错误: 拿不到 {db} 的独占锁 ({reason}), 多半是应用 (开发版) 正在运行. "
            "先停掉它再跑, 或改在界面 / 接口里做; 库没有改动."
        )


def open_gate(db: Path, *, script: str, operator: str | None, approval: str | None) -> Gate:
    """写库前的检查 (不写任何东西). ``operator`` / ``approval`` 是命令行原样的文字."""
    headers = {OPERATOR_HEADER: quote(operator or ""), APPROVAL_HEADER: quote(approval or "")}
    if declared_name(headers) is None:
        raise SystemExit("错误: 写库要带 --operator <名字>.")
    if (text := approval_text(headers)) is None:
        raise SystemExit(f'错误: 写库要带 --approval "<用户原话>" ({APPROVAL_MIN}～{APPROVAL_MAX} 字).')
    if not db.is_file():
        raise SystemExit(f"错误: 找不到数据库 {db}.")
    _refuse_busy(db)
    try:
        stale = needs_upgrade(db)
    except RuntimeError as exc:
        raise SystemExit(f"错误: {exc}") from exc
    if stale:
        raise SystemExit("错误: 数据库没有迁移到最新版本; 先启动新版应用迁移, 本脚本不替用户迁移.")
    return Gate(db, script, classify(headers), text)


async def _record(gate: Gate, status: int, duration_ms: float) -> None:
    engine = await create_async_engine_from_path(gate.db)
    try:
        await Repository(engine).add_operation(
            OperationLog(
                operator=gate.operator,
                method="SCRIPT",
                path=f"scripts/{gate.script}.py",
                status=status,
                duration_ms=round(duration_ms, 1),
                approval=gate.approval,
            )
        )
    finally:
        await engine.dispose()


@contextmanager
def gated_write(gate: Gate) -> Generator[Path]:
    """备份后放行写入, 交出备份路径; 正常结束记 200, 抛异常记 500 (可能已改了一部分, 用备份核对). 不能在事件循环里用."""
    _refuse_busy(gate.db)
    backup = backup_sqlite_database(gate.db, dest_dir=gate.db.parent / BACKUP_DIRNAME, label=f"script-{gate.script}")
    if backup is None:
        raise SystemExit("错误: 数据库备份失败 (库文件为空), 没有写库.")
    print(f"备份: {backup}")  # noqa: T201
    began = time.monotonic()
    try:
        with as_operator(gate.operator, gate.approval):
            yield backup
    except BaseException:
        try:
            asyncio.run(_record(gate, 500, (time.monotonic() - began) * 1000))
        except Exception as exc:  # 记录写不进不能盖掉原来的错误
            print(f"修改记录没写进: {exc}", file=sys.stderr)  # noqa: T201
        raise
    asyncio.run(_record(gate, 200, (time.monotonic() - began) * 1000))
