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
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

import structlog
from sqlalchemy import event, inspect
from sqlalchemy.orm import ORMExecuteState, Session

from . import fields as lineage_fields

if TYPE_CHECKING:
    from .cast_changes import CastNote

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
    #: (number, variant) -> {字段: 改前的值}; 新建条目没有.
    before: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    #: (number, variant) -> {字段: 来源说明 (``origin`` / ``source_key`` / ``payload_sha256`` / ``steps``)}: 入口自己知道值来自哪里时用
    #: (例如用户在详情页给字段换了来源站), 覆盖默认的「入口名」来源.
    overrides: dict[tuple[str, str], dict[str, dict[str, Any]]] = field(default_factory=dict)
    #: (fork, Q336) (number, variant) -> 演员表改动的补充 (``runtime.annotate_cast``); ``("*", "")`` 对范围里所有片. ``flush_scope`` 算前后差时用.
    cast_notes: dict[tuple[str, str], CastNote] = field(default_factory=dict)
    #: (fork, Q336) (number, variant) -> 影片 id: 演员表改动记录按它取代与查询; 还没做过身份判定的片第二层里查不到 id.
    film_ids: dict[tuple[str, str], int] = field(default_factory=dict)


_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar("lineage_scope", default=None)
_strict = False
VIOLATIONS: Counter[str] = Counter()

#: 登记在案的写库值列 (RECORDED), 守卫只关心它们.
_WATCHED = lineage_fields.RECORDED - {"rating"}  # rating 由 aggregate.rating 派生, 随它的输入一起记


def set_strict(strict: bool) -> None:
    global _strict  # noqa: PLW0603 进程级开关与事件只挂一次的记号
    _strict = strict


def current_scope() -> Scope | None:
    return _scope.get()


@contextlib.contextmanager
def use_scope(sc: Scope | None) -> Generator[None]:
    """(fork, Q336) 在给定范围里跑一段 (范围由调用方自己持有、自己写记录)."""
    token = _scope.set(sc)
    try:
        yield
    finally:
        _scope.reset(token)


@contextlib.contextmanager
def detached_scope() -> Generator[None]:
    """(fork, Q336) 暂时脱开外层范围: 里面的写库函数另开自己的范围并各自落记录.
    给「外层范围里顺带改别的片」的提交后钩子用: 外层是刮削 (``manual_record``) 时改动记进它的范围就丢了."""
    with use_scope(None):
        yield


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
    if not manual_record and (sc.changes or sc.bulk or sc.cast_notes):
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


def _before_values(target: Any, names: Any) -> dict[str, Any]:
    """被改字段改前的值 (属性历史里的旧值; 取不到的不记)."""
    state = inspect(target)
    out: dict[str, Any] = {}
    for name in names:
        history = state.attrs[name].history
        if history.deleted:
            out[name] = history.deleted[0]
    return out


def _on_flush_row(_mapper: Any, _connection: Any, target: Any) -> None:
    changed = _changed_fields(target)
    if not changed:
        return
    sc = _scope.get()
    if sc is None:
        _violation(f"orm:{','.join(sorted(changed))}")
        return
    key = (target.number, target.variant or "")
    sc.film_ids[key] = target.id
    sc.changes.setdefault(key, {}).update(changed)
    sc.before.setdefault(key, {}).update(
        {k: v for k, v in _before_values(target, changed).items() if k not in sc.before.get(key, {})}
    )


def _on_insert_row(_mapper: Any, _connection: Any, target: Any) -> None:
    """新建条目: 在范围里就记下全部值; 不在范围里不拦 (测试夹具直接建行; 生产代码的新建入口由静态检查保证带范围)."""
    sc = _scope.get()
    if sc is None:
        return
    values = {name: getattr(target, name) for name in _WATCHED if getattr(target, name, None) not in (None, "", [], {})}
    if values:
        sc.changes.setdefault((target.number, target.variant or ""), {}).update(values)


def _on_inserted_row(_mapper: Any, _connection: Any, target: Any) -> None:
    """(fork, Q336) 新建条目的 id 插入后才有."""
    sc = _scope.get()
    if sc is not None:
        sc.film_ids[(target.number, target.variant or "")] = target.id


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
    global _installed  # noqa: PLW0603 进程级开关与事件只挂一次的记号
    if _installed:
        return
    from amane.db.models import Metadata

    event.listen(Metadata, "before_insert", _on_insert_row)
    event.listen(Metadata, "before_update", _on_flush_row)
    event.listen(Metadata, "after_insert", _on_inserted_row)  # (fork, Q336)
    event.listen(Session, "do_orm_execute", _on_orm_execute)
    _installed = True


async def note_changes(session: Any, ids: Any, values: Any, before: Any = None) -> None:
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
            key = (number, variant or "")
            sc.film_ids[key] = metadata_id
            sc.changes.setdefault(key, {}).update(changed)
            sc.noted.update(changed)
            if before and before.get(metadata_id):
                sc.before.setdefault(key, {}).update({k: v for k, v in before[metadata_id].items() if k in changed})


async def note_cast_links(session: Any, metadata_ids: Any, *, before: bool) -> None:
    """(fork, Q336) 改演员关联行的函数在改之前、改之后各调一次: 记下这些片名单上每个写法连着哪位演员.

    改前只认第一次 (后面的调用是在改了一半之后), 改后以最后一次为准. 不在范围内、或范围自己写完整记录 (刮削) 时什么也不做.
    """
    from sqlmodel import col, select

    from amane.db.models import Actor, ActorAlias, Metadata, MetadataActor

    from . import runtime
    from .cast_changes import match_key

    sc = _scope.get()
    ids = sorted({int(i) for i in metadata_ids})
    if sc is None or sc.manual_record or not ids:
        return
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        rows = await session.exec(
            select(Metadata.id, Metadata.number, Metadata.variant, Metadata.actors).where(col(Metadata.id).in_(chunk))
        )
        films: dict[int, tuple[str, str, list[str]]] = {}
        for metadata_id, number, variant, actors in rows.all():
            note = sc.cast_notes.get((number, variant or ""))
            if not before or note is None or note.actor_ids_before is None:
                films[metadata_id] = (number, variant or "", list(actors or []))
        if not films:
            continue
        linked: dict[int, list[tuple[int, str]]] = {}
        stmt = (
            select(MetadataActor.metadata_id, Actor.id, Actor.name)
            .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
            .where(col(MetadataActor.metadata_id).in_(list(films)))
        )
        for metadata_id, actor_id, name in (await session.exec(stmt)).all():
            linked.setdefault(metadata_id, []).append((actor_id, name))
        actor_ids = sorted({actor_id for found in linked.values() for actor_id, _name in found})
        aliases: dict[int, list[str]] = {}
        for offset in range(0, len(actor_ids), 500):
            found = await session.exec(
                select(ActorAlias.actor_id, ActorAlias.name).where(
                    col(ActorAlias.actor_id).in_(actor_ids[offset : offset + 500])
                )
            )
            for actor_id, name in found.all():
                aliases.setdefault(actor_id, []).append(name)
        for metadata_id, (number, variant, names) in films.items():
            here = linked.get(metadata_id, [])
            # 展示名优先于别名, 原样写法优先于比对键; 同一档里多位演员都叫它的不认
            tiers: list[dict[str, set[int]]] = [{}, {}, {}, {}]
            for actor_id, shown in here:
                for tier, name in [(0, shown), *((1, alias) for alias in aliases.get(actor_id, []))]:
                    tiers[tier].setdefault(name, set()).add(actor_id)
                    if key := match_key(name):
                        tiers[tier + 2].setdefault(f"key:{key}", set()).add(actor_id)
            spelled: dict[str, int] = {}
            for tier_map in tiers:
                for name, owners in tier_map.items():
                    if len(owners) == 1:
                        spelled.setdefault(name, next(iter(owners)))
            sc.film_ids[(number, variant)] = metadata_id
            if before:
                runtime.annotate_cast(number, variant, actor_ids_before=spelled)
            else:
                runtime.annotate_cast(number, variant, actor_ids=spelled, names=names)


def paired_renames(before: Any, after: Any) -> dict[str, str]:
    """(fork, Q336) 长度相同的两份名单里逐位换掉的写法 (旧 → 新); 长度不同时配不准, 返回空."""
    old, new = list(before or []), list(after or [])
    if len(old) != len(new):
        return {}
    return {b: a for b, a in zip(old, new, strict=True) if b != a and b not in new and a not in old}


async def annotate_cast_films(session: Any, notes: Mapping[int, Mapping[str, Any]]) -> None:
    """(fork, Q336) 仓库函数按影片 id 给演员表改动补原因与引用 (``{metadata_id: annotate_cast 的关键字参数}``); 不在范围内什么也不做.
    仓库层只认得本模块 (``lineage.runtime`` 会绕回仓库层), 所以在这里查番号再转给 ``runtime.annotate_cast``."""
    from sqlmodel import col, select

    from amane.db.models import Metadata

    from . import runtime

    if _scope.get() is None or not notes:
        return
    ids = sorted(notes)
    for start in range(0, len(ids), 500):
        rows = await session.exec(
            select(Metadata.id, Metadata.number, Metadata.variant).where(col(Metadata.id).in_(ids[start : start + 500]))
        )
        for metadata_id, number, variant in rows.all():
            runtime.annotate_cast(number, variant or "", **notes[metadata_id])


async def note_scalar_rewrite(session: Any, column: str, names: Any, new_value: Any, skip_ids: Any = ()) -> None:
    """批量改名 / 去掉一个标量分类 (片商 / 发行商 / 系列) 之前, 逐片记下受影响的片."""
    from sqlmodel import col, select

    from amane.db.models import Metadata

    sc = _scope.get()
    if sc is None:
        return
    rows = await session.exec(
        select(Metadata.number, Metadata.variant, getattr(Metadata, column)).where(
            col(getattr(Metadata, column)).in_(list(names)), col(Metadata.id).not_in(list(skip_ids))
        )
    )
    for number, variant, old_value in rows.all():
        key = (number, variant or "")
        sc.changes.setdefault(key, {})[column] = new_value
        sc.before.setdefault(key, {}).setdefault(column, old_value)
    sc.noted.add(column)


def note_source(number: str, variant: str, field_name: str, **info: Any) -> None:
    """入口自己知道一个字段的值来自哪里 (用户换源等): 范围结束时这个字段的记录按它写 (``origin`` / ``source_key`` / ``payload_sha256`` / ``steps``)."""
    sc = _scope.get()
    if sc is not None:
        sc.overrides.setdefault((number, variant or ""), {})[field_name] = info


def set_decided_by(name: str) -> None:
    """入口在范围内才知道是谁定的 (手改 = ``user``): 改当前范围的 ``decided_by``."""
    sc = _scope.get()
    if sc is not None and sc.decided_by == "system":
        sc.decided_by = name
