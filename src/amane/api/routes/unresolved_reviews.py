"""落盘前确认: 汇总整理时会被搁置的未决项, 以及封面待审的处理."""

import asyncio
import pathlib
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from ...app.runtime import AppRuntime
from ...db.models import (
    ImageReview,
    ImageReviewKind,
    ImageReviewResolution,
    ImageReviewStatus,
    Metadata,
    TaskType,
    UnresolvedKind,
)
from ...db.repo_types import WriteMode
from ...db.repos import ActorFieldAlreadyResolved, ImageAlreadyResolved, ImageReviewRow
from ...db.repos.unresolved import ReleaseFilter, UnresolvedItem
from ...db.repository import Repository
from ...handlers.actor_organize_followup import count_organize_released, requeue_organize_released
from ...handlers.unresolved import enabled_kinds
from ...media.file_type import detect_media_type, is_image_mime
from ...media.pipeline import crop_poster_from_cover
from ...media.resource_store import internal_url_hash
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.unresolved_reviews import (
    ActorFieldResolveResponse,
    ImageCandidate,
    ImageReviewAction,
    ImageReviewItem,
    ImageReviewListResponse,
    ImageReviewResolveRequest,
    ImageReviewResolveResponse,
    UnresolvedFilm,
    UnresolvedItemResponse,
    UnresolvedListResponse,
    UnresolvedReleaseFilter,
    UnresolvedReleaseRequest,
    UnresolvedReleaseResponse,
    UnresolvedReleaseState,
    UnresolvedRequeueResponse,
    UnresolvedSummaryResponse,
    UnresolvedUnreleaseResponse,
)
from ..support.media_type import media_type_and_headers

logger = structlog.get_logger()


def item_key_of(item: UnresolvedItem) -> tuple[str, str]:
    return (item.kind.value, item.key)


router = APIRouter(prefix="/reviews", tags=["reviews"])


@router.get("/unresolved")
async def list_unresolved(
    repo: RepoDep,
    config: ConfigDep,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    release: Annotated[UnresolvedReleaseFilter | None, Query(description="只看被挡的 / 已人工放行的")] = None,
) -> UnresolvedListResponse:
    """有未决项的影片 (按番号排序, 分页) 与顶部汇总; 只算 ``nfo.gate_disabled_kinds`` 以外会挡落盘的类别."""
    kinds = enabled_kinds(config.hot)
    summary, page, total = await repo.unresolved_overview(
        kinds, offset=offset, limit=limit, release=ReleaseFilter(release.value) if release else None
    )
    states = await repo.organize_gate_states([row[0] for row in page], kinds)
    films = []
    for metadata_id, number, title in page:
        state = states.get(metadata_id)
        items = state.items if state else []
        new = {item_key_of(i) for i in state.new_items} if state else set()
        override = state.override if state else None
        films.append(
            UnresolvedFilm(
                metadata_id=metadata_id,
                number=number,
                title=title,
                items=[
                    UnresolvedItemResponse(
                        kind=item.kind,
                        detail=item.detail,
                        tab=item.tab,
                        ref_id=item.ref_id,
                        subject=item.subject,
                        after_release=item_key_of(item) in new,
                    )
                    for item in items
                ],
                release=(
                    UnresolvedReleaseState.NONE
                    if override is None
                    else UnresolvedReleaseState.RELEASED
                    if state and state.released
                    else UnresolvedReleaseState.REOPENED
                ),
                release_note=override.note if override else "",
                released_at=override.created_at if override else None,
            )
        )
    return UnresolvedListResponse(
        summary=UnresolvedSummaryResponse(
            blocked_films=summary.blocked_films,
            released_films=summary.released_films,
            ready_films=summary.ready_films,
            by_kind=summary.by_kind,
            gate_kinds=sorted(kinds, key=lambda k: list(UnresolvedKind).index(k)),
        ),
        films=films,
        total=total,
    )


@router.post("/unresolved/release")
async def release_unresolved(
    req: UnresolvedReleaseRequest, repo: RepoDep, config: ConfigDep
) -> UnresolvedReleaseResponse:
    """人工放行 (单部或多选): 记下这些片当前的未决项, 整理时不再搁置; 放行后出现新的未决项就照样挡下."""
    released, skipped = await repo.release_organize_gate(req.metadata_ids, enabled_kinds(config.hot), req.note)
    return UnresolvedReleaseResponse(released=released, skipped=skipped)


@router.delete("/unresolved/release/{metadata_id}")
async def unrelease_unresolved(metadata_id: int, repo: RepoDep) -> UnresolvedUnreleaseResponse:
    """撤销放行: 这部片的未决项重新挡落盘."""
    if not await repo.unrelease_organize_gate(metadata_id):
        raise HTTPException(status_code=404, detail="这部片没有放行记录")
    return UnresolvedUnreleaseResponse(metadata_id=metadata_id)


@router.post("/unresolved/requeue-organize")
async def requeue_organize(
    repo: RepoDep,
    config: ConfigDep,
    runtime: RuntimeDep,
    dry_run: Annotated[bool, Query(description="默认只数会排多少, 不排队; 真排须显式 false 并带 confirm=true")] = True,
    confirm: Annotated[bool, Query(description="真排 (dry_run=false) 的确认; 只给用户在界面上点确认框后传")] = False,
) -> UnresolvedRequeueResponse:
    """重新整理已放行的片 (用户手动发起): 上次整理被待审项挡下、没整理过、现在门槛已放行 (改了设置或人工放行) 的文件排整理.

    不限开了自动整理的库; 排进去的任务照常受 ``worker.held_types`` 约束, 已排队的不重复排. 默认 ``dry_run=true`` 只数不排; 真排须 ``dry_run=false&confirm=true`` (前端确认框之后才传).
    排整理只由用户本人发起: 任何线程、脚本都不得调用真排, 预演可以调."""
    held = runtime.worker.is_paused or TaskType.ORGANIZE in config.hot.worker.held_types
    if dry_run:
        files, films = await count_organize_released(repo, config.hot)
        return UnresolvedRequeueResponse(queued_files=files, films=films, organize_held=held, dry_run=True)
    if not confirm:
        raise HTTPException(status_code=422, detail="真排整理须带 confirm=true (只由用户在界面确认后发起)")
    queued = await requeue_organize_released(repo, config.hot)
    return UnresolvedRequeueResponse(queued_files=queued, organize_held=held)


@router.post("/actor-field/{review_id}/resolve")
async def resolve_actor_field_review(review_id: int, repo: RepoDep) -> ActorFieldResolveResponse:
    """确认演员字段待审「保留库里现值」: 结案并记下时间; 之后的演员刮削候选没变就不重开这一行."""
    try:
        row = await repo.resolve_actor_field_review(review_id)
    except ActorFieldAlreadyResolved as e:
        raise HTTPException(status_code=409, detail="这条演员字段待审已处理") from e
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条演员字段待审")
    return ActorFieldResolveResponse(id=review_id, status=row.status.value)


def _image_item(row: ImageReviewRow) -> ImageReviewItem:
    review = row.review
    assert review.id is not None
    return ImageReviewItem(
        id=review.id,
        metadata_id=review.metadata_id,
        number=row.number,
        title=row.title,
        kind=review.kind,
        status=review.status,
        resolution=review.resolution,
        reason=review.reason,
        candidates=[ImageCandidate.model_validate(c) for c in review.candidates],
        chosen_url=review.chosen_url,
        note=review.note,
        updated_at=review.updated_at,
    )


@router.get("/images")
async def list_image_reviews(
    repo: RepoDep,
    status: ImageReviewStatus | None = ImageReviewStatus.PENDING,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ImageReviewListResponse:
    rows, total = await repo.page_image_reviews(status=status, metadata_id=metadata_id, offset=offset, limit=limit)
    return ImageReviewListResponse(items=[_image_item(row) for row in rows], total=total)


LOCAL_IMAGE_MAX_BYTES = 40 * 1024 * 1024
"""本地已有图片的读取上限 (封面 / 剧照远小于此; 防止读到异常大的文件)."""


def _local_image_file(path_text: str, roots: list[str]) -> pathlib.Path:
    """候选里记的本地图路径 → 可读的图片文件; 不在库根目录下、不是图片、读不到都抛 ``HTTPException``.

    路径来自库里存的审核行 (不由请求给出); 仍按真实路径 (``resolve``, 跟随符号链接与 ``..``) 核对必须落在某个库根目录之内,
    并按内容判定为图片. 只读, 不写盘."""
    try:
        resolved = pathlib.Path(path_text).resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="本地图片不存在或读不到") from exc
    inside = False
    for root in roots:
        try:
            if resolved.is_relative_to(pathlib.Path(root).resolve(strict=True)):
                inside = True
                break
        except OSError, ValueError:
            continue
    if not inside:
        raise HTTPException(status_code=403, detail="只能读取库目录下的图片")
    if not resolved.is_file() or not is_image_mime(detect_media_type(resolved)):
        raise HTTPException(status_code=415, detail="不是图片文件")
    if resolved.stat().st_size > LOCAL_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="图片文件过大")
    return resolved


@router.get("/images/{review_id}/local", response_class=FileResponse)
async def image_review_local_file(review_id: int, repo: RepoDep) -> FileResponse:
    """图片待审里「本地已有」那张图的内容 (``role=local`` 的候选): 浏览器打不开服务器上的本地 / UNC 路径, 由这里只读返回.

    路径取自库里存的审核行, 不接受请求给的路径; 只回放库根目录下、按内容判定为图片的文件, 读不到 404, 在库外 403."""
    review = await repo.get_image_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="审核行不存在")
    path_text = next((str(c.get("url") or "") for c in review.candidates if c.get("role") == "local"), "")
    if not path_text:
        raise HTTPException(status_code=404, detail="这条审核没有本地图片")
    roots = [library.path for library in await repo.list_libraries()]
    path = await asyncio.to_thread(_local_image_file, path_text, roots)
    media_type, headers = media_type_and_headers(path)
    headers["Cache-Control"] = "no-cache"
    return FileResponse(path=path, media_type=media_type, headers=headers)


def _chosen(review: ImageReview, url: str | None) -> str:
    if not url:
        raise HTTPException(status_code=422, detail="选定封面要给出候选的网址")
    allowed = {c.get("url") for c in review.candidates if c.get("role") != "local"}
    if url not in allowed:
        raise HTTPException(status_code=422, detail="这个网址不在候选里")
    return url


def _urls_of_site(metadata: Metadata, site: str, field: str) -> set[str]:
    """来源站 ``site`` 的各份快照里给过的这个字段的网址 (快照键如 ``r18dev:zh_cn`` 按冒号前的站名算)."""
    found: set[str] = set()
    for key, snapshot in (metadata.raw or {}).items():
        if key.split(":", 1)[0] == site and isinstance(snapshot, dict):
            urls = snapshot.get(field)
            if isinstance(urls, list):
                found.update(u for u in urls if isinstance(u, str))
    return found


async def _apply_chosen_cover(repo: Repository, runtime: AppRuntime, review: ImageReview, url: str) -> None:
    """把选定的封面写进影片 (锁定封面字段), 并让海报跟着新封面走.

    海报: 当场用新封面按设置的比例裁出来 (沿用刮削时的裁切条件: 开着裁切、类型允许、封面是封套图; 不满足就不裁也不锁), 手动写入并锁定, 之后重刮 (打码还原后会自动重刮) 也不会换回旧封面裁的; 当场裁不了
    (图取不到等) 时, 退而丢掉旧封面派生的内部海报和与原主选封面同站的外链海报 (它们大概率也是错的), 不加锁, 重刮时封面
    锁着就用库里这张封面来裁 (见 ``ScrapeHandler``)."""
    metadata = await repo.get_metadata(review.metadata_id)
    if metadata is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    old_primary_site = next((str(c.get("site") or "") for c in review.candidates if c.get("role") == "primary"), "")
    rest = [u for u in metadata.thumb_urls if u != url]
    await repo.update_metadata(review.metadata_id, mode=WriteMode.MANUAL, thumb_urls=[url, *rest])
    poster: str | None = None
    try:
        poster = await crop_poster_from_cover(
            url, runtime.resource_store, runtime.web_client, runtime.config.hot, metadata.content_type
        )
    except Exception:
        logger.warning("crop poster from chosen cover failed", metadata_id=review.metadata_id, exc_info=True)
    if poster is not None:
        await repo.update_metadata(review.metadata_id, mode=WriteMode.MANUAL, poster_urls=[poster])
        return
    wrong = _urls_of_site(metadata, old_primary_site, "poster_urls") if old_primary_site else set()
    posters = [u for u in metadata.poster_urls if internal_url_hash(u) is None and u not in wrong]
    if posters != metadata.poster_urls:
        await repo.update_metadata(review.metadata_id, mode=WriteMode.AUTO, poster_urls=posters)


@router.post("/images/{review_id}/resolve")
async def resolve_image_review(
    review_id: int, req: ImageReviewResolveRequest, repo: RepoDep, runtime: RuntimeDep
) -> ImageReviewResolveResponse:
    """选定一张封面 (写进影片并锁定封面字段, 海报按新封面重裁), 或保持现状 / 保留本地图; 都结案.

    先在事务里认领这条待审 (还是待审才行, 并发的第二次得 409; 认领后是仍挡落盘的「处理中」), 再写影片数据, 最后结案; 写影片失败就把这条重开."""
    review = await repo.get_image_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="没有这条封面待审")
    if review.status is not ImageReviewStatus.PENDING:
        raise HTTPException(status_code=409, detail="这条封面待审已处理")
    local_kind = review.kind is ImageReviewKind.LOCAL_DIFFERS
    if req.action is ImageReviewAction.KEEP_LOCAL and not local_kind:
        raise HTTPException(status_code=422, detail="只有「与已有图片不同」可以选保留本地图")
    if req.action is ImageReviewAction.KEEP and local_kind:
        raise HTTPException(status_code=422, detail="「与已有图片不同」要选「用新图」或「保留本地图」")
    url = _chosen(review, req.url) if req.action is ImageReviewAction.CHOOSE else None
    resolution = {
        ImageReviewAction.CHOOSE: ImageReviewResolution.CHOSEN,
        ImageReviewAction.KEEP_LOCAL: ImageReviewResolution.KEEP_LOCAL,
        ImageReviewAction.KEEP: ImageReviewResolution.KEPT,
    }[req.action]
    try:
        if url is None:
            row = await repo.settle_image_review(review_id, resolution)
        else:
            # 选定封面: 先认领 (记成仍挡落盘的「处理中」), 写完影片数据再结案; 写失败退回待审.
            claimed = await repo.claim_image_review(review_id, url)
            if claimed is not None:
                try:
                    await _apply_chosen_cover(repo, runtime, review, url)
                    row = await repo.finish_image_review(review_id)
                except BaseException:
                    await repo.reopen_image_review(review_id)
                    raise
            else:
                row = None
    except ImageAlreadyResolved as e:
        raise HTTPException(status_code=409, detail="这条封面待审已处理") from e
    if row is None:  # 认领 / 结案时这条已不在 (影片被删、级联删除)
        raise HTTPException(status_code=404, detail="封面待审不存在")
    return ImageReviewResolveResponse(id=review_id, status=row.status, resolution=row.resolution)
