"""系列补全: 系列作品清单与每部作品相对本地库的状态. 刷新与「刮削成资料」走 ``/tasks`` 的提交入口."""

from collections import Counter
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ...db.models import SeriesWorkStatus, TaskStatus, TaskType
from ...db.repos import SeriesCatalogDetail, SeriesCatalogSummary
from ...handlers import SeriesRefreshPayload
from ..deps import RepoDep
from ..models.series_catalogs import (
    SeriesAlertCountResponse,
    SeriesAlertItem,
    SeriesAlertsResponse,
    SeriesCatalogCounts,
    SeriesCatalogDetailResponse,
    SeriesCatalogItem,
    SeriesCatalogListResponse,
    SeriesCatalogSeries,
    SeriesGapsResponse,
    SeriesSeenRequest,
    SeriesSeenResponse,
    SeriesSeriesSubscriptionRequest,
    SeriesSubscriptionRequest,
    SeriesSubscriptionResponse,
    SeriesWorkItem,
    UnresolvedSeriesItem,
)

router = APIRouter(prefix="/series-catalogs", tags=["series-catalogs"])


def _counts(counts: Counter[SeriesWorkStatus], new: int, total: int, limited: int) -> SeriesCatalogCounts:
    return SeriesCatalogCounts(
        owned=counts[SeriesWorkStatus.OWNED],
        metadata_only=counts[SeriesWorkStatus.METADATA_ONLY],
        missing=counts[SeriesWorkStatus.MISSING],
        new=new,
        total=total,
        limited=limited,
    )


def _summary_item(summary: SeriesCatalogSummary) -> SeriesCatalogItem:
    catalog = summary.catalog
    assert catalog.id is not None
    return SeriesCatalogItem(
        id=catalog.id,
        dmm_series_id=catalog.dmm_series_id,
        name=catalog.name,
        series=[SeriesCatalogSeries(id=s.id, name=s.name) for s in summary.series],
        counts=_counts(summary.counts, summary.new, summary.total, summary.limited),
        refreshed_at=catalog.refreshed_at,
        error=catalog.refresh_error,
        subscribed=catalog.subscribed_at is not None,
        subscribed_at=catalog.subscribed_at,
    )


def _detail_response(detail: SeriesCatalogDetail) -> SeriesCatalogDetailResponse:
    catalog = detail.catalog
    assert catalog.id is not None
    regular = [row for row in detail.works if not row.limited]
    counts: Counter[SeriesWorkStatus] = Counter(
        row.status for row in regular if row.status is not SeriesWorkStatus.MISSING or row.work.in_source
    )
    return SeriesCatalogDetailResponse(
        id=catalog.id,
        dmm_series_id=catalog.dmm_series_id,
        name=catalog.name,
        series=[SeriesCatalogSeries(id=s.id, name=s.name) for s in detail.series],
        counts=_counts(
            counts, sum(1 for row in regular if row.work.is_new), len(regular), len(detail.works) - len(regular)
        ),
        refreshed_at=catalog.refreshed_at,
        error=catalog.refresh_error,
        subscribed=catalog.subscribed_at is not None,
        subscribed_at=catalog.subscribed_at,
        works=[
            SeriesWorkItem(
                number=row.work.number,
                content_id=row.work.content_id,
                title=row.work.title,
                release=row.work.release,
                cover_url=row.work.cover_url,
                actors=row.work.actors,
                status=row.status,
                is_new=row.work.is_new,
                in_source=row.work.in_source,
                limited=row.limited,
            )
            for row in detail.works
        ],
    )


@router.get("")
async def list_series_catalogs(repo: RepoDep) -> SeriesCatalogListResponse:
    summaries = await repo.list_series_catalog_summaries()
    unresolved = await repo.list_unresolved_series()
    return SeriesCatalogListResponse(
        items=[_summary_item(summary) for summary in summaries],
        unresolved=[
            UnresolvedSeriesItem(
                series=SeriesCatalogSeries(id=row.series.id, name=row.series.name),
                error=row.error,
                checked_at=row.checked_at,
            )
            for row in unresolved
        ],
    )


@router.get("/by-series/{series_id}")
async def get_series_catalog_by_series(series_id: int, repo: RepoDep) -> SeriesGapsResponse:
    if await repo.get_series_ref(series_id) is None:
        raise HTTPException(status_code=404, detail="系列不存在")
    catalog_id = await repo.get_series_catalog_id(series_id)
    if catalog_id is None:
        return SeriesGapsResponse(catalog=None, unresolved_reason=await repo.get_series_link_error(series_id))
    detail = await repo.get_series_catalog_detail(catalog_id)
    return SeriesGapsResponse(catalog=_detail_response(detail) if detail is not None else None, unresolved_reason=None)


@router.post("/seen")
async def mark_series_works_seen(req: SeriesSeenRequest, repo: RepoDep) -> SeriesSeenResponse:
    """清除「新」标记. 作品本身与状态不变."""
    if req.catalog_ids is not None and req.work_ids is not None:
        raise HTTPException(status_code=422, detail="catalog_ids 与 work_ids 不能同时指定")
    return SeriesSeenResponse(cleared=await repo.mark_series_works_seen(req.catalog_ids, req.work_ids))


@router.post("/subscription")
async def set_series_catalogs_subscription(req: SeriesSubscriptionRequest, repo: RepoDep) -> SeriesSubscriptionResponse:
    """订阅 / 取消订阅若干清单. 订阅的清单随每周刷新检查新片."""
    return SeriesSubscriptionResponse(
        changed=await repo.set_series_catalogs_subscribed(req.catalog_ids, req.subscribed)
    )


@router.post("/by-series/{series_id}/subscription")
async def set_series_subscription(
    series_id: int, req: SeriesSeriesSubscriptionRequest, repo: RepoDep
) -> SeriesSubscriptionResponse:
    """按本地系列订阅. 还没有清单时, 订阅会提交一个「查找该系列并订阅」的刷新任务; 取消订阅则无事可做."""
    if await repo.get_series_ref(series_id) is None:
        raise HTTPException(status_code=404, detail="系列不存在")
    catalog_id = await repo.get_series_catalog_id(series_id)
    if catalog_id is not None:
        return SeriesSubscriptionResponse(
            changed=await repo.set_series_catalogs_subscribed([catalog_id], req.subscribed)
        )
    if not req.subscribed:
        return SeriesSubscriptionResponse(changed=0)
    active = await repo.find_tasks(
        statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.SERIES_REFRESH]
    )
    for task in active:
        if task.payload.get("series_id") == series_id and task.payload.get("subscribe"):
            return SeriesSubscriptionResponse(changed=0, task_id=task.id)
    task = await repo.create_task(TaskType.SERIES_REFRESH, SeriesRefreshPayload(series_id=series_id, subscribe=True))
    return SeriesSubscriptionResponse(changed=0, task_id=task.id)


@router.get("/alerts")
async def list_series_alerts(
    repo: RepoDep, limit: Annotated[int, Query(ge=1, le=1000)] = 200, offset: Annotated[int, Query(ge=0)] = 0
) -> SeriesAlertsResponse:
    """订阅的系列里新出现、本地还没有的作品."""
    alerts, total = await repo.list_series_alerts(limit=limit, offset=offset)
    return SeriesAlertsResponse(
        items=[
            SeriesAlertItem(
                id=a.work.id or 0,
                catalog_id=a.catalog_id,
                catalog_name=a.catalog_name,
                series=[SeriesCatalogSeries(id=s.id, name=s.name) for s in a.series],
                number=a.work.number,
                title=a.work.title,
                release=a.work.release,
                cover_url=a.work.cover_url,
                first_seen_at=a.work.first_seen_at,
            )
            for a in alerts
        ],
        total=total,
    )


@router.get("/alerts/count")
async def count_series_alerts(repo: RepoDep) -> SeriesAlertCountResponse:
    return SeriesAlertCountResponse(unread=await repo.count_series_alerts())
