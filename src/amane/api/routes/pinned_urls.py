"""(fork) 按指定网址刮削: 查看、指定、取消影片某个站的详情页网址 (业务见 ``aggregate/pinned.py``).

指定只改第二层的记录, 不动快照与元数据; 用户随后重刮这部片才生效 (界面上提示).
"""

from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, HTTPException, Response

from ...aggregate.pinned import snapshot_is_pinned_page
from ...crawlers.site_roles import builtin_descriptors
from ...db.models import Metadata
from ...db.pinned_url_models import PinnedSourceUrl
from ...handlers.pinned_urls import check_pinned_url, pinnable_sites
from ..deps import ConfigDep, RepoDep
from ..models.pinned_urls import PinnedUrlItem, PinnedUrlRequest, PinnedUrlsResponse

router = APIRouter(prefix="/metadata", tags=["metadata"])


async def _metadata(repo: RepoDep, metadata_id: int) -> Metadata:
    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        raise HTTPException(status_code=404, detail=f"影片 {metadata_id} 不存在")
    return meta


def _route(config: ConfigDep, meta: Metadata) -> list[str]:
    return [str(site) for site in config.hot.scraping.content_routes.get(meta.content_type, ())]


def _in_use(raw: Mapping[str, Any] | None, row: PinnedSourceUrl) -> bool:
    snapshots = raw or {}
    return any(
        isinstance(snap, Mapping) and key.split(":", 1)[0] == row.site and snapshot_is_pinned_page(snap, row.url)
        for key, snap in snapshots.items()
    )


def _item(meta: Metadata, row: PinnedSourceUrl) -> PinnedUrlItem:
    return PinnedUrlItem(
        site=row.site, url=row.url, created_at=row.created_at, updated_at=row.updated_at, in_use=_in_use(meta.raw, row)
    )


@router.get("/{metadata_id}/pinned-urls")
async def list_pinned_urls(metadata_id: int, repo: RepoDep, config: ConfigDep) -> PinnedUrlsResponse:
    """这部片指定过详情页的站, 以及路由里还能指定的站."""
    meta = await _metadata(repo, metadata_id)
    rows = await repo.list_pinned_urls(metadata_id)
    return PinnedUrlsResponse(
        items=[_item(meta, row) for row in rows],
        pinnable_sites=pinnable_sites(_route(config, meta), builtin_descriptors()),
    )


@router.put("/{metadata_id}/pinned-urls/{site}")
async def set_pinned_url(
    metadata_id: int, site: str, body: PinnedUrlRequest, repo: RepoDep, config: ConfigDep
) -> PinnedUrlItem:
    """指定 (或改) 这部片在 ``site`` 上的详情页; 网址不是该站的页面、该站不在路由里或没有详情页时 400."""
    meta = await _metadata(repo, metadata_id)
    url = body.url.strip()
    site_config = config.hot.scraping.site_config.get(site)
    error = check_pinned_url(
        site,
        url,
        route=_route(config, meta),
        descriptors=builtin_descriptors(),
        base_url_override=site_config.base_url if site_config is not None else None,
    )
    if error is not None:
        raise HTTPException(status_code=400, detail=error)
    return _item(meta, await repo.set_pinned_url(metadata_id, site, url))


@router.delete("/{metadata_id}/pinned-urls/{site}", status_code=204)
async def delete_pinned_url(metadata_id: int, site: str, repo: RepoDep) -> Response:
    """取消指定; 这个站下次刮削恢复按番号搜索."""
    await _metadata(repo, metadata_id)
    if not await repo.delete_pinned_url(metadata_id, site):
        raise HTTPException(status_code=404, detail=f"{site} 没有指定网址")
    return Response(status_code=204)
