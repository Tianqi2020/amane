"""(fork, 12-21 审计) 自动重跑里「要模型」的片没有任何任务重试: 模型可用时自动补一次带模型的重算并采用.

自动重跑 (``handlers/rule_rerun.py``) 不调模型, 需要模型才算得出的字段 (简介翻译、打码还原裁决) 只记「要模型」, 之前没人再回头做 (12-20 用户定: 模型不存在等条件满足后自动重试,
与 ``scheduler/auto_retranslate.py`` / ``auto_dedup_retry.py`` 同一思路).

- 对象: 当前重算结果里「要模型」标签以 ``translate`` 开头或是 ``adjudicate:unmask`` 的片 (``lineage.recompute.needs_model_movie_ids``), 只重算这些片 (``fields=["translation"]``), 关掉沿用上次结果 (``reuse_cache=False``, 否则「输入没变且上次要模型」会原样沿用), 带模型, 跑完离线采用差异;
- 条件 (两类各看各的模型): 缺译文的要翻译模型已启用、配好、简介在翻译字段里 (与 ``AutoRetranslate`` 同一口径, 看 ``hot.llm``), 翻译后端的闸合着
  (连不上 / 模型不在列表) 时等; 打码还原的要打码还原开着、裁决模型 (``nfo_import``) 配好. 没有排队 / 运行中的重算; 不可用就不排, 下一轮 (启动后也会查一次) 再看;
- 退避: 第 n 次后至少等 ``BACKOFF_BASE_SECONDS * 2**(n-1)`` 秒, 最多 ``MAX_ATTEMPTS`` 次 (次数存盘, 重启不清零; 出现上次没有的片才重新计数);
- ``llm.english_model`` 为空而这批片里有原文是罗马字的, 日志提示一次 (同一次运行里不重复, 不改设置).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..config import HotSettings, NfoLlmProvider
from ..db.models import TaskGroupKind, TaskStatus, TaskType
from ..handlers.models import RecomputePayload
from ..lineage import recompute as store_api
from ..llm.availability import translation_gate
from .auto_retranslate import plot_translation_configured
from .retry_counts import RetryCounts, RetryState

if TYPE_CHECKING:
    from ..db.repository import Repository
    from ..lineage.store import LineageStore

logger = structlog.get_logger()

__all__ = ["BACKOFF_BASE_SECONDS", "CHECK_INTERVAL_SECONDS", "MAX_ATTEMPTS", "AutoModelRerun"]

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1800.0
CHECK_INTERVAL_SECONDS = 600.0
FIRST_DELAY_SECONDS = 120.0
SOURCE = "model_rerun"


class AutoModelRerun:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        get_store: Callable[[], LineageStore | None],
        clock: Callable[[], float] = time.time,
        *,
        counts: RetryCounts | None = None,
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._get_store = get_store
        self._clock = clock
        self._counts = counts or RetryCounts()
        self._english_hinted = False
        self._told_exhausted = False  # (fork)

    def translation_ready(self) -> bool:
        return plot_translation_configured(self._get_hot()) and translation_gate().reason is None

    def unmask_ready(self) -> bool:
        """打码还原开着, 裁决模型配好 (与 ``llm.adjudicator.build_adjudicator`` 同一口径)."""
        hot = self._get_hot()
        model = hot.nfo_import
        keyed = model.provider is NfoLlmProvider.CLAUDE_CLI or bool(model.api_key)
        return hot.unmask.enabled and model.llm_enabled and keyed

    async def _hint_english_model(self, pending: set[int]) -> None:
        """没设英译模型、而待译的片里有原文是罗马字的: 提示一次 (这类简介会交给日译模型, 译不好)."""
        if self._english_hinted or self._get_hot().llm.english_model:
            return
        romanized = len(pending & await self._repo.romanized_plot_ids())
        if romanized:
            self._english_hinted = True
            logger.warning(
                "english_model empty, romanized originals translate with the default model",
                romanized=romanized,
                pending=len(pending),
            )

    async def tick(self) -> int | None:
        """有「要模型」的片且模型可用时排一次带模型的重算, 返回任务 id; 没排返回 ``None``."""
        store = self._get_store()
        if store is None:
            return None
        translating = await store_api.needs_model_movie_ids(store, "translate")
        unmasking = await store_api.needs_model_movie_ids(store, store_api.UNMASK_LABEL)
        if not (translating or unmasking):
            self._counts.clear(SOURCE)
            self._clear_exhausted()  # (fork)
            return None
        pending: set[int] = set()
        if translating and plot_translation_configured(self._get_hot()):
            await self._hint_english_model(translating)
            if self.translation_ready():
                pending |= translating
        if self.unmask_ready():
            pending |= unmasking
        if not pending:
            return None  # 对应的模型没开 / 没配好 / 后端连不上: 下一轮再看
        state = self._counts.get(SOURCE)
        if state.count and set(pending) - set(state.seen):
            state = RetryState()  # 有上次没见过的片: 重新计数
        if state.count >= MAX_ATTEMPTS:
            await self._report_exhausted(len(pending))  # (fork)
            return None
        self._clear_exhausted()  # (fork)
        if state.count and state.last + BACKOFF_BASE_SECONDS * 2 ** (state.count - 1) > self._clock():
            return None
        if await self._repo.find_tasks(
            task_types=[TaskType.RECOMPUTE], statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING]
        ):
            return None
        group = await self._repo.create_task_group(
            TaskGroupKind.RECOMPUTE, "", {"source": SOURCE, "pending": len(pending)}
        )
        task = await self._repo.create_task_if_none_active(
            TaskType.RECOMPUTE,
            RecomputePayload(
                scope="all", fields=["translation"], allow_model_calls=True, reuse_cache=False, adopt_differs=True
            ),
            priority=-1,
            group_id=group.id,
        )
        if task is None:
            if group.id is not None:
                await self._repo.delete_task_group_if_empty(group.id)
            return None
        attempt = state.count + 1
        self._counts.set(SOURCE, RetryState(attempt, self._clock(), tuple(sorted(pending))))
        logger.info("auto model rerun queued", pending=len(pending), attempt=attempt, task_id=task.id)
        return task.id

    async def _report_exhausted(self, pending: int) -> None:  # (fork)
        """次数用完就不会再排了, 要说一声; 最后一次还在跑时先不说. 只报一次, 点过「知道了」不再冒出来."""
        if self._told_exhausted or await self._repo.find_tasks(
            task_types=[TaskType.RECOMPUTE], statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING]
        ):
            return
        self._told_exhausted = True
        failures.note(
            "auto_model_rerun_exhausted",
            f"有 {pending} 部片的译文或打码还原补算试了 {MAX_ATTEMPTS} 次还没补上, 不再自动重试",
            "补算完仍缺译文或打码还原",
            threshold=1,
            hint="请到「任务」页看这几次重算为什么没成; 出现新的片会重新开始",
        )

    def _clear_exhausted(self) -> None:  # (fork)
        self._told_exhausted = False
        failures.ok("auto_model_rerun_exhausted")

    async def run(self) -> None:
        await asyncio.sleep(FIRST_DELAY_SECONDS)
        while True:
            try:
                await self.tick()
                failures.ok("auto_model_rerun")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("auto_model_rerun", "模型自动重跑一直失败", exc)
                logger.warning("auto model rerun failed", exc_info=True)
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
