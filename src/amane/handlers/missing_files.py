"""(fork) 按「磁盘上没有」删 ``media_files`` 行之前的判定, 供监控、扫描、清理与整理共用.

读不到的一律不删. 确认不在、但一次消失的数量异常时也不删: 库根可达并不说明下层挂载、共享权限正常,
而误删一行会丢掉刮削关联与人工标记, 多留一行只是一条过期记录.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..db.models import Library, MediaFile
from ..library.presence import RootState, confirm_missing

SMALL_REMOVAL = 5
"""不超过这么多行不算异常: 一部影片连同它的分段一起删掉也在此内."""
MASS_REMOVAL_RATIO = 0.1
MASS_REMOVAL_CAP = 50
"""大库按比例算出的上限过宽 (万级的库是上千行), 封顶."""


class HoldReason(StrEnum):
    UNREACHABLE = "unreachable"
    EMPTY_ROOT = "empty_root"
    MASS = "mass"


@dataclass(frozen=True, slots=True)
class MissingVerdict:
    removable: list[MediaFile]
    present: list[MediaFile]
    held: list[MediaFile]
    reason: HoldReason | None
    """``held`` 非空时的原因; 多种并存时取 ``unreachable``."""


def removal_limit(total: int) -> int:
    """登记了 ``total`` 行的库一次最多自动删几行."""
    return min(MASS_REMOVAL_CAP, max(SMALL_REMOVAL, math.ceil(total * MASS_REMOVAL_RATIO)))


async def judge_missing(
    library: Library | None,
    candidates: Sequence[MediaFile],
    *,
    total: int,
    recently_removed: int = 0,
    requested_by_user: bool = False,
) -> MissingVerdict:
    """逐条核对 ``candidates`` 是否真的不在磁盘上.

    ``total`` 是该库登记的行数, ``recently_removed`` 是近期已自动删掉的行数 (分批到达的删除合并计算).
    ``requested_by_user`` 为用户点名要移除失效记录: 不限数量, 可达性与空库根的核对照旧.
    """
    by_root: dict[str, dict[int, MediaFile]] = {}
    for index, media in enumerate(candidates):
        root = library.root_of(media.path) if library is not None else None
        # 不在任何库文件夹下的行 (库路径改过) 退回盘符 / 共享根.
        by_root.setdefault(root or Path(media.path).anchor, {})[index] = media

    present: list[MediaFile] = []
    absent: list[MediaFile] = []
    held: list[MediaFile] = []
    reason: HoldReason | None = None
    for root, rows in by_root.items():
        report = await confirm_missing({index: media.path for index, media in rows.items()}, root)
        present.extend(rows[index] for index in report.present)
        gone = [rows[index] for index in report.absent]
        if report.unknown:
            held.extend(rows[index] for index in report.unknown)
            reason = HoldReason.UNREACHABLE
        if report.root is RootState.EMPTY and len(gone) > SMALL_REMOVAL:
            held.extend(gone)
            reason = reason or HoldReason.EMPTY_ROOT
        else:
            absent.extend(gone)
    if absent and not requested_by_user and len(absent) + recently_removed > removal_limit(total):
        held.extend(absent)
        reason = reason or HoldReason.MASS
        absent = []
    return MissingVerdict(removable=absent, present=present, held=held, reason=reason)
