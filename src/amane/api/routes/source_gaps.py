"""(fork) 「暂时找不到」的逐站记录与再试 (业务见 ``handlers/source_gaps.py``)."""

from fastapi import APIRouter, HTTPException

from ...db.models import Metadata
from ...handlers.source_gap_detail import film_records
from ...handlers.source_gaps import request_scan, retry_all, retry_film
from ...sources import runtime as sources_runtime
from ..deps import ConfigDep, RepoDep
from ..models.source_gaps import (
    NosourceRetryRequest,
    NosourceRetryResponse,
    NosourceScanResponse,
    SourceGapItem,
    SourceGapResource,
    SourceGapRetryRequest,
    SourceGapRetryResponse,
    SourceGapSite,
    SourceGapsResponse,
    SourceGapUrl,
)

router = APIRouter(tags=["source-gaps"])


async def _movie(repo: RepoDep, metadata_id: int) -> Metadata:
    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    return meta


@router.get("/metadata/{metadata_id}/source-gaps")
async def get_source_gaps(metadata_id: int, repo: RepoDep, config: ConfigDep) -> SourceGapsResponse:
    """这部片「暂时找不到 / 暂时失败」的各项: 每个站什么时间、怎么问的、得到什么; 只读, 现算."""
    meta = await _movie(repo, metadata_id)
    records = await film_records(
        repo,
        config.hot,
        meta,
        store=sources_runtime.get_store(),
        auto_retry_rescue=config.hot.scraping.rescue_auto_retry,
    )
    return SourceGapsResponse(
        items=[
            SourceGapItem(
                item=r.item,
                state=r.state,
                kind=r.kind,
                classified_at=r.classified_at,
                auto_retries=r.auto_retries,
                max_auto_retries=r.max_auto_retries,
                last_retry_at=r.last_retry_at,
                last_retry_cause=r.last_retry_cause,
                next_retry_at=r.next_retry_at,
                sites=[SourceGapSite.model_validate(s) for s in r.sites],
                urls=[SourceGapUrl.model_validate(u) for u in r.urls],
                resources=[SourceGapResource(name=n, status=s) for n, s in r.resources],
                unasked=r.unasked,
            )
            for r in records
        ]
    )


@router.post("/metadata/{metadata_id}/source-gaps/retry")
async def retry_source_gaps(
    metadata_id: int, body: SourceGapRetryRequest, repo: RepoDep, config: ConfigDep
) -> SourceGapRetryResponse:
    """立即排一个任务再问这部片缺的项 (点名全部候选站, 不整理)."""
    meta = await _movie(repo, metadata_id)
    items, sites = await retry_film(repo, config.hot, meta, body.items, store=sources_runtime.get_store())
    return SourceGapRetryResponse(items=items, sites=sites)


@router.post("/online-backfill/nosource/retry")
async def retry_all_source_gaps(body: NosourceRetryRequest, repo: RepoDep, config: ConfigDep) -> NosourceRetryResponse:
    """全部「暂时找不到」的片放回队里, 由定时检查按现有限速分批排; ``dry_run`` 只估请求数."""
    result = await retry_all(repo, config.hot, body.items, store=sources_runtime.get_store(), dry_run=body.dry_run)
    return NosourceRetryResponse(films=result.films, requests=result.requests)


@router.post("/online-backfill/nosource/rescan")
async def rescan_source_gaps(repo: RepoDep) -> NosourceScanResponse:
    """提交一次离线盘点."""
    return NosourceScanResponse(task_id=await request_scan(repo))
