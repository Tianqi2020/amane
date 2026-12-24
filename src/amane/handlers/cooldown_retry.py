"""额度冷却结束后, 把因额度失败而转人工的旧 NFO 审核条目自动重新交给大模型裁决.

背景: Claude CLI 撞上限额后冷却一段时间 (``ClaudeCliClient``), 期间的裁决请求直接失败, 待审记录的理由写成
「裁决请求失败：额度冷却中 / 额度用尽」. 以前这些条目要用户到审核页手动「重试」; 这里在冷却结束 (或启动后) 自动重问一次:

- 只挑失败原因属于额度的待审条目 (``Repository.list_quota_failed_reviews``); 其它原因与大模型自己的结论不动.
- 重排走 ``ReviewRetryService.submit`` (直接重问、不重刮); 身份审核存的差异摘要不够重建问题时, 服务自己退回
  提交带旧 NFO 的重刮 (同 ``/nfo-reviews/retry``). 不排整理 (整理只由用户本人发起), 重裁成功覆盖旧失败理由,
  仍失败的字段审核换成新的失败理由.
- 触发: 启动后查一次; 观察到冷却中之后, 冷却一结束再查一次. 每轮最多 ``batch_limit`` 条, 两轮之间至少隔
  ``min_interval`` 秒; 同一轮里试过的条目不重复提交 (重问仍失败也不会原地打转).
- 进程内的状态只有「是否待查」; 重启后重新查一次, 不需要落库.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from .review_retry import AdjudicatorUnavailable

if TYPE_CHECKING:
    from ..db.repository import Repository
    from .review_retry import ReviewRetryService

logger = structlog.get_logger(__name__)

POLL_SECONDS = 30.0
MIN_INTERVAL_SECONDS = 60.0
BATCH_LIMIT = 50
"""一轮最多提交的待审条目数 (字段审核与身份审核合计); 余下的下一轮接着做."""


@dataclass
class CooldownRetryResult:
    submitted_fields: int = 0
    submitted_identities: int = 0
    remaining: int = 0
    """这一轮没轮到、留给下一轮的条目数."""


class CooldownRetryScheduler:
    def __init__(
        self,
        repo: Repository,
        get_service: Callable[[], ReviewRetryService],
        get_cooldown_until: Callable[[], datetime | None],
        adjudicator_ready: Callable[[], bool],
        worker_paused: Callable[[], bool] = lambda: False,
        *,
        poll_seconds: float = POLL_SECONDS,
        min_interval: float = MIN_INTERVAL_SECONDS,
        batch_limit: int = BATCH_LIMIT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._repo = repo
        self._get_service = get_service
        self._get_cooldown_until = get_cooldown_until
        self._adjudicator_ready = adjudicator_ready
        self._worker_paused = worker_paused
        self._poll = poll_seconds
        self._min_interval = min_interval
        self._batch_limit = batch_limit
        self._clock = clock
        self._armed = True
        """待查: 启动后为真; 观察到冷却中后置真; 查过且没有余下的条目后置假."""
        self._last_run: float | None = None
        self._tried_fields: set[int] = set()
        self._tried_identities: set[int] = set()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="cooldown-retry")

    async def aclose(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
                failures.ok("cooldown_retry")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("cooldown_retry", "冷却重试调度一直失败", exc)
                logger.warning("cooldown retry tick failed", exc_info=True)
            await asyncio.sleep(self._poll)

    async def tick(self) -> CooldownRetryResult | None:
        """查一次状态; 该重裁时重裁一轮, 返回这一轮的结果 (没轮到或没有要做的返回 None)."""
        until = self._get_cooldown_until()
        if until is not None and until > datetime.now().astimezone():
            # 冷却中: 结束时要再查一次; 新一段冷却里失败的条目, 上一轮试过的也要重新算.
            self._tried_fields.clear()
            self._tried_identities.clear()
            self._armed = True
            return None
        if not self._armed:
            return None
        if self._worker_paused():
            return None  # 任务队列暂停 (用户或启动时等待决定): 不在这时自己重问, 保持待查
        if self._last_run is not None and self._clock() - self._last_run < self._min_interval:
            return None  # 节流: 保持待查, 下次再看
        if not self._adjudicator_ready():
            self._armed = False  # 没有可用的裁决器 (没启用 / 缺密钥): 等设置变化后冷却再出现时才再查
            return None
        service = self._get_service()
        if service.progress.running:
            return None  # 上一批还在后台跑, 不叠加
        return await self._run_round(service)

    async def _run_round(self, service: ReviewRetryService) -> CooldownRetryResult | None:
        field_ids, identity_ids = await self._repo.list_quota_failed_reviews()
        field_ids = [i for i in field_ids if i not in self._tried_fields]
        identity_ids = [i for i in identity_ids if i not in self._tried_identities]
        total = len(field_ids) + len(identity_ids)
        if total == 0:
            self._armed = False
            self._tried_fields.clear()
            self._tried_identities.clear()
            return None
        pick_fields = field_ids[: self._batch_limit]
        pick_identities = identity_ids[: max(self._batch_limit - len(pick_fields), 0)]
        self._tried_fields.update(pick_fields)
        self._tried_identities.update(pick_identities)
        self._last_run = self._clock()
        try:
            submission = await service.submit(
                field_review_ids=pick_fields, identity_review_ids=pick_identities, automatic=True
            )
        except AdjudicatorUnavailable:
            self._armed = False
            return None
        result = CooldownRetryResult(
            submitted_fields=submission.accepted_fields,
            submitted_identities=submission.accepted_identities,
            remaining=total - len(pick_fields) - len(pick_identities),
        )
        if result.remaining == 0:
            self._armed = False
            self._tried_fields.clear()
            self._tried_identities.clear()
        logger.info(
            "cooldown retry submitted",
            fields=result.submitted_fields,
            identities=result.submitted_identities,
            remaining=result.remaining,
            background=submission.background,
            rescrape=len(submission.rescrape_task_ids),
        )
        return result
