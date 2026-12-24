"""片长核对: 一份副本 (多段 CD 合计) 的实际时长对照标称片长 (``Metadata.runtime``), 超出容差的进身份审核.

判定口径在 ``parsing/duration.py``, 写审核记录在 ``Repository.sync_duration_review`` (判定与写入同一写事务);
这里负责批量触发与「撤掉后补排整理」.
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures
from ..config import VideoInfoConfig
from ..db.models import MediaFileStatus, TaskStatus, TaskType
from ..db.repo_types import DurationFacts, RemovedMediaFiles
from ..parsing import copy_groups, judge_duration_group
from . import release_retry  # (fork) 补排没排上的记下来再排
from .identity import identity_gate
from .models import OrganizePayload

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = [
    "DurationCheckSummary",
    "check_durations",
    "enqueue_organize_for_files",
    "recheck_after_removal",
    "release_completed_copy",
    "restore_held_organize",
    "retry_released",
]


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
    repo: Repository,
    media_ids: Collection[int],
    *,
    exclude: Collection[int] = (),
    group_id: int | None = None,
) -> list[int]:
    """给被放行 (片长不符撤掉或确认、多段副本凑齐) 的文件补排整理.

    只补「已刮削 (``SCRAPED``) 且所在库开了自动整理」的文件. 排出的是自动整理 (``skip_organized=True``): 已按当前刮削结果整理过的
    文件在执行时跳过 (``organized_media_file_ids``), 所以对已整理的文件多排一次也无害. 提交走统一入口
    ``Repository.enqueue_organize`` (Q07): 已在同选项排队整理里的文件复用那条任务、不重复排, 同库合成一个任务; 返回任务 id
    (含复用的既有任务). ``group_id`` 缺省按 ``create_task`` 的规则归组 (任务内继承当前任务的组).
    测试模式撤回在排队或运行时一律不补排 (否则刚挪回的文件会被整理走), 记日志; 撤回做完后由用户或下次刮削再触发.
    """
    skip = set(exclude)
    wanted = [i for i in dict.fromkeys(media_ids) if i not in skip]
    if not wanted:
        return []
    if await _undo_pending(repo):
        logger.info("organize after duration release skipped: test mode undo pending", media_file_ids=wanted)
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
        for task, _reused in await repo.enqueue_organize(
            OrganizePayload(library_id=library_id, media_file_ids=sorted(ids), skip_organized=True),
            priority=-1,
            group_id=group_id,
        ):
            if task.id is not None:
                task_ids.append(task.id)
    return task_ids


async def _undo_pending(repo: Repository) -> bool:
    return bool(
        await repo.list_tasks(
            statuses=(TaskStatus.QUEUED, TaskStatus.RUNNING), task_types=(TaskType.TEST_MODE_UNDO,), limit=1
        )
    )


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
    补排整理不在 ``sync_duration_review`` 的事务里: 失败时把文件记下来 (``release_retry``, 随数据目录存盘) 并进告警栏,
    稍后、下次核对和下次启动再排, 不中断其余影片的核对.
    """
    if organize:
        await retry_released(repo)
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
            summary.organize_tasks.extend(await _enqueue_released(repo, synced.cleared_files, exclude_organize))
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
            summary.organize_tasks.extend(await _enqueue_released(repo, synced.cleared_files, exclude_organize))
    return summary


async def _enqueue_released(repo: Repository, media_ids: list[int], exclude: Collection[int]) -> list[int]:
    try:
        task_ids = await enqueue_organize_for_files(repo, media_ids, exclude=exclude)
        await _tell_switched_off(repo, [i for i in media_ids if i not in set(exclude)])
        return task_ids
    except Exception as exc:
        # 审核已撤, 之后的核对不会再为它补排: 记下来稍后再排.
        logger.error("organize after duration review withdrawn failed", media_file_ids=media_ids, exc_info=True)
        release_retry.remember(i for i in media_ids if i not in set(exclude))
        release_retry.report(exc)
        release_retry.schedule(lambda: retry_released(repo))
        return []


async def _tell_switched_off(repo: Repository, media_ids: list[int]) -> None:
    """(fork) 补排只排开了自动整理的库; 其余的告诉用户自己整理."""
    left: list[int] = []
    for media in await repo.list_media_files(ids=media_ids, limit=None) if media_ids else []:
        library = await repo.get_library(media.library_id)
        if media.id is not None and library is not None and not library.auto_organize:
            left.append(media.id)
    await _tell_left_to_user(repo, left)


async def retry_released(repo: Repository) -> list[int]:
    """(fork) 再排一次上回没排上的补排整理; 排上 (或已不需要排) 的从清单里去掉."""
    ids = release_retry.pending()
    if not ids:
        return []
    try:
        if await _undo_pending(repo):
            return []
        task_ids = await enqueue_organize_for_files(repo, ids)
        await _tell_switched_off(repo, ids)
    except Exception as exc:
        logger.warning("organize after duration release retry failed", media_file_ids=ids, exc_info=True)
        release_retry.report(exc)
        return []
    release_retry.forget(ids)
    return task_ids


async def restore_held_organize(repo: Repository) -> int:
    """(fork) 启动时补存量: 当初整理被待审挡下、现在待审已撤的文件, 只进告警栏, 返回个数.

    整理只由用户本人发起 (D-01 / R-52): 这里不排任何整理任务.
    """
    passed: list[int] = []
    for media, _payload in await repo.organize_held_by_identity():
        if media.id is None or media.status is not MediaFileStatus.SCRAPED:
            continue
        if await identity_gate(repo, media) is None:
            passed.append(media.id)
    await _tell_left_to_user(repo, passed)
    return len(passed)


_left_to_user: set[int] = set()
"""(fork) 本次运行里撤了待审、要用户自己去整理的文件 (告警里的个数与番号按它重算)."""
_LISTED = 10


async def _tell_left_to_user(repo: Repository, media_ids: Collection[int]) -> None:
    """(fork) 把这些文件记进「等你整理」告警; 已经整理过的不算."""
    _left_to_user.update(media_ids)
    if not _left_to_user:
        return
    found = await repo.list_media_files(ids=sorted(_left_to_user), limit=None)
    done = await repo.organized_media_file_ids(found)
    files = [m for m in found if m.id is not None and m.id not in done and m.status is MediaFileStatus.SCRAPED]
    _left_to_user.intersection_update(m.id for m in files if m.id is not None)
    if not files:
        failures.ok("organize_left_to_user")
        return
    numbers = list(dict.fromkeys(m.number or Path(m.path).stem for m in files))
    more = " 等" if len(numbers) > _LISTED else ""
    failures.note(
        "organize_left_to_user",
        f"有 {len(files)} 个文件通过了待审, 还没整理",
        f"番号: {', '.join(numbers[:_LISTED])}{more}",
        threshold=1,
        hint="软件不会自己整理; 要整理请到「媒体库」页对这些库点「整理落盘」",
    )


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
    repo: Repository,
    config: VideoInfoConfig | None,
    removed: RemovedMediaFiles | Iterable[RemovedMediaFiles | int | None],
) -> bool:
    """删掉文件行后重判受影响的影片: 所有删 ``media_files`` 行的路径都要调它 (``tests/handlers/test_duration_removal_paths.py`` 逐处核对).

    外键开着时挂在被删文件上的片长审核随行级联删除; 同一份副本剩下的分段若不重判, 门卡就会放行. 重判让剩下的分段
    重新成组再判一次 (仍不符就在剩下的第一个文件上新建待审). ``removed`` 是删除方法返回的 ``RemovedMediaFiles``
    (可多个) 或影片 id. 返回是否核对成功 (没有要核对的也算成功); 失败只记日志, 下一次扫描 / 启动 / 改设置的重判会补上,
    需要在失败时收紧的调用方 (整理) 自己看返回值.
    """
    ids: set[int] = set()
    items: Iterable[RemovedMediaFiles | int | None] = [removed] if isinstance(removed, RemovedMediaFiles) else removed
    for item in items:
        if isinstance(item, RemovedMediaFiles):
            ids.update(item.metadata_ids)
        elif item is not None:
            ids.add(item)
    if config is None or not ids:
        return True
    try:
        await check_durations(repo, config, sorted(ids))
    except Exception:
        logger.warning("duration check after file removal failed", metadata_ids=sorted(ids), exc_info=True)
        return False
    return True


async def release_completed_copy(repo: Repository, media_file_id: int) -> list[int]:
    """多段副本的最后一段刮完、核对没挂上待审时, 为这份副本的其余分段补排整理.

    凑齐之前, 自动整理把先刮完的分段暂缓 (门卡 ``segments_pending``, 不建审核), 不补排它们就一直停在原处. 只对多段副本做:
    没凑齐 (同目录还有没挂上影片的同组分段)、分集号对不上、或已有待确认的片长审核时不排. 刮到的这一段自己由刮削的整理后继负责,
    不在这里排. 已整理过的分段在执行时跳过 (``skip_organized``). 返回补排的任务 id.
    """
    members = await repo.duration_group_files(media_file_id)
    others = [i for i in members if i != media_file_id]
    if not others or await repo.duration_segments_pending(media_file_id):
        return []
    if await repo.get_pending_duration_review_for_file(media_file_id) is not None:
        return []
    return await enqueue_organize_for_files(repo, others)
