"""写库守卫: ``Metadata`` 值列的任何改动必须发生在 ``lineage_write`` 范围内, 并因此留下第二层记录.

做法: 监听 ORM 的 ``before_update`` (新建条目只有 ``upsert_metadata`` 一个入口, 由契约测试的静态扫描保证它带范围) (按属性历史找出被改的值列) 和 ``do_orm_execute`` (核心 ``update(Metadata)`` 批量语句),
改动落在当前 ``lineage_write`` 范围里就记进范围的 ``changes``, 范围结束 (没有异常) 时由 ``flush_scope`` 写成第二层字段取值记录;
改动不在任何范围里就是违规: 严格模式 (``set_strict(True)``, 测试里开) 抛 ``LineageViolation``, 否则记一条 warning 并计入 ``VIOLATIONS``.

于是以后新增的写库入口只要改了值列又没有声明范围, 契约测试 (``tests/lineage``) 与全量测试都会失败; 新增值列没有在
``fields.RECORDED`` / ``fields.EXEMPT`` 登记也会失败.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from dataclasses import dataclass, field
from typing import Any, ParamSpec, TypeVar

import structlog
from sqlalchemy import event, inspect
from sqlalchemy.orm import ORMExecuteState, Session

from . import fields as lineage_fields

logger = structlog.get_logger()

P = ParamSpec("P")
R = TypeVar("R")


class LineageViolation(RuntimeError):
    """值列在没有第二层记录范围的情况下被改."""


@dataclass
class Scope:
    origin: str
    decided_by: str = "system"
    note: str | None = None
    #: 为 True 时范围结束不自动写轻量记录 (调用方自己写完整记录, 如刮削).
    manual_record: bool = False
    #: (number, variant) -> {字段: 新值}
    changes: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    #: 批量语句改的字段 (不知道逐行新值): 字段名 -> 语句里的新值 (取得到时).
    bulk: dict[str, Any] = field(default_factory=dict)
    #: 已逐片记下的字段 (批量语句不再另记).
    noted: set[str] = field(default_factory=set)


_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar("lineage_scope", default=None)
_strict = False
VIOLATIONS: Counter[str] = Counter()

#: 登记在案的写库值列 (RECORDED), 守卫只关心它们.
_WATCHED = lineage_fields.RECORDED - {"rating"}  # rating 由 aggregate.rating 派生, 随它的输入一起记


def set_strict(strict: bool) -> None:
    global _strict
    _strict = strict


def current_scope() -> Scope | None:
    return _scope.get()


@contextlib.contextmanager
def scope(
    origin: str, *, decided_by: str = "system", note: str | None = None, manual_record: bool = False
) -> Generator[Scope]:
    """同步声明范围 (供同步代码或只需要「声明」的地方); 范围结束时的记录由 ``alexit`` 异步写."""
    sc = Scope(origin, decided_by, note, manual_record)
    token = _scope.set(sc)
    try:
        yield sc
    finally:
        _scope.reset(token)


@contextlib.asynccontextmanager
async def lineage_write(
    origin: str, *, decided_by: str = "system", note: str | None = None, manual_record: bool = False
) -> AsyncGenerator[Scope]:
    """声明: 范围里改的值列都有第二层记录. 范围正常结束时把改动写成字段取值记录 (``origin`` 是来源类别, 如 ``manual`` / ``facet_rename``).

    嵌套时内层沿用外层范围 (改动记在外层, origin 取外层).
    """
    outer = _scope.get()
    if outer is not None:
        yield outer
        return
    sc = Scope(origin, decided_by, note, manual_record)
    token = _scope.set(sc)
    try:
        yield sc
    finally:
        _scope.reset(token)
    # 只有正常结束才写 (异常时事务多半回滚, 记录不该留下). 记录写失败不挡业务, 只留 error.
    if not manual_record and (sc.changes or sc.bulk):
        from . import runtime

        await runtime.flush_scope(sc)


def lineage_entry(
    origin: str, **scope_kwargs: Any
) -> Callable[[Callable[P, Coroutine[Any, Any, R]]], Callable[P, Coroutine[Any, Any, R]]]:
    """装饰器形式的 ``lineage_write``, 用在写库值的仓库函数上."""

    def wrap(func: Callable[P, Coroutine[Any, Any, R]]) -> Callable[P, Coroutine[Any, Any, R]]:
        @functools.wraps(func)
        async def inner(*args: P.args, **kwargs: P.kwargs) -> R:
            async with lineage_write(origin, **scope_kwargs):
                return await func(*args, **kwargs)

        return inner

    return wrap


def _caller() -> str:
    """违规点: 调用栈里最靠里的 amane 业务代码 (不含本模块), 形如 ``db/repos/metadata.py:update_metadata``.

    SQLAlchemy 异步版在 greenlet 里跑同步代码, 要沿 greenlet 的父链继续往上找 (运行中的协程靠 ``f_back`` 串成调用链).
    """
    import sys

    import greenlet

    frames: list[Any] = [sys._getframe(2)]
    parent = greenlet.getcurrent().parent
    while parent is not None:
        frames.append(parent.gr_frame)
        parent = parent.parent
    for frame in frames:
        while frame is not None:
            name = frame.f_code.co_filename.replace("\\", "/")
            if "/amane/" in name and "/lineage/guard" not in name and "site-packages" not in name:
                return f"{name.split('/amane/', 1)[1]}:{frame.f_code.co_name}"
            frame = frame.f_back
    return "?"


def _violation(where: str) -> None:
    where = f"{where} @ {_caller()}"
    VIOLATIONS[where] += 1
    if _strict:
        raise LineageViolation(f"Metadata 值列在没有第二层记录范围的情况下被改: {where}")
    if VIOLATIONS[where] == 1:
        logger.warning("metadata value written without lineage scope", where=where)


def _changed_fields(target: Any) -> dict[str, Any]:
    state = inspect(target)
    out: dict[str, Any] = {}
    for name in _WATCHED:
        attr = state.attrs.get(name)
        if attr is not None and attr.history.has_changes():
            out[name] = getattr(target, name)
    return out


def _on_flush_row(_mapper: Any, _connection: Any, target: Any) -> None:
    changed = _changed_fields(target)
    if not changed:
        return
    sc = _scope.get()
    if sc is None:
        _violation(f"orm:{','.join(sorted(changed))}")
        return
    sc.changes.setdefault((target.number, target.variant or ""), {}).update(changed)


def _on_insert_row(_mapper: Any, _connection: Any, target: Any) -> None:
    """新建条目: 在范围里就记下全部值; 不在范围里不拦 (测试夹具直接建行; 生产代码的新建入口由静态检查保证带范围)."""
    sc = _scope.get()
    if sc is None:
        return
    values = {name: getattr(target, name) for name in _WATCHED if getattr(target, name, None) not in (None, "", [], {})}
    if values:
        sc.changes.setdefault((target.number, target.variant or ""), {}).update(values)


def _on_orm_execute(state: ORMExecuteState) -> None:
    if not (state.is_update or state.is_insert):
        return
    stmt = state.statement
    table = getattr(stmt, "table", None)
    if getattr(table, "name", None) != "metadata":
        return
    params = getattr(stmt, "_values", None) or {}
    names = {getattr(k, "key", str(k)) for k in params}
    changed = names & _WATCHED
    if not changed:
        return
    sc = _scope.get()
    if sc is None:
        _violation(f"bulk:{','.join(sorted(changed))}")
        return
    for key, value in params.items():
        name = getattr(key, "key", str(key))
        if name in changed and name not in sc.noted:
            sc.bulk[name] = getattr(value, "value", value)


_installed = False


def install() -> None:
    """注册守卫 (进程内一次)."""
    global _installed
    if _installed:
        return
    from amane.db.models import Metadata

    event.listen(Metadata, "before_insert", _on_insert_row)
    event.listen(Metadata, "before_update", _on_flush_row)
    event.listen(Session, "do_orm_execute", _on_orm_execute)
    _installed = True


async def note_changes(session: Any, ids: Any, values: Any) -> None:
    """批量写值的函数用: 逐片记下 ``values`` (``{metadata_id: {字段: 新值}}``) 的新值; 要在范围内调用, 不在范围内什么也不做 (守卫另行报违规)."""
    from sqlmodel import col, select

    from amane.db.models import Metadata

    sc = _scope.get()
    if sc is None or not values:
        return
    rows = await session.exec(
        select(Metadata.id, Metadata.number, Metadata.variant).where(col(Metadata.id).in_(list(ids)))
    )
    for metadata_id, number, variant in rows.all():
        changed = values.get(metadata_id)
        if changed:
            sc.changes.setdefault((number, variant or ""), {}).update(changed)
            sc.noted.update(changed)


async def note_scalar_rewrite(session: Any, column: str, names: Any, new_value: Any) -> None:
    """批量改名 / 去掉一个标量分类 (片商 / 发行商 / 系列) 之前, 逐片记下受影响的片."""
    from sqlmodel import col, select

    from amane.db.models import Metadata

    sc = _scope.get()
    if sc is None:
        return
    rows = await session.exec(
        select(Metadata.number, Metadata.variant).where(col(getattr(Metadata, column)).in_(list(names)))
    )
    for number, variant in rows.all():
        sc.changes.setdefault((number, variant or ""), {})[column] = new_value
    sc.noted.add(column)
