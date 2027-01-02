"""云端快照与本地三种状态的差异 (纯函数) 与每类可选的动作. 规则见 docs/dev/javlibrary-sync.md.

番号一律按 ``fold_key`` 比对.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from .plan import StateKind

if TYPE_CHECKING:
    from collections.abc import Mapping


class DiffCategory(StrEnum):
    OWNED_LOCAL_ONLY = "owned_local_only"
    OWNED_CLOUD_ONLY = "owned_cloud_only"
    WATCHED_LOCAL_ONLY = "watched_local_only"
    WATCHED_CLOUD_ONLY = "watched_cloud_only"
    WANTED_CLOUD_ONLY = "wanted_cloud_only"
    WANTED_LOCAL_ONLY = "wanted_local_only"
    WANTED_CLOUD_OWNED = "wanted_cloud_owned"


class DiffAction(StrEnum):
    TO_CLOUD = "to_cloud"
    """本地同步到云端."""
    TO_LOCAL = "to_local"
    """云端同步到本地."""
    WANT = "want"
    """只用于 ``owned_cloud_only``: 加进本地想要并预先刮削, 账号上的「已拥有」不动."""
    IGNORE = "ignore"
    """忽略 (跳过): 以后这部这一类不再列出, 直到在历史里清除."""


ALLOWED: Mapping[DiffCategory, frozenset[DiffAction]] = {
    DiffCategory.OWNED_LOCAL_ONLY: frozenset({DiffAction.TO_CLOUD, DiffAction.IGNORE}),
    DiffCategory.OWNED_CLOUD_ONLY: frozenset({DiffAction.TO_CLOUD, DiffAction.WANT, DiffAction.IGNORE}),
    # (fork, Q542) 「云端→本地」只清 JavLibrary 来源的看过; 有 Emby 来源的行不给 (见 ``review.actions_for``)
    DiffCategory.WATCHED_LOCAL_ONLY: frozenset({DiffAction.TO_CLOUD, DiffAction.TO_LOCAL, DiffAction.IGNORE}),
    DiffCategory.WATCHED_CLOUD_ONLY: frozenset({DiffAction.TO_LOCAL, DiffAction.TO_CLOUD, DiffAction.IGNORE}),
    DiffCategory.WANTED_CLOUD_ONLY: frozenset({DiffAction.TO_LOCAL, DiffAction.TO_CLOUD, DiffAction.IGNORE}),
    DiffCategory.WANTED_LOCAL_ONLY: frozenset({DiffAction.TO_CLOUD, DiffAction.TO_LOCAL, DiffAction.IGNORE}),
    DiffCategory.WANTED_CLOUD_OWNED: frozenset({DiffAction.TO_CLOUD, DiffAction.IGNORE}),
}

CLOUD_WRITES: Mapping[tuple[DiffCategory, DiffAction], tuple[StateKind, bool]] = {
    (DiffCategory.OWNED_LOCAL_ONLY, DiffAction.TO_CLOUD): (StateKind.OWNED, True),
    (DiffCategory.OWNED_CLOUD_ONLY, DiffAction.TO_CLOUD): (StateKind.OWNED, False),
    (DiffCategory.WATCHED_LOCAL_ONLY, DiffAction.TO_CLOUD): (StateKind.WATCHED, True),
    (DiffCategory.WATCHED_CLOUD_ONLY, DiffAction.TO_CLOUD): (StateKind.WATCHED, False),
    (DiffCategory.WANTED_CLOUD_OWNED, DiffAction.TO_CLOUD): (StateKind.OWNED, True),
}
"""要由同步任务写账号的决定 (想要的加 / 撤走「加入下载」的单部写入, 不在这里)."""

# 进行中请求的 JavLibrary 写入状态: 这些说明账号上的「想要」正在被改, 现在比出来的差异不作数.
_ADDING = frozenset({"pending_add", "writing"})
_REMOVING = frozenset({"pending_remove", "writing"})


@dataclass(frozen=True, slots=True)
class Marks:
    owned: bool = False
    watched: bool = False
    wanted: bool = False


@dataclass(frozen=True, slots=True)
class DiffSubject:
    """一个番号 (折叠后) 的两边现状."""

    number: str
    local: Marks
    cloud: Marks
    request_active: bool = False
    jl_state: str | None = None
    """下载请求行 (不论状态) 的 JavLibrary 写入状态; 没有请求行为 ``None``."""


def categories(subject: DiffSubject) -> list[DiffCategory]:
    local, cloud, jl_state = subject.local, subject.cloud, subject.jl_state
    found: list[DiffCategory] = []
    if local.owned and not cloud.owned:
        found.append(DiffCategory.OWNED_LOCAL_ONLY)
    if cloud.owned and not local.owned:
        found.append(DiffCategory.OWNED_CLOUD_ONLY)
    if local.watched and not cloud.watched:
        found.append(DiffCategory.WATCHED_LOCAL_ONLY)
    if cloud.watched and not local.watched:
        found.append(DiffCategory.WATCHED_CLOUD_ONLY)
    if cloud.wanted and not subject.request_active and jl_state not in _REMOVING:
        found.append(DiffCategory.WANTED_CLOUD_OWNED if local.owned else DiffCategory.WANTED_CLOUD_ONLY)
    # not_on_site: 站上没有这部, 账号永远标不上, 列出来没法对齐, 不算差异 (我们定的). failed 的照列 (可以重试).
    if subject.request_active and not cloud.wanted and jl_state not in _ADDING and jl_state != "not_on_site":
        found.append(DiffCategory.WANTED_LOCAL_ONLY)
    return found
