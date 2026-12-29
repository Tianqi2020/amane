"""想要的片预先刮削 (用户 12-28): 片库里还没有这个番号的资料时排一次 SCRAPE, 不带视频文件, 不写 NFO, 不排整理.

视频以后入库时, 刮削按番号找到这条资料继续完成 (``handlers/scrape.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskStatus, TaskType
from ..parsing.file_info import infer_content_type

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..db.repository import Repository

logger = structlog.get_logger()

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)


async def queue_prescrape(repo: Repository, numbers: Sequence[str]) -> int:
    """返回新排的任务数. 已有资料、或同番号的刮削在排队 / 运行的不重复排."""
    from ..handlers.models import ScrapePayload  # 放这里: handlers 包反过来导入 downloads.service, 顶层导入会成环

    missing = [n for n in numbers if not await repo.list_metadata_by_number(n)]
    if not missing:
        return 0
    queued = {
        str(task.payload.get("number", "")).casefold()
        for task in await repo.find_tasks(statuses=_ACTIVE, task_types=[TaskType.SCRAPE])
    }
    payloads = [
        ScrapePayload(number=n, content_type=infer_content_type(n), no_organize=True)
        for n in missing
        if n.casefold() not in queued
    ]
    if payloads:
        await repo.create_tasks(TaskType.SCRAPE, payloads)
        logger.info("wanted prescrape queued", count=len(payloads))
    return len(payloads)
