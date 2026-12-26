"""(fork) 治理规则全表的缓存 (台账 Q44): 每写一部片都要读全表, 规则没变时不重读.

漏失效会让影片按旧规则写库, 所以只在下面几条全部成立时读、存缓存:

1. 写会话 (``Repository._write_session``), 且本连接的事务已经拿到 SQLite 写锁 (执行过 ``BEGIN IMMEDIATE`` 或写语句).
   此时看到的一定是最新数据, 别的连接也不可能在提交中途. 写会话里的纯 ``SELECT`` 落在事务之外, ``SAVEPOINT``
   开出的是延迟事务 (快照可能已旧), 这两种都照旧读全表.
2. 没有任何连接带着没结束的规则改动. 语句监听把碰过 ``facet_rules`` 的连接记下来并让版本号加一; 事务有没有结束看驱动
   连接的 ``in_transaction``, 不靠 ``commit`` 事件 (它在真正提交之前派发, 裸 SQL 提交也不派发). 结束后版本号再加一.
3. 版本号与 ``count(*)`` / ``max(id)`` / ``max(updated_at)`` 都和存的时候一致 (后者挡住绕过引擎的改动).

按引擎分开存; 状态不引用引擎, 引擎回收时一并回收. 返回值多处共用, 只读.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import suppress
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, event
from sqlalchemy.exc import InvalidRequestError
from sqlmodel import col, func, select

from .models import FacetRule

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlmodel.ext.asyncio.session import AsyncSession

    from .facet_rules import RulesByKind

#: 写会话 ``info`` 里的标记键.
WRITE_SESSION_KEY = "rules_cache_write_session"

# 判定宁可多认 (多认只是少用一次缓存): 语句里同时出现表名与任一改动动词.
_TABLE = re.compile(r"\bfacet_rules\b", re.IGNORECASE)
_CHANGE = re.compile(r"\b(insert|update|delete|replace|drop|alter)\b", re.IGNORECASE)
_WRITE_VERBS = frozenset({"insert", "update", "delete", "replace"})


@dataclass
class _State:
    version: int = 0
    #: 读法的名字 -> (版本号, 指纹, 读到的值); 各种读法 (全表、手动规则……) 一起失效.
    entries: dict[str, tuple[int, tuple[Any, ...], Any]] = field(default_factory=dict)
    #: 带着规则改动的驱动连接 -> 改动语句是否还在执行.
    changing: dict[Any, bool] = field(default_factory=dict)
    #: 当前事务持着写锁的驱动连接.
    locked: set[Any] = field(default_factory=set)

    def settle(self, raw: Any) -> None:
        """改动语句执行完、事务也结束了 (提交或回滚): 版本号加一, 去掉标记."""
        if self.changing.get(raw) is False and not _in_transaction(raw):
            del self.changing[raw]
            self.version += 1

    def usable(self, raw: Any) -> bool:
        for other in list(self.changing):
            self.settle(other)
        return not self.changing and raw in self.locked and _in_transaction(raw)


_STATES: WeakKeyDictionary[Engine, _State] = WeakKeyDictionary()


def _in_transaction(raw: Any) -> bool:
    try:
        return bool(raw.in_transaction)
    except ValueError, sqlite3.ProgrammingError:  # 连接已关: 事务随之结束
        return False


def install(engine: AsyncEngine) -> None:
    """给引擎挂语句监听; 重复调用无副作用. 没挂过的引擎不缓存."""
    sync = getattr(engine, "sync_engine", None)
    if not isinstance(sync, Engine) or sync in _STATES:  # 测试里的桩引擎
        return
    state = _STATES[sync] = _State()

    @event.listens_for(sync, "before_cursor_execute")
    def _before(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        raw = conn.connection.driver_connection
        # 下一条语句开始时还不在事务里: 上一个事务已结束. 同一连接接着开新事务之后就看不出来了, 要在这里结清.
        state.settle(raw)
        if not _in_transaction(raw):
            state.locked.discard(raw)
        if _TABLE.search(statement) and _CHANGE.search(statement):
            state.changing[raw] = True
            state.version += 1

    @event.listens_for(sync, "after_cursor_execute")
    def _after(conn: Any, cursor: Any, statement: str, *_: Any) -> None:
        raw = conn.connection.driver_connection
        if raw in state.changing:
            state.changing[raw] = False
        words = statement.split(None, 2)
        verb = words[0].lower() if words else ""
        immediate = verb == "begin" and len(words) > 1 and words[1].lower() in ("immediate", "exclusive")
        if (immediate or verb in _WRITE_VERBS) and _in_transaction(raw):
            state.locked.add(raw)

    @event.listens_for(sync, "handle_error")
    def _error(context: Any) -> None:
        cursor_context = context.execution_context
        if cursor_context is None:
            return
        with suppress(InvalidRequestError):  # 连接已判失效: 访问它会抛, 不能盖掉原异常
            raw = cursor_context.root_connection.connection.driver_connection
            if raw in state.changing:
                state.changing[raw] = False

    @event.listens_for(sync, "checkin")
    def _checkin(dbapi_connection: Any, record: Any) -> None:
        # 归还时已回滚: 这个连接上不会再有正在执行的语句和持着的写锁.
        raw = record.driver_connection
        state.locked.discard(raw)
        if raw in state.changing:
            state.changing[raw] = False
            state.settle(raw)


def _freeze(rules: RulesByKind) -> RulesByKind:
    return MappingProxyType({kind: MappingProxyType(dict(by_name)) for kind, by_name in rules.items()})


async def cached_rules(session: AsyncSession, read: Callable[[AsyncSession], Awaitable[RulesByKind]]) -> RulesByKind:
    """``read`` 读全表; 能证明缓存还对时直接给缓存. 返回值一律只读."""

    async def frozen(current: AsyncSession) -> RulesByKind:
        return _freeze(await read(current))

    return await cached_read(session, "all", frozen)


async def cached_read[T](session: AsyncSession, key: str, read: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """从规则表读出来的任意结果按 ``key`` 缓存, 条件与失效同模块说明; ``read`` 的返回值多处共用, 须只读."""
    state = _STATES.get(session.get_bind().engine) if session.info.get(WRITE_SESSION_KEY) else None
    if state is None:
        return await read(session)
    # 指纹查询经会话执行, 先触发自动 flush: 本会话未落库的规则改动在下面的判定之前就被监听记下.
    stmt = select(func.count(), func.max(col(FacetRule.id)), func.max(col(FacetRule.updated_at)))
    fingerprint = tuple((await session.exec(stmt.select_from(FacetRule))).one())
    connection = await session.connection()
    assert connection.sync_connection is not None
    raw = connection.sync_connection.connection.driver_connection
    if not state.usable(raw):
        return await read(session)
    version = state.version
    if (entry := state.entries.get(key)) is not None and entry[0] == version and entry[1] == fingerprint:
        return entry[2]
    value = await read(session)
    if state.usable(raw) and state.version == version:
        state.entries[key] = (version, fingerprint, value)
    return value
