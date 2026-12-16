"""SOURCES_PAGES_CHECK: 页面原文对账 (只读; 只写任务结果). 口径与五类结果见 ``sources/pages_check.py``."""

from __future__ import annotations

from ..observability.recorder import get_task_id
from ..sources import runtime as sources_runtime
from ..sources.pages_check import CATEGORIES, check_pages, remember_report
from .models import PagesCheckItemRow, SourcesPagesCheckPayload, SourcesPagesCheckResult
from .protocol import TaskHandler, TaskResult

__all__ = ["SourcesPagesCheckHandler"]

ITEMS_PER_CATEGORY = 500


class SourcesPagesCheckHandler(TaskHandler[SourcesPagesCheckPayload, SourcesPagesCheckResult]):
    def __init__(self) -> None:
        super().__init__(payload_t=SourcesPagesCheckPayload, result_t=SourcesPagesCheckResult)

    async def handle(self, payload: SourcesPagesCheckPayload) -> TaskResult[SourcesPagesCheckResult]:
        store = sources_runtime.get_store()
        if store is None:
            return TaskResult(False, error="来源库未启用")
        await self.report_progress(0, 0, "pages_check")
        # 全量计数一遍; 明细每类各取前 500 条 (每类单独跑一遍过滤太慢, 这里一遍取全再按类截断)
        report = await check_pages(store, limit=None)
        task_id = get_task_id()
        if task_id is not None:
            remember_report(task_id, report)  # 明细翻页直接用这份, 不重跑
        per_category: dict[str, int] = dict.fromkeys(CATEGORIES, 0)
        items: list[PagesCheckItemRow] = []
        for item in report.items:
            if per_category[item.category] >= ITEMS_PER_CATEGORY:
                continue
            per_category[item.category] += 1
            items.append(
                PagesCheckItemRow(
                    category=item.category,
                    site_key=item.site_key,
                    subject_kind=item.subject_kind,
                    subject_key=item.subject_key,
                    snapshot_id=item.snapshot_id,
                    metadata_id=item.metadata_id,
                    page_sha256=item.page_sha256,
                    url=item.url,
                )
            )
        return TaskResult(
            True,
            result=SourcesPagesCheckResult(
                totals=report.totals(),
                by_site={c: dict(sorted(report.counts[c].items())) for c in CATEGORIES},
                items=items,
                pages_without_store=report.pages_without_store,
            ),
        )
