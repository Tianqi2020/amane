"""动作计算 (纯函数): 片库现状 + JavLibrary 账号现状 + 账本 → 要加 / 要撤哪些标记.

目标状态按片库里这部片的处境定 (用户 12-18: 有影片记录就是拥有, 含只有资料与弃置; 看过只按播放状态, 只加不减 -- 别的渠道看过的也会在账号上, 与本项目无关):

- 在库 (含只有资料、弃置): 已拥有; 已播放 (``played``) 的再加上看过了, 没播放的看过了不动 (不加也不撤)
- 删掉 (账本里有、片库里已没有、且有删除归档作正面证据): 由 ``include_deleted`` 决定 -- 真: 只撤「已拥有」(账本里为真时), 看过了不撤; 假: 不动; 未决定 (``None``): 不动, 只报待决定数量
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .codes import fold_key

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping


class StateKind(StrEnum):
    """站点上的三个状态. 同步 (``plan_actions``) 只写前两个; ``WANTED`` (我想要) 只由「加入下载」的单部写入 (``javlibrary_sync.want``) 使用,
    值同 ``gateway.FAVORITE_TYPE`` 里的键 (``subscribed``)."""

    OWNED = "owned"
    WATCHED = "watched"
    WANTED = "subscribed"


class FilmStatus(StrEnum):
    PRESENT = "present"
    DISCARDED = "discarded"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class LibraryFilm:
    number: str
    discarded: bool
    video_code: str | None = None
    """库里已记着的 JavLibrary 站内编号 (来自该站快照的详情页地址); 没有为 ``None``."""
    metadata_id: int | None = None


@dataclass(frozen=True, slots=True)
class Action:
    number: str
    """规范化番号 (``number_key``)."""
    kind: StateKind
    add: bool
    status: FilmStatus
    """这部片在片库里的处境 (动作的原因)."""


@dataclass(frozen=True, slots=True)
class LedgerMarks:
    """账本里记着的、我们最后写入的状态 (``None`` = 从没写过)."""

    owned: bool | None
    watched: bool | None

    def get(self, kind: StateKind) -> bool:
        return bool(self.owned if kind is StateKind.OWNED else self.watched)


@dataclass(frozen=True, slots=True)
class Plan:
    actions: tuple[Action, ...]
    deleted_pending: int
    """已删 (有删除归档)、账号上仍有我们标过的标记, 而 ``include_deleted`` 未决定的片数."""
    deleted_total: int
    """已删 (有删除归档)、账本里还记着标记的片数 (不论账号上现在的标记)."""
    stale_ledger: tuple[str, ...] = ()
    """片库里已没有、账号上也没有这两个标记的账本行: 没有可撤的东西, 计算时清掉."""


def target_state(
    status: FilmStatus, include_deleted: bool | None, *, played: bool = False
) -> tuple[bool, bool | None] | None:
    """``(已拥有, 看过了)`` 的目标; 看过了为 ``None`` 表示不动 (只加不减); 整体 ``None`` 表示不动."""
    match status:
        case FilmStatus.PRESENT | FilmStatus.DISCARDED:
            return True, (True if played else None)
        case FilmStatus.DELETED:
            return (False, None) if include_deleted else None


def plan_actions(
    library: Mapping[str, LibraryFilm],
    ledger: Mapping[str, LedgerMarks],
    jl_owned: Collection[str],
    jl_watched: Collection[str],
    include_deleted: bool | None,
    deleted_evidence: Collection[str] = (),
    played: Collection[str] = (),
) -> Plan:
    """键 (``library`` 与 ``ledger`` 的键、``jl_*`` 与 ``deleted_evidence`` 的元素) 比对时都按 ``fold_key`` 折叠, 与 ``is_same_number`` 口径一致.
    动作按番号、状态排序, 结果稳定. 账号上有而片库与账本都没有的片不管 (用户自己标的, 不是我们写的).

    「删掉」要有正面证据 (``deleted_evidence``: 删除影片时留下的归档里的番号); 账本里有、片库里没有、却没有删除归档的
    (比如合并走了、或归档没写) 不算删除. 删掉的片只撤**账本里记着为真**的那一项 (没写过的项目不动).
    """
    owned_keys = {fold_key(k) for k in jl_owned}
    watched_keys = {fold_key(k) for k in jl_watched}
    in_library = {fold_key(k) for k in library}
    played_keys = {fold_key(k) for k in played}
    evidence = {fold_key(k) for k in deleted_evidence}
    actions: list[Action] = []
    pending = 0
    total = 0
    stale: list[str] = []
    for key in sorted(library):
        status = FilmStatus.DISCARDED if library[key].discarded else FilmStatus.PRESENT
        folded = fold_key(key)
        _diff(
            actions,
            key,
            status,
            include_deleted,
            folded in owned_keys,
            folded in watched_keys,
            None,
            folded in played_keys,
        )
    for key in sorted(ledger):
        folded = fold_key(key)
        if folded in in_library:
            continue
        on_owned, on_watched = folded in owned_keys, folded in watched_keys
        if not on_owned and not on_watched:
            stale.append(key)
            continue
        marks = ledger[key]
        if folded not in evidence or not marks.owned:
            continue
        total += 1
        if include_deleted is None and marks.owned and on_owned:
            pending += 1
        _diff(actions, key, FilmStatus.DELETED, include_deleted, on_owned, on_watched, marks)
    return Plan(actions=tuple(actions), deleted_pending=pending, deleted_total=total, stale_ledger=tuple(stale))


def _diff(
    out: list[Action],
    key: str,
    status: FilmStatus,
    include_deleted: bool | None,
    on_owned: bool,
    on_watched: bool,
    marks: LedgerMarks | None,
    played: bool = False,
) -> None:
    target = target_state(status, include_deleted, played=played)
    if target is None:
        return
    want_owned, want_watched = target
    if want_owned != on_owned and (marks is None or marks.get(StateKind.OWNED)):
        out.append(Action(key, StateKind.OWNED, want_owned, status))
    if want_watched is not None and want_watched != on_watched and (marks is None or marks.get(StateKind.WATCHED)):
        out.append(Action(key, StateKind.WATCHED, want_watched, status))
