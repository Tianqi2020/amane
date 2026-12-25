"""SOURCES_PAGES_CHECK: 页面原文对账 (只写任务结果). 口径与各类结果见 ``sources/pages_check.py``.

(fork) 载荷带 ``rescrape`` 时, 核对完把缺口影片作为后继排单站刮削 (与任务完成同一事务)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from ..db.models import TaskStatus, TaskType
from ..observability.recorder import get_task_id
from ..parsing import ContentType
from ..sources import runtime as sources_runtime
from ..sources.pages_check import CATEGORIES, PagesCheckReport, check_pages, remember_report
from .models import (
    PagesCheckItemRow,
    PagesCheckRescrapeSpec,
    ScrapePayload,
    SourcesPagesCheckPayload,
    SourcesPagesCheckResult,
)
from .protocol import FollowupTask, TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["SourcesPagesCheckHandler"]

ITEMS_PER_CATEGORY = 500


class SourcesPagesCheckHandler(TaskHandler[SourcesPagesCheckPayload, SourcesPagesCheckResult]):
    def __init__(self, repo: Repository) -> None:
        super().__init__(payload_t=SourcesPagesCheckPayload, result_t=SourcesPagesCheckResult)
        self._repo = repo  # (fork) 按站补抓用

    async def _rescrape_followups(self, spec: PagesCheckRescrapeSpec, report: PagesCheckReport) -> list[FollowupTask]:
        """(fork) 缺口影片 → 单站刮削后继: 同一部片只排一次, 已有排队 / 运行中刮削的番号跳过, 最多 ``limit`` 部;
        暂停处理中的不排 (后继不像批量建任务那样过滤, 这里先滤)."""
        ids: list[int] = []
        seen: set[int] = set()
        for item in report.items:
            if item.subject_kind == "movie" and item.metadata_id is not None and item.metadata_id not in seen:
                seen.add(item.metadata_id)
                ids.append(item.metadata_id)
        held = await self._repo.held_metadata_ids(ids)  # 先去掉暂停处理的, 不让它们占 ``limit``
        ids = [i for i in ids if i not in held]
        active = {
            (str(t.payload.get("number")), str(t.payload.get("variant") or ""))
            for t in await self._repo.find_tasks(
                task_types=[TaskType.SCRAPE], statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING]
            )
        }
        base = spec.site.split(":", 1)[0]
        payloads: list[dict[str, object]] = []
        owners: list[int] = []
        for metadata_id in ids:
            if len(payloads) >= spec.limit:
                break
            meta = await self._repo.get_metadata(metadata_id)
            if meta is None or (meta.number, meta.variant or "") in active:
                continue
            payloads.append(
                ScrapePayload(
                    number=meta.number,
                    content_type=ContentType(meta.content_type),
                    variant=meta.variant or "",
                    fresh_sites=[base],
                    only_sites=[base],
                    no_organize=True,
                ).model_dump(mode="json")
            )
            owners.append(metadata_id)
        kept = {id(p) for p in await self._repo.drop_held_scrapes(payloads)}
        return [
            FollowupTask(key=f"scrape:{owner}", task_type=TaskType.SCRAPE, payload=p)
            for owner, p in zip(owners, payloads, strict=True)
            if id(p) in kept
        ]

    async def handle(self, payload: SourcesPagesCheckPayload) -> TaskResult[SourcesPagesCheckResult]:
        store = sources_runtime.get_store()
        if store is None:
            return TaskResult(False, error="来源库未启用")
        await self.report_progress(0, 0, "pages_check")
        # 全量计数一遍; 明细每类各取前 500 条 (每类单独跑一遍过滤太慢, 这里一遍取全再按类截断)
        spec = payload.rescrape
        if spec is None:
            report = await check_pages(store, limit=None)
            task_id = get_task_id()
            if task_id is not None:
                remember_report(task_id, report)  # 明细翻页直接用这份, 不重跑
            followups = []
        else:  # (fork) 计数仍是全量, 明细只含要补抓的类与站, 所以不缓存给翻页用
            report = await check_pages(store, category=spec.category, site=spec.site, limit=None)
            followups = await self._rescrape_followups(spec, report)
            logger.info(
                "pages check rescrape submitted", site=spec.site, category=spec.category, submitted=len(followups)
            )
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
                rescrape_submitted=None if spec is None else len(followups),
            ),
            followups=followups,
        )
