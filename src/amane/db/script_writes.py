"""(fork, Q468) 维护脚本 (``scripts/``) 直接写库前后的统一处理: 不经接口, 中间件与总记录管不到, 在这里补上.

``open_gate``: 要有操作者与用户同意原话, 库已迁移到最新, 且拿得到独占锁; 退出 ``with`` 前**一直持有**这把锁, 期间应用打不开库
(启动时报 database is locked). 读库、备份、写入、记录全走这同一个连接 (``Gate.connection`` / ``Gate.engine()``).
``gated_write``: 在 ``backups/`` 做备份, 先往 ``operation_log`` 插一行「进行中」(状态 102) 再放行写入, 结束改成 200 / 500;
进程被强杀时这一行留在 102. 任一项不满足抛 ``SystemExit``.
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import time
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import aiosqlite
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool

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
from ..sources.safeopen import sqlite_uri
from .backup_new import BACKUP_DIRNAME
from .engine import BUSY_TIMEOUT_MS
from .operation_log_models import OperationLog
from .repository import Repository
from .sqlite_migrate import backup_sqlite_database, needs_upgrade

IN_PROGRESS = 102
"""``operation_log.status``: 脚本开始写了, 还没记下结果."""
_PROBE_SECONDS = 1.0
_PATH_MAX = 500


class _HeldConnection(sqlite3.Connection):
    """``close()`` 不真关 (引擎归还、``closing`` 都会调): 关了独占锁就放了. 由 ``open_gate`` 退出时 ``release``."""

    def close(self) -> None:
        pass

    def release(self) -> None:
        super().close()


@dataclass(frozen=True)
class Gate:
    db: Path
    script: str
    params: str
    """这次跑的参数 (记进修改记录)."""
    operator: str
    approval: str
    """命令行原样的原话, 不清洗."""
    connection: sqlite3.Connection
    """持有独占锁的连接; 脚本读写库都用它."""

    @asynccontextmanager
    async def engine(self) -> AsyncGenerator[AsyncEngine]:
        """只用持锁连接的引擎 (一个连接, 不迁移、不另开). 每个事件循环各建一个, 出 ``with`` 即拆."""
        held = self.connection

        async def creator() -> aiosqlite.Connection:
            return await aiosqlite.Connection(lambda: held, iter_chunk_size=64)

        engine = create_async_engine(
            f"sqlite+aiosqlite:///{self.db}",
            async_creator=creator,
            poolclass=AsyncAdaptedQueuePool,
            pool_size=1,
            max_overflow=0,
        )
        try:
            yield engine
        finally:
            await engine.dispose()


@dataclass
class WriteLog:
    """``gated_write`` 交给脚本: 备份路径, 以及要记进修改记录的批次号、条数等."""

    backup: Path
    notes: list[str] = field(default_factory=list)


def add_gate_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--operator", help=f"写库时必填: 谁在改 (最长 {NAME_MAX} 字), 记进修改记录")
    parser.add_argument(
        "--approval", help=f"写库时必填: 用户同意这次改动的原话 ({APPROVAL_MIN}～{APPROVAL_MAX} 字), 原样记进修改记录"
    )


def _hold(db: Path) -> _HeldConnection:
    """拿独占锁并一直持有. 应用的库是 WAL 模式, 任何进程里的任何连接 (含连接池里空闲的) 都持有共享锁,
    与应用监听哪个端口、由谁启动无关; 拿不到 (或打不开) 就抛 ``SystemExit``. 不创建库."""
    con: _HeldConnection | None = None
    try:
        con = sqlite3.connect(
            sqlite_uri(db.resolve(), "rw"),  # 映射盘解析成网络路径时 ``as_uri()`` 的写法 SQLite 不认
            uri=True,
            timeout=_PROBE_SECONDS,
            check_same_thread=False,  # 引擎在自己的线程里用它
            factory=_HeldConnection,
        )
        con.execute("PRAGMA locking_mode=EXCLUSIVE")  # 要在第一次读库之前
        con.execute("BEGIN EXCLUSIVE")
        con.execute("SELECT count(*) FROM sqlite_master")
        con.commit()  # 独占模式下提交后锁仍在
        con.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA foreign_keys=ON")
    except sqlite3.Error as exc:
        if con is not None:
            con.release()
        raise SystemExit(
            f"错误: 拿不到 {db} 的独占锁 ({exc}), 多半是应用 (开发版) 正在运行. "
            "先停掉它再跑, 或改在界面 / 接口里做; 库没有改动."
        ) from exc
    return con


def database_busy(db: Path) -> str | None:
    """库是否正被别的连接开着 (是就返回原因); 只探测, 不持有."""
    try:
        con = _hold(db)
    except SystemExit as exc:
        return str(exc.__cause__)
    con.release()
    return None


@contextmanager
def open_gate(db: Path, *, script: str, params: str, operator: str | None, approval: str | None) -> Generator[Gate]:
    """写库前的检查 (不写任何东西), 通过后持锁到 ``with`` 结束. ``operator`` / ``approval`` 是命令行原样的文字."""
    headers = {OPERATOR_HEADER: quote(operator or ""), APPROVAL_HEADER: quote(approval or "")}
    if declared_name(headers) is None:
        raise SystemExit("错误: 写库要带 --operator <名字>.")
    if len((operator or "").strip()) > NAME_MAX:
        raise SystemExit(f"错误: --operator 最长 {NAME_MAX} 字.")
    if approval is None or approval_text(headers) is None or len(approval) > APPROVAL_MAX:
        raise SystemExit(f'错误: 写库要带 --approval "<用户原话>" ({APPROVAL_MIN}～{APPROVAL_MAX} 字).')
    if not db.is_file():
        raise SystemExit(f"错误: 找不到数据库 {db}.")
    try:
        stale = needs_upgrade(db)  # 另开连接读版本, 所以在持锁之前
    except RuntimeError as exc:
        raise SystemExit(f"错误: {exc}") from exc
    if stale:
        raise SystemExit("错误: 数据库没有迁移到最新版本; 先启动新版应用迁移, 本脚本不替用户迁移.")
    con = _hold(db)
    try:
        yield Gate(db, script, params, classify(headers), approval, con)
    finally:
        con.release()


def _describe(gate: Gate, state: str, log: WriteLog) -> str:
    head = f"scripts/{gate.script}.py "
    tail = " [" + "; ".join([state, f"备份 {log.backup.name}", *log.notes]) + "]"
    room = max(0, _PATH_MAX - len(head) - len(tail))  # 太长时只截参数, 状态、备份名与条数留全
    return f"{head}{gate.params[:room]}{tail}"[:_PATH_MAX]


async def _begin(gate: Gate, log: WriteLog) -> int:
    row = OperationLog(
        operator=gate.operator,
        method="SCRIPT",
        path=_describe(gate, "进行中", log),
        status=IN_PROGRESS,
        duration_ms=0,
        approval=gate.approval,
    )
    async with gate.engine() as engine:
        await Repository(engine).add_operation(row)
    if row.id is None:
        raise RuntimeError("operation_log 没有分到行号")
    return row.id


def _finish(gate: Gate, row_id: int, status: int, path: str, duration_ms: float) -> None:
    con = gate.connection
    con.rollback()  # 出错时可能还留着没提交的事务
    cursor = con.execute(
        "UPDATE operation_log SET status = ?, path = ?, duration_ms = ? WHERE id = ?",
        (status, path, round(duration_ms, 1), row_id),
    )
    con.commit()
    if cursor.rowcount != 1:
        raise sqlite3.OperationalError(f"operation_log 里没有第 {row_id} 行")


@contextmanager
def gated_write(gate: Gate) -> Generator[WriteLog]:
    """备份、记「进行中」后放行写入; 正常结束改记 200, 抛异常记 500 (可能已改了一部分, 用备份核对). 不能在事件循环里用."""
    backup = backup_sqlite_database(
        gate.db, dest_dir=gate.db.parent / BACKUP_DIRNAME, label=f"script-{gate.script}", source=gate.connection
    )
    if backup is None:
        raise SystemExit("错误: 数据库备份失败 (库文件为空), 没有写库.")
    print(f"备份: {backup}")  # noqa: T201
    log = WriteLog(backup)
    try:
        row_id = asyncio.run(_begin(gate, log))
    except Exception as exc:
        raise SystemExit(f"错误: 修改记录写不进 ({exc}), 没有写库.") from exc
    began = time.monotonic()

    def record(status: int, state: str) -> None:
        _finish(gate, row_id, status, _describe(gate, state, log), (time.monotonic() - began) * 1000)

    def failed(state: str) -> None:
        try:
            record(500, state)
        except Exception as exc:  # 记录改不了不能盖掉原来的错误; 那一行留在「进行中」
            print(f"出错后修改记录没改成: {exc}; 备份在 {backup}", file=sys.stderr)  # noqa: T201

    def succeeded() -> None:
        if gate.connection.in_transaction:  # 记结果前要回滚, 这些写入会丢, 不能记成完成
            failed("写入没提交, 已丢弃")
            raise SystemExit(f"错误: 脚本有写入没提交, 已丢弃; 核对库与备份 {backup}.")
        try:
            record(200, "完成")
        except Exception as exc:
            raise SystemExit(
                f"错误: 已写库, 但修改记录没记上结果 ({exc}); 记录停在「进行中」, 备份在 {backup}."
            ) from exc

    try:
        with as_operator(gate.operator, gate.approval):
            yield log
    except SystemExit as exc:
        if exc.code in (None, 0):
            succeeded()
        else:
            failed("中途出错")
        raise
    except BaseException:
        failed("中途出错")
        raise
    succeeded()
