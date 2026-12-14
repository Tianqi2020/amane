"""动作计算 (纯函数): 片库现状 + JavLibrary 账号现状 + 账本 → 要加 / 要撤哪些标记.

目标状态按片库里这部片的处境定:

- 在库: 已拥有 + 看过了
- 弃置 (``Metadata.discarded_at`` 有值): 只已拥有, 撤掉看过了
- 删掉 (账本里有、片库里已没有): 由 ``include_deleted`` 决定 -- 真: 撤掉已拥有与看过了; 假: 不动; 未决定 (``None``): 不动, 只报待决定数量
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping


class StateKind(StrEnum):
    """本功能会写的两个状态 (「我想要」只读不写)."""

    OWNED = "owned"
    WATCHED = "watched"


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
class Plan:
    actions: tuple[Action, ...]
    deleted_pending: int
    """片库里已删、账号上仍有我们标过的标记, 且 ``include_deleted`` 未决定的片数."""
    deleted_total: int
    """账本里有、片库里已没有的片数 (不论账号上现在的标记)."""


def target_state(status: FilmStatus, include_deleted: bool | None) -> tuple[bool, bool] | None:
    """``(已拥有, 看过了)`` 的目标; ``None`` 表示不动."""
    match status:
        case FilmStatus.PRESENT:
            return True, True
        case FilmStatus.DISCARDED:
            return True, False
        case FilmStatus.DELETED:
            return (False, False) if include_deleted else None


def plan_actions(
    library: Mapping[str, LibraryFilm],
    ledger_numbers: Iterable[str],
    jl_owned: Collection[str],
    jl_watched: Collection[str],
    include_deleted: bool | None,
) -> Plan:
    """所有键 (``library`` 的键、``ledger_numbers``、``jl_*`` 的元素) 都须是 ``number_key`` 规范化后的. 动作按番号、状态排序, 结果稳定.

    账号上有而片库与账本都没有的片不管 (用户自己标的, 不是我们写的).
    """
    actions: list[Action] = []
    deleted = sorted(set(ledger_numbers) - library.keys())
    pending = 0
    for key in sorted(library):
        status = FilmStatus.DISCARDED if library[key].discarded else FilmStatus.PRESENT
        _diff(actions, key, status, include_deleted, key in jl_owned, key in jl_watched)
    for key in deleted:
        on_owned, on_watched = key in jl_owned, key in jl_watched
        if include_deleted is None and (on_owned or on_watched):
            pending += 1
        _diff(actions, key, FilmStatus.DELETED, include_deleted, on_owned, on_watched)
    return Plan(actions=tuple(actions), deleted_pending=pending, deleted_total=len(deleted))


def _diff(
    out: list[Action], key: str, status: FilmStatus, include_deleted: bool | None, on_owned: bool, on_watched: bool
) -> None:
    target = target_state(status, include_deleted)
    if target is None:
        return
    want_owned, want_watched = target
    if want_owned != on_owned:
        out.append(Action(key, StateKind.OWNED, want_owned, status))
    if want_watched != on_watched:
        out.append(Action(key, StateKind.WATCHED, want_watched, status))
