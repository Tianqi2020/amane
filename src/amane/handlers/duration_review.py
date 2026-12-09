"""片长核对: 影片所有文件的实际时长之和对照标称片长 (``Metadata.runtime``), 超出容差的进身份审核.

标称或任一文件的实际时长缺失时不判 (多段影片缺一段就凑不出总长, 硬判会误报). 容差取
``max(标称 × 比例, 绝对分钟)``, 两个数都是设置项 (``video_info``); 差在容差之内 (含恰好等于) 算相符.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..config import VideoInfoConfig
from ..db.repo_types import DurationMismatch, DurationSync

if TYPE_CHECKING:
    from ..db.repository import Repository

__all__ = ["DurationCheckSummary", "check_durations", "judge_duration"]


def judge_duration(
    runtime_minutes: int | None, durations: Sequence[float | None], config: VideoInfoConfig
) -> DurationMismatch | None:
    """``None`` 表示相符或不判; 否则给出需要进审核的数字."""
    if runtime_minutes is None or runtime_minutes <= 0 or not durations:
        return None
    seconds = 0.0
    for duration in durations:
        if duration is None or duration <= 0:
            return None
        seconds += duration
    expected = runtime_minutes * 60.0
    tolerance = max(expected * config.duration_tolerance_percent / 100, config.duration_tolerance_minutes * 60.0)
    if abs(seconds - expected) <= tolerance:
        return None
    return DurationMismatch(runtime_minutes=runtime_minutes, actual_minutes=round(seconds / 60), total_seconds=seconds)


@dataclass
class DurationCheckSummary:
    checked: int = 0
    created: int = 0
    refreshed: int = 0
    cleared: int = 0

    @property
    def changed(self) -> int:
        return self.created + self.refreshed + self.cleared


async def check_durations(
    repo: Repository, config: VideoInfoConfig, metadata_ids: Sequence[int] | None = None
) -> DurationCheckSummary:
    """核对指定影片 (None 为全库) 并更新审核记录; 只用库里已存的文件时长与标称片长, 不碰磁盘、不联网.

    相符且没有待确认记录的影片不写库.
    """
    facts = await repo.duration_facts(metadata_ids)
    pending = await repo.pending_duration_metadata_ids()
    summary = DurationCheckSummary()
    for metadata_id, fact in facts.items():
        mismatch = judge_duration(fact.runtime, [d for _, d in fact.files], config)
        summary.checked += 1
        if mismatch is None and metadata_id not in pending:
            continue
        match await repo.sync_duration_review(metadata_id, mismatch):
            case DurationSync.CREATED:
                summary.created += 1
            case DurationSync.REFRESHED:
                summary.refreshed += 1
            case DurationSync.CLEARED:
                summary.cleared += 1
            case DurationSync.UNCHANGED:
                pass
    return summary
