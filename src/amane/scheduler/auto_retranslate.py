"""(fork) 翻译失败的影片自动排队重译.

简介 (和标题 / 标签) 翻译失败时影片留着原文, 程序记下「翻译失败」, 但原先没有任何任务去重做它, 只能手动 ``POST /api/tasks/retranslate``
(界面上的「翻译失败 N」). 现在队列空闲时自动排:

- 候选与手动重译同一口径 (``list_untranslated_plot_files``: 简介该译而没译成且有关联文件), 只排 ``parts=[translation]``
  的刮削 (复用各站快照, 不请求来源站, 不整理, ``no_organize``), 只重译失败的字段;
- 每部片有退避: 第 n 次失败后至少等 ``BACKOFF_BASE_SECONDS * 2**(n-1)`` 秒再试, 最多 ``MAX_ATTEMPTS`` 次, 之后留给人工;
- 只在没有排队中 / 进行中的任务时排 (不挤占用户的任务; 被 ``worker.held_types`` 扣住的任务不会跑, 不算在忙,
  但自动重译自己会建的两种任务被扣住时照算, 免得越排越多); 大模型翻译没开 (或简介不在翻译字段里) 时不排.

演员简介的译文不合格、试过的问法用完的, 程序里加了新问法时 (``llm/translator.py::LATEST_STRATEGY``) 同样在空闲时再排一次,
每种问法只要真试过一次就不再排 (翻译任务记在译文记录的 ``error_retry``); 任务没跑成的按同样的退避与次数上限再排 (次数只记在内存).

影片的次数和上次时间存在库里 (``Repository.auto_retranslate_history``: 自动重译组下的任务), 重启 (开发版每次合入都会重启) 不清零.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import structlog

from .. import failures  # (fork)
from ..config import HotSettings
from ..db.models import TaskGroupKind, TaskType
from ..db.repository import Repository
from ..enums import MetadataField
from ..handlers import ScrapePayload
from ..handlers.actor_overview_translate import QUALITY_FAILURES, RETRY_PRIORITY
from ..handlers.models import OVERVIEW_TRANSLATE_MAX_IDS, ActorOverviewTranslatePayload, CacheKind, ScrapePart
from ..llm.availability import translation_gate
from ..llm.translator import LATEST_STRATEGY

logger = structlog.get_logger()

__all__ = [
    "BACKOFF_BASE_SECONDS",
    "CHECK_INTERVAL_SECONDS",
    "MAX_ATTEMPTS",
    "AutoRetranslate",
    "plot_translation_configured",
]

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1800.0
CHECK_INTERVAL_SECONDS = 600.0
_OWN_TYPES = (TaskType.SCRAPE, TaskType.ACTOR_OVERVIEW_TRANSLATE)
"""自动重译自己会建的任务类型."""


def plot_translation_configured(hot: HotSettings) -> bool:
    """翻译模型 (``hot.llm``) 已启用、配好, 且简介在翻译字段里: 自动重译与「要模型」的自动补算共用."""
    llm = hot.llm
    return bool(llm.enabled and llm.api_key and MetadataField.PLOT in llm.translate_fields)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class AutoRetranslate:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._clock = clock
        self._actor_tries: dict[int, tuple[int, datetime]] = {}

    def enabled(self) -> bool:
        return plot_translation_configured(self._get_hot())

    async def _idle(self) -> bool:
        """(fork) 被扣住的任务 (整理常年扣着) 不会跑, 不算在忙."""
        held = self._get_hot().worker.held_types
        return not await self._repo.any_active_task([t for t in TaskType if t not in held or t in _OWN_TYPES])

    async def _retry_actor_overviews(self) -> int:
        """演员简介: 有新问法没试过的排一条重译, 返回排了几个任务. 只在队列空闲时调用, 不会与排着的同类任务重复."""
        now = self._clock()
        ids = []
        for actor_id in await self._repo.overview_retry_candidates(QUALITY_FAILURES, LATEST_STRATEGY):
            count, last = self._actor_tries.get(actor_id, (0, now))
            if count >= MAX_ATTEMPTS or (
                count and last + timedelta(seconds=BACKOFF_BASE_SECONDS * 2 ** (count - 1)) > now
            ):
                continue
            self._actor_tries[actor_id] = (count + 1, now)
            ids.append(actor_id)
        for start in range(0, len(ids), OVERVIEW_TRANSLATE_MAX_IDS):
            # retried=1: 从靠后的问法起, 结果不如现有译文时保留现有的. 只重做简介, 译好的一句话介绍不动
            payload = ActorOverviewTranslatePayload(
                actor_ids=ids[start : start + OVERVIEW_TRANSLATE_MAX_IDS], force=True, keep_taglines=True, retried=1
            )
            await self._repo.create_task(TaskType.ACTOR_OVERVIEW_TRANSLATE, payload, priority=RETRY_PRIORITY)
        if ids:
            logger.info("auto retranslate queued actor overviews", actors=len(ids), strategy=LATEST_STRATEGY)
        return len(range(0, len(ids), OVERVIEW_TRANSLATE_MAX_IDS))

    async def tick(self) -> int:
        """排一轮重译, 返回排了几个任务."""
        if not self.enabled() or not await self._idle():
            return 0
        paused = translation_gate().reason
        if paused is not None:
            # 翻译后端在等条件 (服务没起 / 模型不在列表里): 排了也只会再失败一次并耗掉一次重译机会, 留着等条件满足 (``llm/service_guard.py``)
            logger.info("auto retranslate waiting for translation backend", reason=str(paused))
            return 0
        actor_tasks = await self._retry_actor_overviews()
        now = self._clock()
        files = await self._repo.list_untranslated_plot_files()
        history = await self._repo.auto_retranslate_history()
        due = []
        for f in files:
            count, last = history.get(f.media_id, (0, now))
            if count >= MAX_ATTEMPTS:
                continue
            if count and _aware(last) + timedelta(seconds=BACKOFF_BASE_SECONDS * 2 ** (count - 1)) > now:
                continue
            due.append(f)
        if not due:
            return actor_tasks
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
                legacy_nfo=queued_legacy.get(f.media_id, False),
                no_organize=True,
                parts={ScrapePart.translation},
            )
            for f in due
        ]
        created = await self._repo.submit_scrape_tasks(payloads, group_id=group.id)
        logger.info("auto retranslate queued", matched=len(due), submitted=len(created))
        return actor_tasks + len(created)

    async def run(self) -> None:
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                await self.tick()
                failures.ok("auto_retranslate")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("auto_retranslate", "自动补翻一直失败", exc)
                logger.warning("auto retranslate failed", exc_info=True)
