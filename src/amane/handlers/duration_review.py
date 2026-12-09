"""片长核对: 一份副本 (多段 CD 合计) 的实际时长对照标称片长 (``Metadata.runtime``), 超出容差的进身份审核.

判定口径在 ``parsing/duration.py``, 写审核记录在 ``Repository.sync_duration_review`` (判定与写入同一写事务);
这里负责批量触发与「撤掉后补排整理」.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog

from ..config import VideoInfoConfig
from ..db.models import MediaFileStatus, TaskType
from ..parsing import copy_groups, judge_duration_group
from .models import OrganizePayload

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["DurationCheckSummary", "check_durations", "enqueue_organize_for_files"]


@dataclass
class DurationCheckSummary:
    checked: int = 0
    created: int = 0
    refreshed: int = 0
    cleared_files: list[int] = field(default_factory=list)
    """被撤掉的「片长不符」所在副本的全部文件."""
    organize_tasks: list[int] = field(default_factory=list)

    @property
    def cleared(self) -> int:
        return len(self.cleared_files)

    @property
    def changed(self) -> int:
        return self.created + self.refreshed + self.cleared


async def enqueue_organize_for_files(
    repo: Repository, media_ids: Collection[int], *, exclude: Collection[int] = ()
) -> list[int]:
    """给还没整理 (已刮削) 的文件补排整理: 只限所在库开了自动整理的, 同库合成一个任务; 返回任务 id."""
    skip = set(exclude)
    wanted = [i for i in dict.fromkeys(media_ids) if i not in skip]
    if not wanted:
        return []
    by_library: dict[int, list[int]] = {}
    for media in await repo.list_media_files(ids=wanted, limit=None):
        if media.id is not None and media.status is MediaFileStatus.SCRAPED:
            by_library.setdefault(media.library_id, []).append(media.id)
    task_ids: list[int] = []
    for library_id, ids in by_library.items():
        library = await repo.get_library(library_id)
        if library is None or not library.auto_organize:
            continue
        task = await repo.create_task(
            TaskType.ORGANIZE, OrganizePayload(library_id=library_id, media_file_ids=sorted(ids))
        )
        if task.id is not None:
            task_ids.append(task.id)
    return task_ids


async def check_durations(
    repo: Repository,
    config: VideoInfoConfig,
    metadata_ids: Sequence[int] | None = None,
    *,
    organize: bool = True,
    exclude_organize: Collection[int] = (),
) -> DurationCheckSummary:
    """核对指定影片 (None 为全库) 并更新审核记录; 只用库里已存的文件时长与标称片长, 不碰磁盘、不联网.

    先用只读素材筛一遍 (相符且没有待确认记录的影片不开写事务), 真正的判定在 ``sync_duration_review`` 的写事务里重做.
    撤掉了待审的副本 (``cleared_files``) 里还没整理的文件, 在 ``organize`` 为真时补排整理; ``exclude_organize`` 里的文件除外
    (刮削自己已经为刮到的那个文件排了整理).
    """
    facts = await repo.duration_facts(metadata_ids)
    pending = await repo.pending_duration_metadata_ids()
    summary = DurationCheckSummary()
    for metadata_id, fact in facts.items():
        summary.checked += 1
        flagged = any(
            judge_duration_group(
                fact.runtime,
                [f.duration for f in group],
                percent=config.duration_tolerance_percent,
                minutes=config.duration_tolerance_minutes,
            )
            is not None
            for group in copy_groups(fact.files)
        )
        if not flagged and metadata_id not in pending:
            continue
        synced = await repo.sync_duration_review(
            metadata_id,
            tolerance_percent=config.duration_tolerance_percent,
            tolerance_minutes=config.duration_tolerance_minutes,
        )
        summary.created += synced.created
        summary.refreshed += synced.refreshed
        summary.cleared_files.extend(synced.cleared_files)
    if organize and summary.cleared_files:
        summary.organize_tasks = await enqueue_organize_for_files(repo, summary.cleared_files, exclude=exclude_organize)
    return summary
