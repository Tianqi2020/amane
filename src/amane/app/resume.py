"""启动时对上次没做完的任务的处置: 摘要、继续 / 重新开始 / 全部放弃.

「没做完」指仍排队的刮削、整理、演员刮削与刷新 (``RESUME_TYPES``); 其余类型 (清理、超分等)
不触发询问, 重新开始也不动它们, 仅「全部放弃」会一并取消.
所有写库经 Repository, 与手动取消 / 提交同路径 (测试模式记账由整理等真正动盘的 handler 负责, 这里不碰文件).
"""

from collections.abc import Sequence
from typing import Literal

import structlog
from pydantic import BaseModel, Field

from ..db import MediaFile, Repository, Task, TaskStatus, TaskType
from ..handlers import CacheKind, OrganizePayload, RefreshPayload, ScrapePayload
from ..parsing import infer_content_type, parse_file_info
from ..scheduler.worker import CANCEL_ERROR

logger = structlog.get_logger()

RESUME_TYPES = (TaskType.SCRAPE, TaskType.ORGANIZE, TaskType.ACTOR_SCRAPE, TaskType.REFRESH)
RESTART_CACHE = {CacheKind.trans}
"""重新开始时的缓存: 不复用元数据快照 (网页缓存), 译文缓存保留."""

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
    kept_organized: int = 0
    """所属任务被取消、但已整理落盘而没有重刮的影片数."""
    dropped_organize: int = 0
    """按目录 / 整库范围的整理任务: 看不出涉及哪些影片, 只取消不重提."""


def _scrape_payload_for_file(media: MediaFile) -> ScrapePayload | None:
    """与手动提交刮削同口径 (``ScrapeRequest.build_payload``): 番号与内容类型按文件路径解析; 解析不出再用库里的番号."""
    parsed = parse_file_info(media.path)
    number = parsed.number or media.number
    if number is None or media.id is None:
        return None
    return ScrapePayload(
        number=number,
        content_type=parsed.content_type if parsed.number else infer_content_type(number),
        media_file_id=media.id,
        use_cache=set(RESTART_CACHE),
    )


async def summarize_unfinished(repo: Repository) -> ResumeSummary:
    counts, roots = await repo.queued_task_overview(RESUME_TYPES)
    return ResumeSummary(
        scrape=counts.get(TaskType.SCRAPE, 0),
        organize=counts.get(TaskType.ORGANIZE, 0),
        actor_scrape=counts.get(TaskType.ACTOR_SCRAPE, 0),
        refresh=counts.get(TaskType.REFRESH, 0),
        root_task_ids=roots,
    )


async def _cancel(repo: Repository, tasks: Sequence[Task]) -> int:
    ids = [task.id for task in tasks if task.id is not None]
    return await repo.fail_queued_tasks(error=CANCEL_ERROR, task_ids=ids)


async def discard_all(repo: Repository) -> ResumeOutcome:
    """取消全部排队任务 (不限类型)."""
    cancelled = await repo.fail_queued_tasks(error=CANCEL_ERROR)
    logger.info("resume discard", cancelled=cancelled)
    return ResumeOutcome(action="discard", cancelled=cancelled)


async def restart_unfinished(repo: Repository) -> ResumeOutcome:
    """取消未完成的链上任务, 把还没整理落盘的影片重新刮削 (``use_cache`` 只含译文缓存).

    整理由刮削完成后照常派生. 已整理落盘的影片不动: 判断依据是 DONE 的 ORGANIZE 记录
    (``Repository.organized_media_file_ids``). 先建新任务再取消旧任务, 中途出错时旧任务仍在.
    """
    queued = await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=RESUME_TYPES)
    queued.sort(key=lambda task: task.id or 0)

    scrape_payloads: dict[int | str, tuple[ScrapePayload, int]] = {}
    """键: 有文件的用 media_file_id, 按番号刮削的用 ``number:content_type``; 值: (载荷, 优先级)."""
    file_ids_from_organize: list[int] = []
    refreshes: list[tuple[RefreshPayload, int]] = []
    dropped_organize = 0
    for task in queued:
        payload = task.payload or {}
        if task.type is TaskType.SCRAPE:
            scrape = ScrapePayload.model_validate(payload)
            scrape.use_cache = set(RESTART_CACHE)
            key: int | str = (
                scrape.media_file_id if scrape.media_file_id is not None else f"{scrape.number}:{scrape.content_type}"
            )
            scrape_payloads.setdefault(key, (scrape, task.priority))
        elif task.type is TaskType.ORGANIZE:
            organize = OrganizePayload.model_validate(payload)
            if organize.media_file_ids:
                file_ids_from_organize.extend(organize.media_file_ids)
            else:
                dropped_organize += 1
        elif task.type is TaskType.REFRESH:
            refresh = RefreshPayload.model_validate(payload)
            refresh.use_cache = set(RESTART_CACHE)
            refreshes.append((refresh, task.priority))

    # 已整理落盘的不重刮; 文件已不在库里的也丢掉.
    file_ids = {key for key in scrape_payloads if isinstance(key, int)} | set(file_ids_from_organize)
    organized = await repo.organized_media_file_ids(file_ids)
    files: dict[int, MediaFile] = (
        {mf.id: mf for mf in await repo.list_media_files(ids=sorted(file_ids), limit=None) if mf.id is not None}
        if file_ids
        else {}
    )
    kept_organized = len(organized & set(files))

    new_scrapes: list[tuple[ScrapePayload, int]] = []
    for key, (scrape, priority) in scrape_payloads.items():
        if isinstance(key, int) and (key not in files or key in organized):
            continue
        new_scrapes.append((scrape, priority))
    covered = {key for key in scrape_payloads if isinstance(key, int)}
    for file_id in dict.fromkeys(file_ids_from_organize):
        media = files.get(file_id)
        if media is None or file_id in organized or file_id in covered:
            continue
        built = _scrape_payload_for_file(media)
        if built is not None:
            new_scrapes.append((built, 0))

    for payload_list, task_type in ((new_scrapes, TaskType.SCRAPE), (refreshes, TaskType.REFRESH)):
        by_priority: dict[int, list[ScrapePayload | RefreshPayload]] = {}
        for payload, priority in payload_list:
            by_priority.setdefault(priority, []).append(payload)
        for priority, payloads in by_priority.items():
            await repo.create_tasks(task_type, payloads, priority=priority)

    cancelled = await _cancel(repo, queued)
    logger.info(
        "resume restart",
        cancelled=cancelled,
        resubmitted_scrapes=len(new_scrapes),
        resubmitted_refreshes=len(refreshes),
        kept_organized=kept_organized,
        dropped_organize=dropped_organize,
    )
    return ResumeOutcome(
        action="restart",
        cancelled=cancelled,
        resubmitted_scrapes=len(new_scrapes),
        resubmitted_refreshes=len(refreshes),
        kept_organized=kept_organized,
        dropped_organize=dropped_organize,
    )
