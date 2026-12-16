"""定时任务: 后台循环每天北京时间 0:10 (站方每日次数在 0 点重置, 晚 10 分钟) 入队 ``FORUM_SEARCH`` (与手动「立即搜索」同一路径, 已有同类任务在排队 / 运行时不重复入队).

总开关 ``forum.enabled`` 关着不入队. 进程重启后从下一个 0:10 起算, 不补跑错过的 (到期的追踪项下次照常处理).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskType
from ..handlers.models import ForumSearchPayload
from .plan import BEIJING

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository

logger = structlog.get_logger()

RUN_AT = time(0, 10)
CHECK_INTERVAL = 60.0
FIRST_DELAY = 180.0


def next_run_after(now: datetime) -> datetime:
    """``now`` 之后的下一个北京时间 0:10 (UTC 时间)."""
    local = now.astimezone(BEIJING)
    candidate = datetime.combine(local.date(), RUN_AT, tzinfo=BEIJING)
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


class ForumAuto:
    def __init__(self, repo: Repository, config: ConfigManager) -> None:
        self._repo = repo
        self._config = config
        self._next: datetime | None = None

    async def tick(self, now: datetime | None = None) -> int | None:
        """到点入队, 返回任务 id; 没到点 / 未启用 / 已有任务返回 ``None``."""
        if not self._config.hot.forum.enabled:
            self._next = None
            return None
        now = now or datetime.now(UTC)
        if self._next is None:
            self._next = next_run_after(now)
            return None
        if now < self._next:
            return None
        self._next = next_run_after(now)
        task = await self._repo.create_task_if_none_active(TaskType.FORUM_SEARCH, ForumSearchPayload())
        return task.id if task is not None else None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                task_id = await self.tick()
            except Exception:
                logger.warning("forum auto check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("forum search auto queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
