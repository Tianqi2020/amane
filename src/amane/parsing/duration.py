"""片长核对的纯判定: 把一部影片的文件按「一份副本」分组, 分组内时长相加后对照标称片长.

不碰数据库与磁盘; 持久化与审核记录见 ``db/repos/identity_reviews.py``, 触发时机见 ``handlers/duration_review.py``.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .file_info import detect_cd

__all__ = ["CopyFile", "DurationMismatch", "copy_groups", "judge_duration_group"]


@dataclass(frozen=True)
class CopyFile:
    """分组需要的文件事实."""

    id: int
    library_id: int
    path: str
    duration: float | None


def copy_groups(files: Sequence[CopyFile]) -> list[list[CopyFile]]:
    """按「一份副本」分组: 文件名没有 cd 编号的各算一份; 带 cd 编号的按 (库, 父目录) 合成一份 (多段 CD).

    同一影片的普通 / 无码 / 破解 / 流出、保留两份、跨库的多份副本因此不会相加. 组按最小文件 id 排序, 组内按 id 排序.
    """
    singles: list[list[CopyFile]] = []
    parted: dict[tuple[int, str], list[CopyFile]] = {}
    for file in sorted(files, key=lambda f: f.id):
        if detect_cd(Path(file.path).name) is None:
            singles.append([file])
        else:
            parted.setdefault((file.library_id, str(Path(file.path).parent)), []).append(file)
    return sorted([*singles, *parted.values()], key=lambda group: group[0].id)


@dataclass(frozen=True)
class DurationMismatch:
    """实际片长与标称片长相差超出容差."""

    runtime_minutes: int
    total_seconds: float
    precise: bool
    """两个容差都为 0 时按一位小数显示实际分钟数, 否则取整."""

    @property
    def actual_minutes(self) -> int | float:
        minutes = self.total_seconds / 60
        return round(minutes, 1) if self.precise else round(minutes)

    @property
    def reason(self) -> str:
        actual = f"{self.actual_minutes:.1f}" if self.precise else str(self.actual_minutes)
        return f"片长不符：标称 {self.runtime_minutes} 分 / 实际 {actual} 分"


def judge_duration_group(
    runtime_minutes: int | None, durations: Sequence[float | None], *, percent: float, minutes: float
) -> DurationMismatch | None:
    """一份副本的判定; ``None`` 表示相符或不判.

    容差 ``max(标称 × percent / 100, minutes)``; 差值大于容差才判 (恰好等于算相符), 偏长偏短同样判.
    标称缺失 / 为 0、没有文件、任一文件时长缺失都不判 (多段缺一段凑不出总长).
    """
    if runtime_minutes is None or runtime_minutes <= 0 or not durations:
        return None
    seconds = 0.0
    for duration in durations:
        if duration is None or duration <= 0:
            return None
        seconds += duration
    expected = runtime_minutes * 60.0
    tolerance = max(expected * percent / 100, minutes * 60.0)
    if abs(seconds - expected) <= tolerance:
        return None
    return DurationMismatch(
        runtime_minutes=runtime_minutes, total_seconds=seconds, precise=percent == 0 and minutes == 0
    )
