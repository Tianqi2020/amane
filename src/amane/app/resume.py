"""启动时对上次没做完的任务的处置: 摘要、继续 / 重新开始 / 全部放弃.

「没做完」指仍排队的刮削、整理、演员刮削与刷新 (``RESUME_TYPES``). 三种处置都只动这几类, 且只动
在启动快照里 (``scope``, 启动清扫后排队任务的 id 集合) 的任务: 等待决定期间新提交的不碰.
其余类型 (清理、超分、删除、演员推送等) 一概不动.
所有写库经 Repository, 与手动取消 / 提交同路径 (本模块不碰文件).
"""

from collections.abc import Collection, Sequence
from typing import Literal

import structlog
from pydantic import BaseModel, Field

from ..db import MediaFile, Repository, Task, TaskStatus, TaskType
from ..handlers import CacheKind, OrganizePayload, RefreshPayload, ScrapePayload
from ..scheduler.worker import CANCEL_ERROR

logger = structlog.get_logger()

RESUME_TYPES = (TaskType.SCRAPE, TaskType.ORGANIZE, TaskType.ACTOR_SCRAPE, TaskType.REFRESH)
RESTART_CACHE = {CacheKind.trans}
"""重新开始时的缓存: 不复用元数据快照 (网页缓存), 译文缓存保留."""
LATE_PRIORITY = -1
"""原样重提的整理尽量排在重刮之后 (与自动整理同优先级; 优先级只是倾向, 不保证先后)."""

ResumeAction = Literal["continue", "restart", "discard"]


class ResumeSummary(BaseModel):
    """上次没做完的任务数; 全 0 即没有待决定的事."""

    scrape: int = 0
    organize: int = 0
    actor_scrape: int = 0
    refresh: int = 0
    root_task_ids: list[int] = Field(default_factory=list, description="涉及的根任务 id (升序)")

    @property
    def total(self) -> int:
        return self.scrape + self.organize + self.actor_scrape + self.refresh


class ResumeOutcome(BaseModel):
    action: ResumeAction
    cancelled: int = 0
    resubmitted_scrapes: int = 0
    resubmitted_refreshes: int = 0
    resubmitted_organizes: int = 0
    """无法改成重刮的整理 (审核页 / 手动提交、按目录或整库范围) 原样重提的条数."""
    kept_organized: int = 0
    """已整理落盘而没有重刮的影片数."""
    cleared_field_reviews: int = 0
    """重刮范围内清掉的字段审核 (待审与大模型判定的; 人工的保留)."""
    cleared_identity_reviews: int = 0
    """重刮范围内清掉的身份待审 (清掉即解除暂扣; 已处理的保留)."""


async def snapshot_unfinished(repo: Repository) -> frozenset[int]:
    """启动清扫后排队的刮削 / 整理 / 演员刮削 / 刷新的 id 集合: 待决定的恢复只处理它们 (按集合而非 id 上限, id 可能被复用)."""
    queued = await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=RESUME_TYPES)
    return frozenset(task.id for task in queued if task.id is not None)


async def _queued_in_scope(repo: Repository, scope: Collection[int]) -> list[Task]:
    queued = await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=RESUME_TYPES)
    queued = [task for task in queued if task.id in scope]
    queued.sort(key=lambda task: task.id or 0)
    return queued


async def summarize_unfinished(repo: Repository, scope: Collection[int]) -> ResumeSummary:
    queued = await _queued_in_scope(repo, scope)
    by_type = {task_type: sum(task.type is task_type for task in queued) for task_type in RESUME_TYPES}
    roots = sorted({root for task in queued if (root := task.root_task_id or task.id) is not None})
    return ResumeSummary(
        scrape=by_type[TaskType.SCRAPE],
        organize=by_type[TaskType.ORGANIZE],
        actor_scrape=by_type[TaskType.ACTOR_SCRAPE],
        refresh=by_type[TaskType.REFRESH],
        root_task_ids=roots,
    )


async def _cancel(repo: Repository, tasks: Sequence[Task]) -> int:
    ids = [task.id for task in tasks if task.id is not None]
    return await repo.fail_queued_tasks(error=CANCEL_ERROR, task_ids=ids)


async def discard_all(repo: Repository, scope: Collection[int]) -> ResumeOutcome:
    """取消启动快照内排队的刮削 / 整理 / 演员刮削 / 刷新; 其余类型不动."""
    cancelled = await _cancel(repo, await _queued_in_scope(repo, scope))
    logger.info("resume discard", cancelled=cancelled)
    return ResumeOutcome(action="discard", cancelled=cancelled)


def _refresh_covers(refresh: RefreshPayload, media: MediaFile) -> bool:
    """这条刷新会为该文件当前状态再派生刮削. 与 ``handlers/refresh.py`` 同口径: 按库与状态取文件, 不按路径过滤."""
    return refresh.library_id == media.library_id and media.status in refresh.scrape


async def _clear_stale_reviews(
    repo: Repository,
    new_scrapes: Sequence[tuple[ScrapePayload, int]],
    refreshes: Sequence[tuple[RefreshPayload, int]],
    files: dict[int, MediaFile],
) -> tuple[int, int]:
    """清掉本次重刮范围内的旧审核 (上一轮的结论可能是错的); 范围 = 重提的刮削与被刷新覆盖的文件所涉影片."""
    file_ids: set[int] = set()
    metadata_ids: set[int] = set()
    for scrape, _ in new_scrapes:
        if scrape.media_file_id is not None:
            media = files.get(scrape.media_file_id)
            if media is not None:
                file_ids.add(scrape.media_file_id)
                if media.metadata_id is not None:
                    metadata_ids.add(media.metadata_id)
        elif (meta := await repo.get_metadata_by_number(scrape.number)) is not None and meta.id is not None:
            metadata_ids.add(meta.id)
    for refresh, _ in refreshes:
        for media in await repo.list_media_files(status=refresh.scrape, library_id=refresh.library_id, limit=None):
            if media.id is not None:
                file_ids.add(media.id)
            if media.metadata_id is not None:
                metadata_ids.add(media.metadata_id)
    fields, identities = await repo.clear_stale_reviews(metadata_ids=metadata_ids, media_file_ids=file_ids)
    logger.info(
        "resume restart cleared stale reviews",
        field_reviews=fields,
        identity_reviews=identities,
        files=len(file_ids),
        metadata=len(metadata_ids),
    )
    return fields, identities


async def restart_unfinished(repo: Repository, scope: Collection[int]) -> ResumeOutcome:
    """取消未完成的链上任务, 把还没整理落盘的影片重新刮削 (``use_cache`` 只含译文缓存).

    - 排队的刮削: 同一文件多条只留 id 最大的那条的载荷 (优先级取最大); 按番号刮削 (无文件) 同理按番号去重.
      排队中的刮削一律重提, 即便文件已整理落盘 (那是用户手动要重刮, 新元数据还没写进磁盘).
    - 排队的整理: 由刮削派生的 (TaskLink 上有 SCRAPE 父任务) 改为按父刮削的载荷重刮, 整理随后照常派生;
      没有父刮削的 (审核页 / 手动提交) 与按目录 / 整库范围的原样重提整理 (后者尽量排在重刮之后), 不重刮.
    - 排队的刷新: 原样重提 (``use_cache`` 只含 trans); 其范围已覆盖某文件时不再单独重提该文件的刮削.
    - 演员刮削不取消: 重新刮削的影片会按互斥键复用它们, 取消再提只会白费.
    已整理落盘的影片不动, 依据见 ``Repository.organized_media_file_ids``. 先建新任务再取消旧任务, 中途出错时旧任务仍在.
    """
    queued = [task for task in await _queued_in_scope(repo, scope) if task.type is not TaskType.ACTOR_SCRAPE]

    # 键: 文件 id, 或按番号刮削的 "number:content_type"; 值: (载荷, 优先级).
    scrapes: dict[int | str, tuple[ScrapePayload, int]] = {}
    organizes: list[tuple[Task, OrganizePayload]] = []
    refreshes: list[tuple[RefreshPayload, int]] = []
    for task in queued:
        payload = task.payload or {}
        if task.type is TaskType.SCRAPE:
            scrape = ScrapePayload.model_validate(payload)
            scrape.use_cache = set(RESTART_CACHE)
            key: int | str = (
                scrape.media_file_id if scrape.media_file_id is not None else f"{scrape.number}:{scrape.content_type}"
            )
            previous = scrapes.get(key)
            # 升序遍历: 后者 (id 更大) 的载荷覆盖前者, 优先级取两者最大.
            scrapes[key] = (scrape, max(task.priority, previous[1]) if previous else task.priority)
        elif task.type is TaskType.ORGANIZE:
            organizes.append((task, OrganizePayload.model_validate(payload)))
        elif task.type is TaskType.REFRESH:
            refresh = RefreshPayload.model_validate(payload)
            refresh.use_cache = set(RESTART_CACHE)
            refreshes.append((refresh, task.priority))

    organize_ids = [task.id for task, payload in organizes if task.id is not None and payload.media_file_ids]
    parents = await repo.parent_scrape_tasks(organize_ids) if organize_ids else {}

    file_ids = {key for key in scrapes if isinstance(key, int)}
    for _, organize in organizes:
        file_ids.update(organize.media_file_ids or [])
    files: dict[int, MediaFile] = (
        {mf.id: mf for mf in await repo.list_media_files(ids=sorted(file_ids), limit=None) if mf.id is not None}
        if file_ids
        else {}
    )
    organized = await repo.organized_media_file_ids(files.values())
    kept_organized: set[int] = set()

    # 整理 -> 重刮 (有父刮削) 或原样重提 (没有).
    organize_resubmits: dict[str, tuple[OrganizePayload, int]] = {}
    for task, organize in organizes:
        ids = organize.media_file_ids
        if not ids:
            # 按目录 / 整库: 看不出涉及哪些影片, 原样重提并尽量排在重刮之后.
            organize_resubmits.setdefault(organize.model_dump_json(), (organize, LATE_PRIORITY))
            continue
        live = [i for i in ids if i in files]
        todo = [i for i in live if i not in organized]
        kept_organized.update(i for i in live if i in organized)
        if not todo:
            continue
        parent = parents.get(task.id) if task.id is not None else None
        if parent is not None and len(ids) == 1:
            scrape = ScrapePayload.model_validate(parent.payload or {})
            scrape.use_cache = set(RESTART_CACHE)
            scrape.media_file_id = todo[0]
            scrapes.setdefault(todo[0], (scrape, parent.priority))
        else:
            organize_resubmits.setdefault(organize.model_dump_json(), (organize, task.priority))

    new_scrapes: list[tuple[ScrapePayload, int]] = []
    for key, (scrape, priority) in scrapes.items():
        if isinstance(key, int):
            media = files.get(key)
            if media is None:
                continue
            if any(_refresh_covers(refresh, media) for refresh, _ in refreshes):
                continue
        new_scrapes.append((scrape, priority))

    created: list[Task] = []
    try:
        for items, task_type in (
            (new_scrapes, TaskType.SCRAPE),
            (refreshes, TaskType.REFRESH),
            (list(organize_resubmits.values()), TaskType.ORGANIZE),
        ):
            by_priority: dict[int, list[ScrapePayload | RefreshPayload | OrganizePayload]] = {}
            for payload, priority in items:
                by_priority.setdefault(priority, []).append(payload)
            for priority, payloads in by_priority.items():
                created.extend(await repo.create_tasks(task_type, payloads, priority=priority))
        cleared_fields, cleared_identities = await _clear_stale_reviews(repo, new_scrapes, refreshes, files)
        cancelled = await _cancel(repo, queued)
    except BaseException:
        # 不留半批: 把本次已建的新任务取消, 旧任务仍在队列里 (取消旧任务是最后一步, 失败时多半一个也没取消).
        await repo.fail_queued_tasks(error=CANCEL_ERROR, task_ids=[task.id for task in created if task.id is not None])
        raise
    outcome = ResumeOutcome(
        action="restart",
        cancelled=cancelled,
        resubmitted_scrapes=len(new_scrapes),
        resubmitted_refreshes=len(refreshes),
        resubmitted_organizes=len(organize_resubmits),
        kept_organized=len(kept_organized),
        cleared_field_reviews=cleared_fields,
        cleared_identity_reviews=cleared_identities,
    )
    logger.info("resume restart", **outcome.model_dump(exclude={"action"}))
    return outcome
