"""系列补全: 系列作品清单与每部作品相对本地库的状态. 刷新与「刮削成资料」走 ``/tasks`` 的提交入口.

作品的封面与剧照由刷新任务缓存到数据目录 (``media/series_catalog_cache.py``), 本路由的 ``/images`` 直出.
"""

import asyncio
from collections import Counter
from typing import Annotated, Literal, TypedDict
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from ...crawlers.series_facets import WorkFormat, WorkSource
from ...crawlers.series_facts import sort_release  # (fork)
from ...db.models import SeriesWorkKind, SeriesWorkStatus, TaskType
from ...db.repos import LibraryCover, LibraryInfo, SeriesCatalogDetail, SeriesCatalogSummary
from ...db.repos.series_catalog_query import (
    SeriesCatalogQuery,
    SeriesGapFilter,
    SeriesKindFilter,
    SeriesSortField,
    kind_counts,
    sort_summaries,
)
from ...db.repos.series_catalog_query import matches as matches_summary
from ...db.repos.series_catalogs import CatalogView, is_kind_unsure
from ...db.repos.series_unlisted import site_listing  # (fork)
from ...downloads.briefs import build_briefs
from ...forum.codes import number_key
from ...handlers import SeriesRefreshPayload
from ...media.series_catalog_cache import SERIES_CATALOG_DIRNAME, SeriesCatalogImageCache
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.downloads import DownloadBrief
from ..models.series_catalogs import (
    SeriesActorHint,
    SeriesActorHintsResponse,
    SeriesAlertCountResponse,
    SeriesAlertItem,
    SeriesAlertsResponse,
    SeriesCatalogCounts,
    SeriesCatalogCover,
    SeriesCatalogDetailResponse,
    SeriesCatalogFormats,
    SeriesCatalogItem,
    SeriesCatalogListResponse,
    SeriesCatalogSeries,
    SeriesCatalogSources,
    SeriesFormatsRequest,
    SeriesGapsResponse,
    SeriesImageStatus,
    SeriesSeenRequest,
    SeriesSeenResponse,
    SeriesSeriesSubscriptionRequest,
    SeriesSourcesRequest,
    SeriesSubscriptionRequest,
    SeriesSubscriptionResponse,
    SeriesWorkActorHints,
    SeriesWorkEdition,
    SeriesWorkItem,
    SeriesWorkKindRequest,
    SeriesWorkKindResponse,
    UnresolvedSeriesItem,
)

router = APIRouter(prefix="/series-catalogs", tags=["series-catalogs"])
_PREFIX = "/api/series-catalogs/images"


def get_image_cache(runtime: RuntimeDep) -> SeriesCatalogImageCache:
    """只读用: 不带下载客户端."""
    return SeriesCatalogImageCache(runtime.resource_store.data_dir / SERIES_CATALOG_DIRNAME, None)


ImagesDep = Annotated[SeriesCatalogImageCache, Depends(get_image_cache)]


class _ImageFields(TypedDict):
    image_status: SeriesImageStatus
    cover_local: str | None
    still_urls: list[str]


def _image_fields(images: SeriesCatalogImageCache, number: str) -> _ImageFields:
    status, cached = images.status(number)
    base = f"{_PREFIX}/{quote(number, safe='')}"
    if cached is None or status != "cached":
        return _ImageFields(image_status=status, cover_local=None, still_urls=[])
    return _ImageFields(
        image_status=status,
        cover_local=f"{base}/{cached.cover}",
        still_urls=[f"{base}/{name}" for name in cached.stills],
    )


def _counts(
    counts: Counter[SeriesWorkStatus],
    new: int,
    total: int,
    limited: int,
    limited_kinds: Counter[SeriesWorkKind] | None = None,
    unsure: int = 0,
) -> SeriesCatalogCounts:
    return SeriesCatalogCounts(
        owned=counts[SeriesWorkStatus.OWNED],
        metadata_only=counts[SeriesWorkStatus.METADATA_ONLY],
        missing=counts[SeriesWorkStatus.MISSING],
        new=new,
        total=total,
        limited=limited,
        limited_kinds=dict(limited_kinds or {}),
        unsure=unsure,
    )


def _formats(view: CatalogView) -> SeriesCatalogFormats:
    facet = view.formats
    return SeriesCatalogFormats(
        counts=facet.counts, shown=[kind for kind in WorkFormat if kind in facet.shown], chosen=facet.chosen
    )


def _sources(view: CatalogView) -> SeriesCatalogSources:
    facet = view.sources
    return SeriesCatalogSources(
        counts=facet.counts, shown=[kind for kind in WorkSource if kind in facet.shown], chosen=facet.chosen
    )


def _summary_item(
    summary: SeriesCatalogSummary,
    covers: list[SeriesCatalogCover] | None = None,
    latest: list[SeriesCatalogCover] | None = None,
) -> SeriesCatalogItem:
    catalog = summary.catalog
    assert catalog.id is not None
    return SeriesCatalogItem(
        id=catalog.id,
        dmm_series_id=catalog.dmm_series_id,
        name=catalog.name,
        series=[SeriesCatalogSeries(id=s.id, name=s.name) for s in summary.series],
        counts=_counts(
            summary.counts, summary.new, summary.total, summary.limited, summary.limited_kinds, summary.unsure
        ),
        refreshed_at=catalog.refreshed_at,
        error=catalog.refresh_error,
        subscribed=catalog.subscribed_at is not None,
        subscribed_at=catalog.subscribed_at,
        covers=covers or [],
        latest_covers=latest or [],
        formats=_formats(summary.view),
        sources=_sources(summary.view),
        mgstage_series=catalog.mgstage_series,
    )


async def _page_covers(
    repo: RepoDep, images: SeriesCatalogImageCache, page: list[SeriesCatalogSummary]
) -> dict[int, list[SeriesCatalogCover]]:
    """(fork) 当前页各清单代表作候选的图: 片库有同号影片用它的封面与剧照, 否则读刷新时缓存的图 (同作品清单的取图口径)."""
    works = {s.catalog.id: s.covers for s in page if s.catalog.id is not None and s.covers}
    numbers = [w.number for covers in works.values() for w in covers]
    library = await repo.library_covers_by_number(numbers)
    uncached = [n for n in numbers if (o := library.get(n.upper())) is None or o.cover_url is None]
    fields = await asyncio.to_thread(_image_fields_batch, images, uncached)
    out: dict[int, list[SeriesCatalogCover]] = {}
    for catalog_id, covers in works.items():
        out[catalog_id] = []
        for work in covers:
            owned = library.get(work.number.upper())
            image = fields.get(work.number) or _no_images()
            out[catalog_id].append(
                SeriesCatalogCover(
                    number=work.number,
                    cover_url=work.cover_url,
                    library_cover_url=owned.cover_url if owned else None,
                    library_still_urls=owned.still_urls if owned else [],
                    image_status=image["image_status"],
                    cover_local=image["cover_local"],
                    still_urls=image["still_urls"],
                )
            )
    return out


async def _page_latest(repo: RepoDep, page: list[SeriesCatalogSummary]) -> dict[int, list[SeriesCatalogCover]]:
    """(fork) 当前页各清单关联的本地系列在片库里最新发行的至多 4 部 (一张清单挂几个系列时合起来排)."""
    films = await repo.latest_series_films([s.name for summary in page for s in summary.series])
    out: dict[int, list[SeriesCatalogCover]] = {}
    for summary in page:
        found = [film for s in summary.series for film in films.get(s.name, [])]
        if summary.catalog.id is None or not found:
            continue
        found.sort(key=lambda film: (film.release or "", film.metadata_id), reverse=True)
        out[summary.catalog.id] = [
            SeriesCatalogCover(
                number=film.number,
                cover_url=None,
                library_cover_url=film.cover_url,
                library_still_urls=list(film.still_urls),
                image_status="pending",
                cover_local=None,
                still_urls=[],
            )
            for film in found[:4]
        ]
    return out


def _image_fields_batch(images: SeriesCatalogImageCache, numbers: list[str]) -> dict[str, _ImageFields]:
    """整批读 ``info.json`` (同步小文件读, 调用方放进线程)."""
    return {number: _image_fields(images, number) for number in numbers}


def _no_images() -> _ImageFields:
    return _ImageFields(image_status="pending", cover_local=None, still_urls=[])


def _detail_response(
    detail: SeriesCatalogDetail,
    image_fields: dict[str, _ImageFields],
    library: dict[str, LibraryCover],
    *,
    include_hidden: bool = True,
    briefs: dict[str, DownloadBrief] | None = None,
    flags: dict[str, LibraryInfo] | None = None,
    discarded: bool | None = None,
) -> SeriesCatalogDetailResponse:
    catalog = detail.catalog
    assert catalog.id is not None
    # (fork) 计数只算显示的画面形态与来源网站; works 仍全给, 页面按 formats.shown / sources.shown 过滤
    counted = [row for row in detail.works if detail.view.visible(row.work.title, site_listing(row.work))]
    regular = [row for row in counted if not row.limited]
    counts: Counter[SeriesWorkStatus] = Counter(
        row.status for row in regular if row.status is not SeriesWorkStatus.MISSING or row.work.in_source
    )
    return SeriesCatalogDetailResponse(
        id=catalog.id,
        dmm_series_id=catalog.dmm_series_id,
        name=catalog.name,
        series=[SeriesCatalogSeries(id=s.id, name=s.name) for s in detail.series],
        counts=_counts(
            counts,
            sum(1 for row in regular if row.work.is_new),
            len(regular),
            len(counted) - len(regular),
            Counter(
                SeriesWorkKind.EDITION if row.work.kind is SeriesWorkKind.ORIGINAL else row.work.kind
                for row in counted
                if row.limited
            ),
            sum(1 for row in regular if is_kind_unsure(row.work)),
        ),
        refreshed_at=catalog.refreshed_at,
        error=catalog.refresh_error,
        subscribed=catalog.subscribed_at is not None,
        subscribed_at=catalog.subscribed_at,
        formats=_formats(detail.view),
        sources=_sources(detail.view),
        mgstage_series=catalog.mgstage_series,
        works=[
            SeriesWorkItem(
                id=row.work.id or 0,
                number=row.work.number,
                content_id=row.work.content_id,
                title=row.work.title,
                release=row.work.release,
                official_release=row.work.official_release,
                library_release=owned.release if (owned := library.get(row.work.number.upper())) else None,
                sort_date=sort_release(row.work.release, row.work.official_release),
                cover_url=row.work.cover_url,
                metadata_id=owned.metadata_id if (owned := library.get(row.work.number.upper())) else None,
                library_cover_url=owned.cover_url if owned else None,
                library_still_urls=owned.still_urls if owned else [],
                **(image_fields.get(row.work.number) or _no_images()),
                actors=row.work.actors,
                status=row.status,
                is_new=row.work.is_new,
                in_source=row.work.in_source,
                unlisted=row.unlisted,
                limited=row.limited,
                kind=row.work.kind,
                kind_source=row.work.kind_source,
                kind_of=row.work.kind_of,
                kind_reason=row.work.kind_reason,
                edition_of=row.edition.base if row.edition else None,
                edition_form=row.edition.form if row.edition else None,
                other_editions=[
                    SeriesWorkEdition(
                        number=other.number, content_id=other.content_id, title=other.title, form=edition.form
                    )
                    for other, edition in row.other_editions
                ],
                format=row.format,
                sources=[source for source in WorkSource if source in row.sources],
                discarded=bool((info := (flags or {}).get(number_key(row.work.number))) and info.discarded),
                archived=bool((info := (flags or {}).get(number_key(row.work.number))) and info.archived),
                cloud_only=bool((info := (flags or {}).get(number_key(row.work.number))) and info.cloud_only),
                download=(briefs or {}).get(number_key(row.work.number)),
            )
            for row in detail.works
            if (include_hidden or not row.limited)
            and (  # (fork) 只看 / 不看已弃置; 计数不变
                discarded is None
                or bool((mark := (flags or {}).get(number_key(row.work.number))) and mark.discarded) is discarded
            )
        ],
    )


@router.get("")
async def list_series_catalogs(
    repo: RepoDep,
    images: ImagesDep,
    q: Annotated[
        str | None, Query(description="搜索: 日文系列名、本地系列名 (含中文)、DMM 系列 ID; 空白分词, 每个词都要命中")
    ] = None,
    kinds: Annotated[
        list[SeriesKindFilter] | None,
        Query(
            description="只要清单里有这些种类 (original 正片 / edition / compilation / reissue / split / unsure 拿不准) 的作品; 不给不按种类筛"
        ),
    ] = None,
    gap: Annotated[
        SeriesGapFilter | None, Query(description="has_gap 有没有的作品; complete 全齐 (有作品且没缺口)")
    ] = None,
    subscribed: Annotated[bool | None, Query(description="已订阅 / 未订阅")] = None,
    has_new: Annotated[bool | None, Query(description="有 / 没有未读的新片")] = None,
    has_error: Annotated[bool | None, Query(description="最近一次刷新失败 / 没失败")] = None,
    sort: Annotated[SeriesSortField, Query(description="排序列; default 为缺口多的在前")] = "default",
    order: Annotated[Literal["asc", "desc"], Query()] = "asc",
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SeriesCatalogListResponse:
    query = SeriesCatalogQuery(
        q=q,
        kinds=frozenset(kinds) if kinds else None,
        gap=gap,
        subscribed=subscribed,
        has_new=has_new,
        has_error=has_error,
        sort=sort,
        descending=order == "desc",
    )
    summaries = await repo.list_series_catalog_summaries()
    unresolved = await repo.list_unresolved_series()
    matched = sort_summaries([s for s in summaries if matches_summary(s, query)], query)
    page = matched[offset : offset + limit]
    covers = await _page_covers(repo, images, page)
    latest = await _page_latest(repo, page)  # (fork)
    return SeriesCatalogListResponse(
        items=[
            _summary_item(summary, covers.get(summary.catalog.id), latest.get(summary.catalog.id))
            if summary.catalog.id is not None
            else _summary_item(summary)
            for summary in page
        ],
        total=len(matched),
        all_total=len(summaries),
        filtered_ids=[s.catalog.id for s in matched if s.catalog.id is not None],
        kind_counts=kind_counts(summaries, query),
        unresolved=[
            UnresolvedSeriesItem(
                series=SeriesCatalogSeries(id=row.series.id, name=row.series.name),
                error=row.error,
                checked_at=row.checked_at,
            )
            for row in unresolved
        ],
    )


async def _catalog_response(
    catalog_id: int,
    repo: RepoDep,
    images: ImagesDep,
    config: ConfigDep,
    *,
    include_hidden: bool,
    discarded: bool | None = None,
) -> SeriesGapsResponse:
    detail = await repo.get_series_catalog_detail(catalog_id)
    if detail is None:
        return SeriesGapsResponse(catalog=None, unresolved_reason=None)
    library = await repo.library_covers_by_number([row.work.number for row in detail.works])
    # 片库里已有的作品用影片封面, 不读它们的缓存 info.json; 片库没封面的照缓存流程走.
    cached_numbers = [
        row.work.number
        for row in detail.works
        if (owned := library.get(row.work.number.upper())) is None or owned.cover_url is None
    ]
    fields = await asyncio.to_thread(_image_fields_batch, images, cached_numbers)
    # (fork) 加入下载: 每部作品的弃置标记与下载请求摘要 (卡片角标 / 按钮用)
    briefs, flags = await build_briefs(repo, [row.work.number for row in detail.works], config.hot.forum)
    return SeriesGapsResponse(
        catalog=_detail_response(
            detail,
            fields,
            library,
            include_hidden=include_hidden,
            briefs=briefs,
            flags=flags,
            discarded=discarded,
        ),
        unresolved_reason=None,
    )


@router.get("/by-catalog/{catalog_id}")
async def get_series_catalog(
    catalog_id: int,
    repo: RepoDep,
    images: ImagesDep,
    config: ConfigDep,
    include_hidden: Annotated[bool, Query(description="同 by-series")] = True,
    discarded: Annotated[bool | None, Query(description="同 by-series")] = None,
) -> SeriesGapsResponse:
    """按清单取详情 (fork): 没有本地系列关联的清单 (孤儿清单) 也能进详情页."""
    if await repo.get_series_catalog(catalog_id) is None:
        raise HTTPException(status_code=404, detail="清单不存在")
    return await _catalog_response(catalog_id, repo, images, config, include_hidden=include_hidden, discarded=discarded)


@router.get("/by-catalog/{catalog_id}/actor-hints")
async def get_series_actor_hints(catalog_id: int, repo: RepoDep) -> SeriesActorHintsResponse:
    """(fork) 一览没给演员的作品, 按演员库里各站作品表推测的演员. 每次现算 (要扫全部演员的作品表, 约一两秒), 所以不并进清单详情."""
    if await repo.get_series_catalog(catalog_id) is None:
        raise HTTPException(status_code=404, detail="清单不存在")
    hints = await repo.series_actor_hints(catalog_id)
    return SeriesActorHintsResponse(
        items=[
            SeriesWorkActorHints(
                number=number,
                actors=[SeriesActorHint(name=actor.name, sites=actor.sites) for actor in found.actors],
                agreed=found.agreed,
            )
            for number, found in hints.items()
        ]
    )


@router.get("/by-series/{series_id}")
async def get_series_catalog_by_series(
    series_id: int,
    repo: RepoDep,
    images: ImagesDep,
    config: ConfigDep,
    include_hidden: Annotated[
        bool, Query(description="是否带上非正片 (分割版、合集、重发、各种版本); 不带时 works 只有正片, counts 不变")
    ] = True,
    discarded: Annotated[
        bool | None, Query(description="(fork) true 只要已弃置的作品, false 不要; 不传都给. counts 不变")
    ] = None,
) -> SeriesGapsResponse:
    if await repo.get_series_ref(series_id) is None:
        raise HTTPException(status_code=404, detail="系列不存在")
    catalog_id = await repo.get_series_catalog_id(series_id)
    if catalog_id is None:
        return SeriesGapsResponse(catalog=None, unresolved_reason=await repo.get_series_link_error(series_id))
    return await _catalog_response(catalog_id, repo, images, config, include_hidden=include_hidden, discarded=discarded)


@router.put("/works/{work_id}/kind")
async def set_series_work_kind(work_id: int, req: SeriesWorkKindRequest, repo: RepoDep) -> SeriesWorkKindResponse:
    """人工改作品种类 (记为人工分类, 之后自动分类不覆盖); ``kind`` 为空撤销人工分类."""
    work = await repo.set_series_work_kind(work_id, req.kind, req.original)
    if work is None:
        raise HTTPException(status_code=404, detail="作品不存在")
    return SeriesWorkKindResponse(
        id=work_id, kind=work.kind, kind_source=work.kind_source, kind_of=work.kind_of, kind_reason=work.kind_reason
    )


@router.put("/{catalog_id}/formats")
async def set_series_catalog_formats(catalog_id: int, req: SeriesFormatsRequest, repo: RepoDep) -> None:
    """(fork) 记住这个清单显示哪些画面形态 (2D / VR); ``formats`` 为 null 撤销, 回到每次打开时显示部数多的一种."""
    if not await repo.set_series_catalog_formats(catalog_id, req.formats):
        raise HTTPException(status_code=404, detail="清单不存在")


@router.put("/{catalog_id}/sources")
async def set_series_catalog_sources(catalog_id: int, req: SeriesSourcesRequest, repo: RepoDep) -> None:
    """(fork) 记住这个清单显示哪些来源网站 (DMM / MGSTAGE); ``sources`` 为 null 撤销, 回到每次打开时显示部数多的一个."""
    if not await repo.set_series_catalog_sources(catalog_id, req.sources):
        raise HTTPException(status_code=404, detail="清单不存在")


@router.post("/seen")
async def mark_series_works_seen(req: SeriesSeenRequest, repo: RepoDep) -> SeriesSeenResponse:
    """清除「新」标记. 作品本身与状态不变."""
    if req.catalog_ids is not None and req.work_ids is not None:
        raise HTTPException(status_code=422, detail="catalog_ids 与 work_ids 不能同时指定")
    if req.catalog_ids is None and req.work_ids is None:  # (fork) 没给不当「全部」
        raise HTTPException(status_code=422, detail="要给出 catalog_ids 或 work_ids")
    return SeriesSeenResponse(cleared=await repo.mark_series_works_seen(req.catalog_ids, req.work_ids))


@router.post("/subscription")
async def set_series_catalogs_subscription(req: SeriesSubscriptionRequest, repo: RepoDep) -> SeriesSubscriptionResponse:
    """订阅 / 取消订阅若干清单. 订阅的清单随每周刷新检查新片."""
    return SeriesSubscriptionResponse(
        changed=await repo.set_series_catalogs_subscribed(req.catalog_ids, req.subscribed)
    )


@router.post("/by-series/{series_id}/subscription")
async def set_series_subscription(
    series_id: int, req: SeriesSeriesSubscriptionRequest, repo: RepoDep, config: ConfigDep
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
    task = await repo.create_task_unless_same_active(  # (fork) 查与建同一事务
        TaskType.SERIES_REFRESH,
        SeriesRefreshPayload(series_id=series_id, subscribe=True),
        same=("series_id", "subscribe"),
        priority=interactive_priority(config.hot, TaskType.SERIES_REFRESH),  # (fork) 交互任务提档
    )
    return SeriesSubscriptionResponse(changed=0, task_id=task.id)


@router.get("/alerts")
async def list_series_alerts(
    repo: RepoDep,
    images: ImagesDep,
    config: ConfigDep,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SeriesAlertsResponse:
    """订阅的系列里新出现、本地还没有的作品."""
    alerts, total = await repo.list_series_alerts(limit=limit, offset=offset)
    fields = await asyncio.to_thread(_image_fields_batch, images, [a.work.number for a in alerts])
    briefs, _flags = await build_briefs(repo, [a.work.number for a in alerts], config.hot.forum)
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
                official_release=a.work.official_release,
                cover_url=a.work.cover_url,
                **fields[a.work.number],
                first_seen_at=a.work.first_seen_at,
                download=briefs.get(number_key(a.work.number)),
            )
            for a in alerts
        ],
        total=total,
    )


@router.get("/alerts/count")
async def count_series_alerts(repo: RepoDep) -> SeriesAlertCountResponse:
    return SeriesAlertCountResponse(unread=await repo.count_series_alerts())


@router.get("/images/{number}/{name}", response_class=FileResponse)
async def get_series_work_image(number: str, name: str, images: ImagesDep) -> FileResponse:
    """缓存到本地的作品封面 / 剧照; 只直出该作品 ``info.json`` 列着的文件."""
    path = await asyncio.to_thread(images.file, number, name)  # (fork, Q248) 读磁盘不占事件循环
    if path is None:
        raise HTTPException(status_code=404, detail="没有缓存这张图")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})
