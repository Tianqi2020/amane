"""只读 SQL 沙箱 - 单条查询, 超时, 只读连接, 解析层授权."""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import aiosqlite

from ..db.holds import HiddenFilms, touches

# 安全边界由数据库层构成, 不需要词法校验 (正则既冗余又会误伤字面量):
# - ``mode=ro`` + ``PRAGMA query_only``: SQLite 拒绝主库与临时表的一切写语句;
# - ``sqlite3.execute`` 硬性单语句, 多语句直接报错;
# - authorizer (_readonly_authorizer): 解析层拒绝 ATTACH/DETACH 与 PRAGMA.
#   ``mode=ro`` 只约束 main 库, ATTACH 挂载的库默认以读写打开, VACUUM INTO
#   内部也经 ATTACH 授权动作 — 这两者是只读连接本身无法拦截的, 必须由
#   authorizer 拦截.


def _readonly_authorizer(action: int, arg1: str | None, *_rest: object, denied: set[str] | None = None) -> int:
    """解析层只读授权: 拒绝 ATTACH/DETACH 与除 query_only 外的 PRAGMA.

    ``query_only`` 是沙箱自身建立的连接态, 必须放行; 其余 PRAGMA (含
    journal_mode / schema_version 等写文件类) 一律拒绝.
    """
    del _rest  # 回调签名由 sqlite3 C 层固定, 多余位置参数无用
    if denied and action == sqlite3.SQLITE_READ and arg1 in denied:
        return sqlite3.SQLITE_DENY
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and arg1 != "query_only":
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


class SqlSandboxError(Exception):
    """SQL 执行失败 (含授权拒绝)."""


class SqlTimeoutError(SqlSandboxError):
    """查询超过超时."""


class SqlNeedsApproval(SqlSandboxError):
    """需要用户批准放宽超时后才能执行."""

    def __init__(self, sql: str, reason: str = "allow_slow") -> None:
        super().__init__(reason)
        self.sql = sql
        self.reason = reason


@dataclass(frozen=True, slots=True)
class SqlResult:
    """只读查询结果; ``row_count`` 为 -1 表示截断 (实际至少已取这些行)."""

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    elapsed_ms: float


def as_id_subquery_sql(sql: str) -> str:
    """把 SQL 包成 ``SELECT id FROM (...) AS _sq``, 供列表 WHERE id IN (子查询).

    子查询语法只接受 SELECT/WITH, 非查询语句在语法层即失败 — 包装本身即约束.
    """
    normalized = sql.strip().rstrip(";").strip()
    return f"SELECT id FROM ({normalized}) AS _sq"


_PROGRESS_STEPS = 10_000
"""进度回调的间隔 (虚拟机指令数): 期限精度约在毫秒级, 实测不拖慢查询, 也不影响事件循环."""


def _is_interrupted(exc: sqlite3.Error) -> bool:
    """进度回调中断的语句报 SQLITE_INTERRUPT."""
    return isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT


#: 注释与字符串字面量; 查「有没有点名 main 库」时先去掉.
_NOISE = re.compile(r"--[^\n]*|/\*.*?(?:\*/|$)|'(?:[^']|'')*'", re.DOTALL)
_MAIN_SCHEMA = re.compile(r'(?<![\w])["`\[]?main["`\]]?\s*\.', re.IGNORECASE)
#: 一次传给过滤函数的列数 (SQLite 函数参数上限内).
_ARGS_PER_CALL = 50


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _hide_held(conn: aiosqlite.Connection, hidden: HiddenFilms) -> set[str]:
    """(fork) 暂停处理: 给每张表建同名临时视图挡住暂停影片的行 (同名时临时视图优先于主库).

    返回不许直接读的名字: 主库里的视图和虚表 (及其影子表) 会绕过临时视图.
    """
    await conn.create_function("amane_mentions", -1, lambda *values: int(any(map(hidden.mentions, values))))
    await conn.create_function("amane_held_number", 1, lambda value: int(touches(str(value or ""), hidden.keys)))
    await conn.create_function("amane_held_film", 1, lambda value: int(value in hidden.metadata_ids))
    await conn.create_function("amane_held_file", 1, lambda value: int(value in hidden.media_ids))
    async with conn.execute("SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view')") as cursor:
        entries = [(row[0], row[1], row[2] or "") for row in await cursor.fetchall()]
    virtual = [name for _, name, sql in entries if sql.upper().startswith("CREATE VIRTUAL")]
    denied = {name for kind, name, _ in entries if kind == "view"}
    denied |= {name for _, name, _ in entries if any(name == v or name.startswith(f"{v}_") for v in virtual)}
    for _, name, _sql in entries:
        if name in denied or name.startswith("sqlite_"):
            continue
        async with conn.execute(f"PRAGMA table_info({_quoted(name)})") as cursor:
            columns = [row[1] for row in await cursor.fetchall()]
        where = [
            f"NOT amane_mentions({', '.join(_quoted(c) for c in columns[i : i + _ARGS_PER_CALL])})"
            for i in range(0, len(columns), _ARGS_PER_CALL)
        ]
        if name == "metadata":
            where.append('NOT amane_held_film("id")')
        if name == "media_files":
            where.append('NOT amane_held_file("id")')
        for column, check in (
            ("metadata_id", "amane_held_film"),
            ("media_file_id", "amane_held_file"),
            ("number", "amane_held_number"),
        ):
            if column in columns:
                where.append(f"NOT {check}({_quoted(column)})")
        if name == "processing_holds":
            where = ["0"]
        await conn.execute(
            f"CREATE TEMP VIEW {_quoted(name)} AS SELECT * FROM main.{_quoted(name)} WHERE {' AND '.join(where)}"
        )
    return denied


class ReadonlySqlSandbox:
    """对主库文件开只读 URI 连接执行查询."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)

    async def execute(
        self,
        sql: str,
        *,
        timeout_ms: int,
        allow_slow: bool = False,
        approved: bool = False,
        max_rows: int | None = None,
        hidden: HiddenFilms | None = None,
    ) -> SqlResult:
        """执行只读 SQL. ``hidden`` (fork): 略去暂停处理的影片.

        ``allow_slow`` 且未 ``approved`` 时不执行, 抛 ``SqlNeedsApproval``.
        ``approved`` 只跳过这道闸门, 超时仍取 ``timeout_ms`` — 它不随批准自动放宽.
        """
        if allow_slow and not approved:
            raise SqlNeedsApproval(sql)

        normalized = sql.strip().rstrip(";").strip()
        if not normalized:
            raise SqlSandboxError("SQL 为空")
        if hidden is not None and _MAIN_SCHEMA.search(_NOISE.sub(" ", normalized)):
            raise SqlSandboxError("查询里不能写 main. 前缀, 直接写表名")
        uri = self._db_path.resolve().as_uri() + "?mode=ro"

        try:
            return await self._run(uri, normalized, timeout_ms=timeout_ms, max_rows=max_rows, hidden=hidden)
        except sqlite3.Error as exc:
            # 列名/表名错误等必须变成工具可回收的 SqlSandboxError,
            # 否则会冒泡成 SSE StreamError 打断整轮 (模型无法自行修改 SQL 重试).
            raise SqlSandboxError(str(exc)) from exc

    async def _run(
        self, uri: str, sql: str, *, timeout_ms: int, max_rows: int | None, hidden: HiddenFilms | None
    ) -> SqlResult:
        """超时只计执行与取行, 不计建连: 建连耗时随磁盘负载波动, 计入会让轻量查询被误判超时.

        查询在 aiosqlite 的专属线程里运行, 取消协程停不下它; 只能由 SQLite 每隔
        ``_PROGRESS_STEPS`` 条虚拟机指令回调一次, 越过期限即中断当前语句.
        """
        async with aiosqlite.connect(uri, uri=True) as conn:
            denied = await _hide_held(conn, hidden) if hidden is not None else set()
            await conn.execute("PRAGMA query_only = ON")
            await conn.set_authorizer(partial(_readonly_authorizer, denied=denied))
            conn.row_factory = aiosqlite.Row
            started = time.perf_counter()
            deadline = started + max(timeout_ms, 1) / 1000.0
            await conn.set_progress_handler(lambda: time.perf_counter() > deadline, _PROGRESS_STEPS)
            try:
                cursor = await conn.execute(sql)
                try:
                    description = cursor.description or ()
                    columns = [col[0] for col in description]
                    if max_rows is None:
                        raw_rows = await cursor.fetchall()
                    else:
                        raw_rows = await cursor.fetchmany(max_rows)
                    rows = [list(row) for row in raw_rows]
                    # row_count: 若截断则至少为已取行数; 全量时等于 len(rows)
                    row_count = len(rows)
                    if max_rows is not None and len(rows) == max_rows:
                        # 再取一行探测是否还有更多 - 不把探测行并入结果
                        more = list(await cursor.fetchmany(1))
                        if more:
                            # 未知精确总数时用 -1 表示"至少 max_rows"
                            row_count = -1
                finally:
                    await cursor.close()
            except sqlite3.Error as exc:
                if not _is_interrupted(exc):
                    raise
                elapsed_ms = (time.perf_counter() - started) * 1000.0
                raise SqlTimeoutError(f"查询超时 ({elapsed_ms:.0f}ms > {timeout_ms}ms)") from exc
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return SqlResult(columns=columns, rows=rows, row_count=row_count, elapsed_ms=elapsed_ms)
