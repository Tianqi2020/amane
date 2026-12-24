"""(fork, 12-21 审计 P7) 查重待审因大模型请求失败而一直挂着: 模型可用时自动重判.

分类查重 (系列 / 片商 / 厂牌 / 标签 / 导演) 把名字相近的组送大模型, 请求失败或答复无法解析的组进待审, 理由是
``handlers/facet_dedup.py::MODEL_FAILED_REASON``; 原先没有任何任务去重做它们, 只能在审核页手动「重新判定」
(12-20 用户定: 模型不存在等条件满足后自动重试, 与简介自动重译 ``scheduler/auto_retranslate.py`` 同一思路).

- 只看待审 (``pending``) 行: 人判过的 (已合并 / 已驳回 / 已撤销) 不碰, 重判由完整的查重任务做 (它本来就只追加 / 替换待审, 不覆盖人判过的);
- 条件: 大模型已启用且配好 (没配就还是进待审等人), 同一分类没有排队 / 运行中的查重; 翻译后端的闸 (连不上 / 模型不在列表) 合着时也等 (同一台服务);
- 退避: 同一分类第 n 次重试后至少等 ``BACKOFF_BASE_SECONDS * 2**(n-1)`` 秒, 最多 ``MAX_ATTEMPTS`` 次 (次数与时间存盘, 重启不清零; 这一类没有模型失败的待审行了才清零), 之后留给人工.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import structlog

from .. import failures  # (fork)
from ..config import HotSettings
from ..db.models import FacetDedupStatus, FacetKind, TaskStatus, TaskType
from ..db.repository import Repository
from ..handlers.facet_dedup import MODEL_FAILED_REASON
from ..handlers.models import FacetDedupKind, FacetDedupPayload
from ..llm.availability import translation_gate
from ..llm.facet_dedup import NfoLlmProvider
from .retry_counts import RetryCounts, RetryState

logger = structlog.get_logger()

__all__ = ["BACKOFF_BASE_SECONDS", "CHECK_INTERVAL_SECONDS", "MAX_ATTEMPTS", "AutoDedupRetry"]

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 1800.0
CHECK_INTERVAL_SECONDS = 600.0
KINDS: tuple[FacetDedupKind, ...] = (
    FacetKind.STUDIO,
    FacetKind.PUBLISHER,
    FacetKind.SERIES,
    FacetKind.TAG,
    FacetKind.DIRECTOR,
)
_PAGE = 500


class AutoDedupRetry:
    def __init__(
        self,
        repo: Repository,
        get_hot: Callable[[], HotSettings],
        clock: Callable[[], float] = time.time,
        *,
        counts: RetryCounts | None = None,
    ) -> None:
        self._repo = repo
        self._get_hot = get_hot
        self._clock = clock
        self._counts = counts or RetryCounts()

    def model_configured(self) -> bool:
        cfg = self._get_hot().nfo_import
        if not cfg.llm_enabled:
            return False
        return cfg.provider is NfoLlmProvider.CLAUDE_CLI or bool(cfg.api_key)

    async def _failed_kinds(self) -> list[FacetDedupKind]:
        out: list[FacetDedupKind] = []
        for kind in KINDS:
            rows, _ = await self._repo.list_facet_dedup_reviews(
                statuses=[FacetDedupStatus.PENDING], kind=kind, limit=_PAGE
            )
            if any(MODEL_FAILED_REASON in (row.reason or "") for row in rows):
                out.append(kind)
            else:
                self._counts.clear(f"dedup:{kind}")  # 这一类没有失败的了: 下次再失败重新计数
        return out

    async def tick(self) -> int:
        """排一轮重判, 返回排了几个任务."""
        if not self.model_configured() or translation_gate().reason is not None:
            return 0
        queued = 0
        for kind in await self._failed_kinds():
            state = self._counts.get(f"dedup:{kind}")
            count, last = state.count, state.last
            if count >= MAX_ATTEMPTS or (count and last + BACKOFF_BASE_SECONDS * 2 ** (count - 1) > self._clock()):
                continue
            if await self._repo.find_tasks(
                task_types=[TaskType.FACET_DEDUP], statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING]
            ):
                break  # 查重互斥又不能并跑: 队列里有查重就等下一轮
            task = await self._repo.create_task_if_none_active(
                TaskType.FACET_DEDUP, FacetDedupPayload(kind=kind).model_dump(mode="json")
            )
            if task is None:
                continue
            self._counts.set(f"dedup:{kind}", RetryState(count + 1, self._clock()))
            queued += 1
            logger.info("auto dedup retry queued", kind=str(kind), attempt=count + 1, task_id=task.id)
            break  # 一轮一个分类: 同类型查重不并跑
        return queued

    async def run(self) -> None:
        while True:
            await asyncio.sleep(CHECK_INTERVAL_SECONDS)
            try:
                await self.tick()
                failures.ok("auto_dedup_retry")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("auto_dedup_retry", "分类查重自动重试一直失败", exc)
                logger.warning("auto dedup retry failed", exc_info=True)
