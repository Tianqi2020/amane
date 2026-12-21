"""(fork, 12-21 审计) 自动重跑里「要模型」的片没有任何任务重试: 模型可用时自动补一次带模型的重算并采用.

自动重跑 (``handlers/rule_rerun.py``) 不调模型, 需要模型才算得出的字段 (主要是简介翻译) 只记「要模型」, 之前没人再回头做 (12-20 用户定: 模型不存在等条件满足后自动重试,
与 ``scheduler/auto_retranslate.py`` / ``auto_dedup_retry.py`` 同一思路).

- 对象: 当前重算结果里「要模型」标签以 ``translate`` 开头的片 (``lineage.recompute.needs_model_movie_ids``), 只重算这些片 (``fields=["translation"]``), 关掉沿用上次结果 (``reuse_cache=False``, 否则「输入没变且上次要模型」会原样沿用), 带模型, 跑完离线采用差异;
- 条件: 大模型已启用且配好, 翻译后端的闸合着 (连不上 / 模型不在列表) 时等, 没有排队 / 运行中的重算; 不可用就不排, 下一轮 (启动后也会查一次) 再看;
- 退避: 第 n 次后至少等 ``BACKOFF_BASE_SECONDS * 2**(n-1)`` 秒, 最多 ``MAX_ATTEMPTS`` 次 (进程内计数, 重启清零);
- ``llm.english_model`` 为空而这批片的原文是罗马字时, 日志给一条提示 (不改设置).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

import structlog

from ..config import HotSettings
from ..db.models import TaskGroupKind, TaskStatus, TaskType
from ..handlers.models import RecomputePayload
from ..lineage import recompute as store_api
from ..llm.availability import translation_gate
from ..llm.facet_dedup import NfoLlmProvider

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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._get_store = get_store
        self._clock = clock
        self._attempts = 0
        self._last = 0.0

    def model_configured(self) -> bool:
        cfg = self._get_hot().nfo_import
        if not cfg.llm_enabled:
            return False
        return cfg.provider is NfoLlmProvider.CLAUDE_CLI or bool(cfg.api_key)

    async def tick(self) -> int | None:
        """有「要模型」的片且模型可用时排一次带模型的重算, 返回任务 id; 没排返回 ``None``."""
        store = self._get_store()
        if store is None:
            return None
        pending = await store_api.needs_model_movie_ids(store, "translate")
        if not pending:
            return None
        if not self._get_hot().llm.english_model:
            logger.warning(
                "english_model empty, romanized originals translate with the default model", pending=len(pending)
            )
        if not self.model_configured() or translation_gate().reason is not None:
            return None  # 模型还不能用: 下一轮再看
        if self._attempts >= MAX_ATTEMPTS or (
            self._attempts and self._last + BACKOFF_BASE_SECONDS * 2 ** (self._attempts - 1) > self._clock()
        ):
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
        self._attempts += 1
        self._last = self._clock()
        logger.info("auto model rerun queued", pending=len(pending), attempt=self._attempts, task_id=task.id)
        return task.id

    async def run(self) -> None:
        await asyncio.sleep(FIRST_DELAY_SECONDS)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("auto model rerun failed", exc_info=True)
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
