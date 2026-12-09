"""片长核对: 一份副本 (多段 CD 合计) 的实际时长对照标称片长 (``Metadata.runtime``), 超出容差的进身份审核.

判定口径在 ``parsing/duration.py``, 写审核记录在 ``Repository.sync_duration_review`` (判定与写入同一写事务);
这里负责批量触发与「撤掉后补排整理」.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from ..config import VideoInfoConfig
from ..db.models import MediaFileStatus, TaskStatus, TaskType
from ..db.repo_types import DurationFacts
from ..parsing import copy_groups, judge_duration_group
from .models import OrganizePayload

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["DurationCheckSummary", "check_durations", "enqueue_organize_for_files", "recheck_after_removal"]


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
    """给被放行 (片长不符撤掉或确认) 的文件补排整理.

    只补「已刮削 (``SCRAPED``) 且所在库开了自动整理」的文件: 库里没有「已整理」标志, 整理完的文件状态不变, 所以多排一次也无害
    (整理对已在去向上的文件是空操作). 已有排队中整理任务的文件不再排, 同库合成一个任务; 返回任务 id.
    """
    skip = set(exclude)
    wanted = [i for i in dict.fromkeys(media_ids) if i not in skip]
    if not wanted:
        return []
    queued: set[int] = set()
    for task in await repo.list_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.ORGANIZE], limit=10_000):
        ids = task.payload.get("media_file_ids")
        if isinstance(ids, list):
            queued.update(i for i in ids if isinstance(i, int))
    by_library: dict[int, list[int]] = {}
    for media in await repo.list_media_files(ids=[i for i in wanted if i not in queued], limit=None):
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

    先用只读素材筛一遍 (相符且没有待确认记录、或不符但已人工确认且数字没变的影片不开写事务), 真正的判定在
    ``sync_duration_review`` 的写事务里重做. 每部影片判完就立刻为撤掉了待审的副本里还没整理的文件补排整理 (``organize`` 为真时),
    不等整批跑完; ``exclude_organize`` 里的文件除外 (刮削自己已经为刮到的那个文件排了整理后继).
    补排整理不在 ``sync_duration_review`` 的事务里: 任务入队有自己的事务, 补排漏了也只是这批文件等下一次整理 (没有信息丢失).
    """
    facts = await repo.duration_facts(metadata_ids)
    pending = await repo.pending_duration_metadata_ids()
    confirmed = await repo.confirmed_duration_snapshots()
    summary = DurationCheckSummary()
    for metadata_id, fact in facts.items():
        summary.checked += 1
        if metadata_id not in pending and not _needs_sync(fact, config, metadata_id, confirmed):
            continue
        synced = await repo.sync_duration_review(
            metadata_id,
            tolerance_percent=config.duration_tolerance_percent,
            tolerance_minutes=config.duration_tolerance_minutes,
        )
        summary.created += synced.created
        summary.refreshed += synced.refreshed
        summary.cleared_files.extend(synced.cleared_files)
        if organize and synced.cleared_files:
            summary.organize_tasks.extend(
                await enqueue_organize_for_files(repo, synced.cleared_files, exclude=exclude_organize)
            )
    # 没有素材的影片 (已没有文件 / 文件都不再挂它): 若还留着挂在它们名下的待审, 也要撤.
    leftover = pending - set(facts) if metadata_ids is None else pending.intersection(metadata_ids) - set(facts)
    for metadata_id in sorted(leftover):
        synced = await repo.sync_duration_review(
            metadata_id,
            tolerance_percent=config.duration_tolerance_percent,
            tolerance_minutes=config.duration_tolerance_minutes,
        )
        summary.cleared_files.extend(synced.cleared_files)
        if organize and synced.cleared_files:
            summary.organize_tasks.extend(
                await enqueue_organize_for_files(repo, synced.cleared_files, exclude=exclude_organize)
            )
    return summary


def _needs_sync(
    fact: DurationFacts,
    config: VideoInfoConfig,
    metadata_id: int,
    confirmed: dict[int, tuple[int, list[dict[str, Any]]]],
) -> bool:
    """这部影片有没有「不符且还没有同样内容的记录」的副本 (只读预筛, 保守: 拿不准就同步)."""
    for group in copy_groups(fact.files):
        if group.ambiguous:
            continue
        mismatch = judge_duration_group(
            fact.runtime,
            [f.duration for f in group],
            percent=config.duration_tolerance_percent,
            minutes=config.duration_tolerance_minutes,
        )
        if mismatch is None:
            continue
        snapshot = confirmed.get(group[0].id)
        expected = [{"field": "runtime", "nfo": mismatch.runtime_minutes, "online": mismatch.actual_minutes}]
        if snapshot is not None and snapshot == (metadata_id, expected):
            continue  # 人工确认过, 影片和数字都没变
        return True
    return False


async def recheck_after_removal(
    repo: Repository, config: VideoInfoConfig | None, metadata_ids: Collection[int | None]
) -> None:
    """删掉文件行后重判受影响的影片 (副本的组成变了: 剩下的分段重新成组, 挂在被删文件上的审核已随行删除).

    失败只记日志: 下一次扫描 / 启动 / 改设置的重判会补上.
    """
    ids = sorted({i for i in metadata_ids if i is not None})
    if config is None or not ids:
        return
    try:
        await check_durations(repo, config, ids)
    except Exception:
        logger.warning("duration check after file removal failed", metadata_ids=ids, exc_info=True)
