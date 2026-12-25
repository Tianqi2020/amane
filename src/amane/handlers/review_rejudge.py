"""REVIEW_REJUDGE (fork): 冲突审核「重审」.

按现行规则把一类待审行重新判一遍 (只用库里已存的数据, 不联网、不调大模型、不碰整理). 只经审核页确认预估后提交:
载荷带用户确认的预估摘要 (``token``), 执行时重算与它不一致就整体作废 (``stale``), 不写任何东西. 判定逐行落库, 写锁内核对行版本,
改动前后记日志 (``review_rejudge_log``), 可在审核页撤销. 绝不调整理、不排 NFO 同步 (除非用户在确认框里勾了「合并后同步 NFO」).
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

import structlog

from ..enum_text import enum_text  # (fork)
from ..observability.recorder import get_task_id
from ..reviews.rejudge.frozen import run_frozen  # (fork) 冻结预估范围
from ..reviews.rejudge.protocol import RejudgeContext, RejudgeScope
from .models import (
    RejudgePreviewSnapshot,
    RejudgeSamplePayload,
    ReviewRejudgePayload,
    ReviewRejudgeResult,
)
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import RejudgeKind
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore
    from ..reviews.rejudge.protocol import Rejudger
    from .hot_source import HotSource

logger = structlog.get_logger()

__all__ = ["ReviewRejudgeHandler", "ReviewRejudgePayload", "ReviewRejudgeResult", "estimate_preview"]


async def estimate_preview(
    repo: Repository, rejudger: Rejudger, payload: ReviewRejudgePayload, *, freeze: bool
) -> RejudgePreviewSnapshot:
    """(fork) 预估 (只读; ``freeze`` 时顺带冻结判过的行); 同步接口、超时转后台的请求与排队的 ``dry_run`` 任务共用."""
    # 同 handle: 函数内导入避免包级循环.
    from ..reviews.rejudge import service

    scope = RejudgeScope(ids=payload.ids, metadata_ids=payload.metadata_ids)
    done = await service.preview(rejudger, scope, all_samples=payload.all_samples)
    preview_id: int | None = None
    if freeze:  # 冻结这次预估判过的行, 执行时只处理它们
        preview_id = await repo.save_rejudge_preview(
            payload.kind.value, {"ids": payload.ids, "metadata_ids": payload.metadata_ids}, done.frozen_rows
        )
    return RejudgePreviewSnapshot(
        kind=done.kind,
        total=done.total,
        counts=done.counts,
        samples={
            outcome: [
                RejudgeSamplePayload(id=s.row_id, subject=s.subject, reason=s.reason, detail=s.detail) for s in rows
            ]
            for outcome, rows in done.samples.items()
        },
        reasons=done.reasons,
        rescrape_films=done.rescrape_films,
        token=done.token,
        preview_id=preview_id,
    )


class ReviewRejudgeHandler(TaskHandler[ReviewRejudgePayload, ReviewRejudgeResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        hot_source: HotSource | None = None,
        resource_store: ResourceStore | None = None,
    ) -> None:
        super().__init__(payload_t=ReviewRejudgePayload, result_t=ReviewRejudgeResult)
        self._repo = repo
        self._hot = hot
        self._hot_source = hot_source
        self._resource_store = resource_store

    async def _stale(self, kind: RejudgeKind) -> TaskResult[ReviewRejudgeResult]:
        """(fork) 预估过期. 被打断后续做时上一轮可能已经写了一部分: 带上已写的条数, 页面照样给撤销."""
        task_id = get_task_id()
        written = await self._repo.rejudge_done_rows(task_id) if task_id is not None else {}
        return TaskResult(
            True,
            result=ReviewRejudgeResult(
                kind=kind,
                stale=True,
                task_id=task_id,
                applied=dict(Counter(outcome for _, outcome in written.values())),
                log_ids=sorted(log_id for log_id, _ in written.values())[:2000],
            ),
        )

    async def handle(self, payload: ReviewRejudgePayload) -> TaskResult[ReviewRejudgeResult]:
        # 重审器会反过来用 handlers 里的判定件 (演员艺名、旧 NFO 重试), 在函数内导入避免包级循环.
        from ..reviews.rejudge import service
        from ..reviews.rejudge.registry import build_rejudger

        hot = self._hot_source.hot() if self._hot_source is not None else self._hot
        rejudger = build_rejudger(payload.kind, self._repo, hot, self._resource_store)
        if rejudger is None:
            return TaskResult(False, error=f"「{enum_text(payload.kind)}」这一类还不能重审")
        scope = RejudgeScope(ids=payload.ids, metadata_ids=payload.metadata_ids)
        if payload.dry_run:  # (fork) 待审行很多时预估也放在任务里做 (只读)
            await self.report_progress(0, 1, "estimating")
            preview = await estimate_preview(self._repo, rejudger, payload, freeze=hot.reviews.rejudge_frozen_scope)
            await self.report_progress(1, 1, "done")
            return TaskResult(
                True, result=ReviewRejudgeResult(kind=payload.kind, task_id=get_task_id(), preview=preview)
            )
        ctx = RejudgeContext(repo=self._repo, hot=hot, task_id=get_task_id(), sync_nfo=payload.sync_nfo)
        if payload.preview_id is not None:  # (fork) 冻结范围: 逐行核对, 变动的行只跳过这一行
            saved = await self._repo.get_rejudge_preview(payload.preview_id)
            if saved is None or saved.kind != payload.kind.value:
                return await self._stale(payload.kind)
            frozen_run = await run_frozen(
                rejudger,
                ctx,
                saved.rows,
                rescrape_needed=payload.rescrape_needed,
                on_progress=self.report_progress,
            )
            logger.info(
                "review rejudge (frozen scope) done",
                kind=payload.kind.value,
                counts=frozen_run.counts,
                applied=frozen_run.applied,
                skipped_changed=frozen_run.skipped_changed,
            )
            return TaskResult(
                True,
                result=ReviewRejudgeResult(
                    kind=payload.kind,
                    counts=frozen_run.counts,
                    applied=frozen_run.applied,
                    held=frozen_run.held,
                    skipped_changed=frozen_run.skipped_changed,
                    skipped_ids=frozen_run.skipped_ids,
                    task_id=get_task_id(),
                    follow_up_task_ids=frozen_run.follow_up_task_ids,
                    log_ids=frozen_run.log_ids[:2000],
                ),
            )
        try:
            ran = await service.run(
                rejudger,
                ctx,
                scope,
                rescrape_needed=payload.rescrape_needed,
                on_progress=self.report_progress,
                expect_token=payload.token,
            )
        except ValueError as exc:
            if str(exc) == "预估已过期":
                return await self._stale(payload.kind)
            raise
        logger.info(
            "review rejudge done",
            kind=payload.kind.value,
            counts=ran.counts,
            applied=ran.applied,
            skipped_changed=ran.skipped_changed,
        )
        return TaskResult(
            True,
            result=ReviewRejudgeResult(
                kind=payload.kind,
                counts=ran.counts,
                applied=ran.applied,
                held=ran.held,
                skipped_changed=ran.skipped_changed,
                skipped_groups=ran.skipped_groups,
                task_id=get_task_id(),
                follow_up_task_ids=ran.follow_up_task_ids,
                log_ids=ran.log_ids[:2000],
            ),
        )
