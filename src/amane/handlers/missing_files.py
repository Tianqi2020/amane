"""(fork) 按「磁盘上没有」删 ``media_files`` 行之前的判定, 供监控、扫描、清理与整理共用.

读不到的一律不删. 确认不在、但一次消失的数量异常时也不删: 库根可达并不说明下层挂载、共享权限正常,
而误删一行会丢掉刮削关联与人工标记, 多留一行只是一条过期记录.
"""

import asyncio
import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..db.models import Library, MediaFile
from ..library.presence import PresenceReport, RootState, confirm_missing

SMALL_REMOVAL = 5
"""不超过这么多行不算异常: 一部影片连同它的分段一起删掉也在此内."""
MASS_REMOVAL_RATIO = 0.1
MASS_REMOVAL_CAP = 50
"""大库按比例算出的上限过宽 (万级的库是上千行), 封顶."""
_CHUNK = 100
"""一次进线程池核对的行数. 线程不能中断, 关停要等它跑完, 整库一次提交会等上几分钟."""


class RemovalBasis(StrEnum):
    """凭什么认为文件被删了; 依据越弱, 越多情形保留."""

    SIGHT = "sight"
    """只凭此刻看不到 (清理任务、整理前清行)."""
    REPORTED = "reported"
    """监控报告过这些路径消失."""
    REQUESTED = "requested"
    """用户点名移除失效记录: 不限数量."""


class HoldReason(StrEnum):
    UNREACHABLE = "unreachable"
    """库文件夹读不到."""
    UNREADABLE = "unreadable"
    """库文件夹可读, 个别路径读不到 (权限、下层挂载)."""
    EMPTY_ROOT = "empty_root"
    MASS = "mass"


@dataclass(frozen=True, slots=True)
class MissingVerdict:
    removable: list[MediaFile]
    present: list[MediaFile]
    held_by: dict[HoldReason, list[MediaFile]]
    """看不到但保留的行, 按原因分; 没有的原因不出现."""

    @property
    def held(self) -> list[MediaFile]:
        return [media for rows in self.held_by.values() for media in rows]

    @property
    def reasons(self) -> list[str]:
        return [reason.value for reason in HoldReason if reason in self.held_by]


def removal_limit(total: int) -> int:
    """登记了 ``total`` 行的库一次最多自动删几行."""
    return min(MASS_REMOVAL_CAP, max(SMALL_REMOVAL, math.ceil(total * MASS_REMOVAL_RATIO)))


async def judge_missing(
    library: Library | None,
    candidates: Sequence[MediaFile],
    *,
    total: int,
    basis: RemovalBasis,
    recently_removed: int = 0,
) -> MissingVerdict:
    """逐条核对 ``candidates`` 是否真的不在磁盘上.

    ``total`` 是该库登记的行数, ``recently_removed`` 是近期已自动删掉的行数 (分批到达的删除合并计算).
    """
    present: list[MediaFile] = []
    absent: list[MediaFile] = []
    held_by: dict[HoldReason, list[MediaFile]] = {}
    for root, rows in (await asyncio.to_thread(_by_root, library, candidates)).items():
        report = await _confirm(rows, root)
        present.extend(candidates[index] for index in report.present)
        if report.unknown:
            reason = HoldReason.UNREACHABLE if report.root is RootState.UNREACHABLE else HoldReason.UNREADABLE
            held_by.setdefault(reason, []).extend(candidates[index] for index in report.unknown)
        gone = [candidates[index] for index in report.absent]
        # 库根变空与挂载掉了无法区分: 一行不删; 只有用户点名移除的少量照删 (fork, Q370: 有报告也不删).
        if (
            gone
            and report.root is RootState.EMPTY
            and (basis is not RemovalBasis.REQUESTED or len(gone) > SMALL_REMOVAL)
        ):
            held_by.setdefault(HoldReason.EMPTY_ROOT, []).extend(gone)
        else:
            absent.extend(gone)
    if absent and basis is not RemovalBasis.REQUESTED and len(absent) + recently_removed > removal_limit(total):
        held_by[HoldReason.MASS] = absent
        absent = []
    return MissingVerdict(removable=absent, present=present, held_by=held_by)


def _by_root(library: Library | None, candidates: Sequence[MediaFile]) -> dict[str, dict[int, str]]:
    """按所在的库文件夹分组, 值为 ``candidates`` 的下标 → 路径. 万级行数要算几百毫秒, 在线程里调用."""
    by_root: dict[str, dict[int, str]] = {}
    for index, media in enumerate(candidates):
        root = library.root_of(media.path) if library is not None else None
        # 不在任何库文件夹下的行 (库路径改过) 退回盘符 / 共享根.
        by_root.setdefault(root or Path(media.path).anchor, {})[index] = media.path
    return by_root


async def _confirm(paths: dict[int, str], root: str) -> PresenceReport[int]:
    """分块核对并合并. 任何一块遇到库根不可达即停, 除已确认存在的以外全部记为 ``unknown``; 任何一块见到空库根即按空算."""
    present: list[int] = []
    absent: list[int] = []
    unknown: list[int] = []
    state = RootState.READABLE
    items = list(paths.items())
    for start in range(0, len(items), _CHUNK):
        part = await confirm_missing(dict(items[start : start + _CHUNK]), root)
        present += part.present
        if part.root is RootState.UNREACHABLE:
            seen = set(present)
            return PresenceReport(RootState.UNREACHABLE, present, [], [key for key in paths if key not in seen])
        absent += part.absent
        unknown += part.unknown
        if part.root is RootState.EMPTY:
            state = RootState.EMPTY
    return PresenceReport(state, present, absent, unknown)
