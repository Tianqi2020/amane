"""进程级的第二层入口: 当前的 ``LineageStore`` 与 ``lineage_write`` 范围结束时的写入."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import structlog

from .. import failures, operator_context
from ..observability import get_task_id
from .cast_changes import (
    ORIGIN_REASONS,
    CastChange,
    CastMember,
    CastNote,
    CastWrite,
    ChangeKind,
    Reason,
    TriggerKind,
    diff_cast,
    match_key,
    render_reason_text,
)
from .guard import Scope, current_scope
from .rows import expand, value_row
from .store import LineageStore, dumps
from .trigger import trigger_for_origin

logger = structlog.get_logger()

_store: LineageStore | None = None


def set_store(store: LineageStore | None) -> None:
    global _store  # noqa: PLW0603 启动时装配一次的记录库, 写库底层拿不到注入
    _store = store


def get_store() -> LineageStore | None:
    return _store


_TRIGGER_BY_REASON: Mapping[str, TriggerKind] = {
    Reason.FACET_DELETE: TriggerKind.MANUAL,
    Reason.RELINK: TriggerKind.RELINK,
}
"""(fork, Q336) ``annotate_cast(reason=)`` 盖掉默认原因时, 触发种类跟着原因走 (同一入口做几种事: 删演员分类走 ``facet_rewrite``)."""


def _cast_note(sc: Scope, number: str, variant: str) -> CastNote:
    merged = CastNote()
    for key in (("*", ""), (number, variant)):
        note = sc.cast_notes.get(key)
        if note is not None:
            merged.reason = note.reason or merged.reason
            merged.refs.update(note.refs)
            merged.renames.update(note.renames)
            merged.actor_ids_before = note.actor_ids_before
            merged.actor_ids = note.actor_ids
            merged.names = note.names
    return merged


def _members(names: Sequence[str], ids: Mapping[str, int] | None, other: Mapping[str, int] | None) -> list[CastMember]:
    """写法 + 那一侧连着的演员. 写法对不上 (别名已经搬走) 而另一侧的那位在这一侧也挂着时, 认作同一位, 免得误记改连接."""
    linked = set(ids.values()) if ids else set()
    out: list[CastMember] = []
    for name in names:
        key = f"key:{match_key(name)}"
        found = ids.get(name, ids.get(key)) if ids else None
        if found is None and other:
            elsewhere = other.get(name, other.get(key))
            found = elsewhere if elsewhere in linked else None
        out.append(CastMember(name, found))
    return out


def _scope_cast(
    sc: Scope, number: str, variant: str, before: Mapping[str, Any], after: Any, decided_by: str
) -> CastWrite:
    """(fork, Q336) ``flush_scope`` 路径的演员表写入上下文: 原因取 ``annotate_cast`` 给的, 否则 ``ORIGIN_REASONS``;
    都没有的记 ``unexplained``, ``signal`` 写 ``origin:<名字>``. 演员 id 不知道, 按写法配对."""
    note = _cast_note(sc, number, variant)
    default = ORIGIN_REASONS.get(sc.origin)
    reason = Reason(note.reason) if note.reason else (default[0] if default else Reason.UNEXPLAINED)
    signal = None if note.reason or default else f"origin:{sc.origin}"
    operator = operator_context.or_current("user")
    trigger = trigger_for_origin(
        sc.origin,
        task_id=get_task_id(),
        operator=None if operator == operator_context.UNKNOWN else operator,
        approval=operator_context.current_approval(),
        refs=note.refs,
    )
    if note.reason is not None and note.reason in _TRIGGER_BY_REASON:
        trigger = replace(trigger, kind=_TRIGGER_BY_REASON[note.reason])
    elif note.refs.get("program"):  # 程序判定经手改的入口写库 (大模型重试旧 NFO 审核)
        trigger = replace(trigger, kind=TriggerKind.OTHER)
    detail = note.refs.get("detail")
    if not detail and note.refs.get("old_name") and note.refs.get("new_name"):
        detail = f"{note.refs['old_name']} → {note.refs['new_name']}"

    def explain(changes: Sequence[CastChange]) -> list[CastChange]:
        out: list[CastChange] = []
        for change in changes:
            why, raw = reason, signal
            # 写法没变、只换了连到谁的, 原因是改连接 (调用方明确给了原因的不改)
            if (
                change.change == ChangeKind.RELINKED
                and change.person == change.person_before
                and not note.reason
                and why in (Reason.ACTOR_RENAME, Reason.MANUAL, Reason.UNEXPLAINED)
            ):
                why, raw = Reason.RELINK, None
            text = render_reason_text(
                why,
                person=change.person,
                person_before=change.person_before or change.person,
                decided_by=decided_by,
                detail=detail or raw,
            )
            out.append(replace(change, reason=why, signal=raw, reason_text=text))
        return out

    old_names = [str(name) for name in before["actors"] or []] if "actors" in before else None
    new_names = [str(name) for name in after or []]
    return CastWrite(
        after=_members(new_names, note.actor_ids, note.actor_ids_before),
        before=None if old_names is None else _members(old_names, note.actor_ids_before, note.actor_ids),
        annotate=explain,
        trigger=trigger,
        renames=note.renames,
        links_known=old_names is not None and note.actor_ids_before is not None and note.actor_ids is not None,
    )


async def _flush_relinked(store: LineageStore, sc: Scope, decided_by: str) -> None:
    """(fork, Q336) 名单写法没变、只改了演员连接的片 (补挂 / 改挂)."""
    for key, note in sc.cast_notes.items():
        if note.names is None or "actors" in sc.changes.get(key, {}):
            continue
        number, variant = key
        cast = _scope_cast(sc, number, variant, {"actors": note.names}, note.names, decided_by)
        if cast.before is None or not diff_cast(cast.before, cast.after, links_known=cast.links_known):
            continue
        await store.record_cast_links(
            number, variant, cast, metadata_id=sc.film_ids.get(key), source=sc.origin, decided_by=decided_by
        )


async def flush_scope(sc: Scope) -> None:
    """把范围里的改动写成第二层记录 (``origin`` 即来源类别). 写失败只记 error, 不影响业务."""
    store = _store
    if store is None:
        return
    decided_by = operator_context.or_current(sc.decided_by)  # (fork)
    try:
        for (number, variant), changed in sc.changes.items():
            before = sc.before.get((number, variant), {})
            override = sc.overrides.get((number, variant), {})
            rows = []
            for name, value in changed.items():
                extra = {"origin": sc.origin, "locked": 0, "task_id": get_task_id(), **override.get(name, {})}
                for index, group, item in expand(name, value):
                    rows.append(
                        value_row(
                            name,
                            index,
                            group,
                            item,
                            before_value=dumps(before[name]) if index == 0 and name in before else None,
                            **extra,
                        )
                    )
            cast = (  # (fork, Q336)
                _scope_cast(sc, number, variant, before, changed["actors"], decided_by) if "actors" in changed else None
            )
            await store.record_changes(
                number,
                variant,
                rows,
                fields=list(changed),
                source=sc.origin,
                decided_by=decided_by,
                note=sc.note,
                cast=cast,
                metadata_id=sc.film_ids.get((number, variant)),
            )
        await _flush_relinked(store, sc, decided_by)  # (fork, Q336)
        if sc.bulk:  # 批量语句改的演员字段没有逐片新值, 不记演员表改动 (自检 ``cast_bulk_unrecorded`` 会列出)
            rows = [
                value_row(name, index, group, item, origin=sc.origin, locked=0, task_id=get_task_id())
                for name, value in sc.bulk.items()
                for index, group, item in expand(name, value)
            ]
            await store.record_changes(
                "*", "", rows, fields=list(sc.bulk), source=sc.origin, decided_by=decided_by, note=sc.note
            )
    except Exception as exc:
        logger.error("lineage record failed", origin=sc.origin, exc_info=True)
        failures.lost("lineage_record", "字段改动记录没写进第二层", exc)  # (fork)


def annotate_cast(
    number: str | None = None,
    variant: str = "",
    *,
    reason: Reason | str | None = None,
    refs: Mapping[str, Any] | None = None,
    renames: Mapping[str, str] | None = None,
    actor_ids_before: Mapping[str, int] | None = None,
    actor_ids: Mapping[str, int] | None = None,
    names: Sequence[str] | None = None,
) -> None:
    """(fork, Q336) ``lineage_entry`` 仓库函数在范围里补上演员表改动的原因与引用 (``actor_corrections.id``、旧名 → 新名、拆分计划编号...),
    ``flush_scope`` 算演员表前后差时用. ``number`` 为 None 时对范围里所有片.
    同一片多次调用: ``reason`` 以后一次给的为准, ``refs`` / ``renames`` 合并; ``actor_ids_before`` 只认第一次 (改动之前),
    ``actor_ids`` / ``names`` 以后一次为准. 不在范围里时什么也不做."""
    sc = current_scope()
    if sc is None:
        return
    key = ("*", "") if number is None else (number, variant or "")
    note = sc.cast_notes.setdefault(key, CastNote())
    if reason is not None:
        note.reason = str(reason)
    note.refs.update(refs or {})
    note.renames.update(renames or {})
    if actor_ids_before is not None and note.actor_ids_before is None:
        note.actor_ids_before = dict(actor_ids_before)
    if actor_ids is not None:
        note.actor_ids = dict(actor_ids)
    if names is not None:
        note.names = list(names)


async def record_cast_changes(changes: Sequence[CastChange]) -> None:
    """(fork, Q336) 范围外的演员表改动 (共演记录状态变化等) 写进 ``cast_changes``: 写失败只记 error, 不挡业务.

    经 ``LineageStore`` 带锁的写法调 ``cast_changes.record_cast_changes``."""
    store = _store
    if store is None or not changes:
        return
    try:
        await store.record_cast_changes(changes)
    except Exception as exc:
        logger.error("lineage cast record failed", exc_info=True)
        failures.lost("lineage_cast", "演员表改动记录没写进第二层", exc, count=len(changes))
