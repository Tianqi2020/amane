"""系列补全: 系列作品清单与每部作品相对本地库的状态. 刷新与「刮削成资料」走 ``/tasks`` 的提交入口."""

from collections import Counter

from fastapi import APIRouter, HTTPException

from ...db.models import SeriesWorkStatus
from ...db.repos import SeriesCatalogDetail, SeriesCatalogSummary
from ..deps import RepoDep
from ..models.series_catalogs import (
    SeriesCatalogCounts,
    SeriesCatalogDetailResponse,
    SeriesCatalogItem,
    SeriesCatalogListResponse,
    SeriesCatalogSeries,
    SeriesGapsResponse,
    SeriesSeenRequest,
    SeriesSeenResponse,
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
    return SeriesSeenResponse(cleared=await repo.mark_series_works_seen(req.catalog_ids))
