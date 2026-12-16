"""(fork) 翻译失败的影片自动排队重译.

简介 (和标题 / 标签) 翻译失败时影片留着原文, 程序记下「翻译失败」, 但原先没有任何任务去重做它, 只能手动 ``POST /api/tasks/retranslate``
(界面上的「翻译失败 N」). 现在队列空闲时自动排:

- 候选与手动重译同一口径 (``list_untranslated_plot_files``: 简介仍含假名且有关联文件), 只排 ``parts=[translation]``
  的刮削 (复用各站快照, 不请求来源站, 不整理, ``no_organize``), 只重译失败的字段;
- 每部片有退避: 第 n 次失败后至少等 ``BACKOFF_BASE_SECONDS * 2**(n-1)`` 秒再试, 最多 ``MAX_ATTEMPTS`` 次, 之后留给人工;
- 只在没有排队中 / 进行中的任务时排 (不挤占用户的任务); 大模型翻译没开 (或简介不在翻译字段里) 时不排.

次数记在进程内: 重启后重新计数 (每次启动每部片最多再试 ``MAX_ATTEMPTS`` 次, 有退避).
"""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

import structlog

from ..config import HotSettings
from ..db.models import TaskGroupKind, TaskStatus
from ..db.repository import Repository
from ..enums import MetadataField
from ..handlers import ScrapePayload
from ..handlers.models import CacheKind, ScrapePart

logger = structlog.get_logger()

__all__ = ["BACKOFF_BASE_SECONDS", "CHECK_INTERVAL_SECONDS", "MAX_ATTEMPTS", "AutoRetranslate"]

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1800.0
CHECK_INTERVAL_SECONDS = 600.0


@dataclass
class _Attempt:
    count: int = 0
    next_at: float = 0.0


class AutoRetranslate:
    def __init__(
        self, repo: Repository, get_hot: Callable[[], HotSettings], clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._clock = clock
        self._attempts: dict[int, _Attempt] = {}

    def enabled(self) -> bool:
        llm = self._get_hot().llm
        return bool(llm.enabled and llm.api_key and MetadataField.PLOT in llm.translate_fields)

    async def _idle(self) -> bool:
        return await self._repo.count_tasks(statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING]) == 0

    async def tick(self) -> int:
        """排一轮重译, 返回排了几个任务."""
        if not self.enabled() or not await self._idle():
            return 0
        now = self._clock()
        files = await self._repo.list_untranslated_plot_files()
        # 已不在候选里 (补译成功) 的忘掉计数.
        current = {f.media_id for f in files}
        for media_id in list(self._attempts):
            if media_id not in current:
                del self._attempts[media_id]
        due = [
            f
            for f in files
            if (state := self._attempts.get(f.media_id, _Attempt())).count < MAX_ATTEMPTS and state.next_at <= now
        ]
        if not due:
            return 0
        group = await self._repo.create_task_group(
            TaskGroupKind.RETRANSLATE, "", {"auto": True, "matched": len(due), "scoped_ids": False}
        )
        queued_legacy = await self._repo.queued_scrape_legacy_nfo([f.media_id for f in due])
        payloads = [
            ScrapePayload(
                number=f.number,
                content_type=f.content_type,
                media_file_id=f.media_id,
                use_cache={CacheKind.metadata, CacheKind.trans},
                legacy_nfo=queued_legacy.get(f.media_id, True),
                no_organize=True,
                parts={ScrapePart.translation},
            )
            for f in due
        ]
        created = await self._repo.submit_scrape_tasks(payloads, group_id=group.id)
        for f in due:
            state = self._attempts.setdefault(f.media_id, _Attempt())
            state.count += 1
            state.next_at = now + BACKOFF_BASE_SECONDS * 2 ** (state.count - 1)
        logger.info("auto retranslate queued", matched=len(due), submitted=len(created))
        return len(created)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("auto retranslate failed", exc_info=True)
