"""身份治理 (rename/merge/delete/rules) 仍由 /facets/actor 处理."""

from datetime import UTC, datetime
from typing import Annotated, Literal, cast

import structlog
from fastapi import APIRouter, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field

from ...crawlers.actor import actor_registry
from ...db.actor_overview import OverviewSource, display_overview, display_tagline, overview_source, overview_status
from ...db.models import (
    # (fork)
    Actor,
    ActorOverviewFilter,
    ActorOverviewTranslation,
    ActorTaglineTranslation,
    FacetKind,
    OverviewTranslationStatus,
    SavedQueryEntity,
    TaskStatus,
    TaskType,
)
from ...db.repo_types import ActorBrowseItem, ActorBrowseParams, ActorPersonFields, WriteMode
from ...enums import MetadataField
from ...handlers import ActorOverviewTranslatePayload, ActorScrapePayload
from ...handlers.actor_refresh import ActorRefreshPayload, queue_actor_refresh  # (fork)
from ...handlers.actor_site_backfill import queue_site_backfill
from ...media import manual_crop_image
from ...media.content_check import ImageRejected
from ...media.user_import import import_upload
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ...undo import new_batch
from ...utils.collections import unique_ids
from ...utils.dates import normalize_partial_date
from ...utils.model import to_resp
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..human_only import require_approval  # (fork)
from ..models import (
    ActorBatchAction,
    ActorBatchRequest,
    ActorBatchResponse,
    # (fork)
    ActorFieldReviewResponse,
    ActorGenderBatchRequest,
    ActorGenderBatchResponse,
    # (fork)
    ActorIdentityRecordResponse,
    ActorIdentityResponse,
    ActorListResponse,
    ActorLocksRequest,
    ActorOverviewSourceResponse,
    ActorOverviewTranslationResponse,
    ActorRecomputeRequest,  # (fork)
    ActorRecomputeResponse,  # (fork)
    ActorResponse,
    ActorScrapeRequest,
    ActorSiteBackfillRequest,
    ActorSiteBackfillResponse,
    ActorUpdateRequest,
    ActorUserTagsRequest,
    CropAvatarRequest,
    TaskResponse,
    UserTagLinksResponse,
    UserTagResponse,
)
from ..models.actors import normalize_actor_locks
from ..support.actor_pages import snapshot_page_url, used_page_urls  # (fork)
from ..support.feature_tags import favorite_id_subquery, favorited_ids, intersect_id_subqueries
from ..support.performer_flag import flag_info  # (fork)
from ..support.undo_header import offer_undo
from .saved_queries import resolve_saved_query_id_subquery

logger = structlog.get_logger()

router = APIRouter(prefix="/actors", tags=["actors"])


def _from_browse(item: ActorBrowseItem) -> ActorResponse:
    """列表只填卡片/表格字段; 简介/别名/标签/源字典见详情."""
    return ActorResponse(
        id=item.id,
        name=item.name,
        count=item.count,
        gender=item.gender,
        birthday=item.birthday,
        birthplace=item.birthplace,
        height=item.height,
        bust=item.bust,
        waist=item.waist,
        hip=item.hip,
        cup=item.cup,
        image_urls=list(item.image_urls),
        updated_at=item.updated_at,
    )


# (fork)
def _status_filter(status: OverviewTranslationStatus | str | None) -> ActorOverviewFilter | None:
    return ActorOverviewFilter(str(status)) if status is not None else None


def _from_actor(
    actor: Actor,
    *,
    count: int,
    aliases: list[str] | None = None,
    user_tags: list[UserTagResponse] | None = None,
    include_raw: bool = False,
    # (fork)
    translation: ActorOverviewTranslation | None = None,
    tagline_row: ActorTaglineTranslation | None = None,
) -> ActorResponse:
    # (fork)
    """``overview`` 是显示值 (``display_overview``); 原文与来源在 ``overview_source``, 译文记录在 ``overview_translation``.

    ``translation`` 是仓储按原文哈希挑出的记录 (``live_overview_translations``), 与当前原文对应.
    """
    assert actor.id is not None
    # (fork)
    live = translation
    source = overview_source(actor) if include_raw else None
    return ActorResponse(
        id=actor.id,
        name=actor.name,
        count=count,
        aliases=list(aliases or []),
        user_tags=list(user_tags or []),
        gender=actor.gender,
        birthday=actor.birthday,
        birthplace=actor.birthplace,
        height=actor.height,
        bust=actor.bust,
        waist=actor.waist,
        hip=actor.hip,
        cup=actor.cup,
        overview=display_overview(actor, live),
        overview_translation_status=_status_filter(overview_status(actor.overview, [live] if live else [])),
        overview_source=_source_response(source),
        overview_translation=to_resp(ActorOverviewTranslationResponse, live) if live is not None else None,
        tagline=display_tagline(actor, tagline_row),
        tagline_original=actor.tagline,  # (fork) 鼠标提示里给原文
        image_urls=list(actor.image_urls or []),
        provider_ids=dict(actor.provider_ids or {}),
        source_urls=dict(actor.source_urls or {}),
        field_sources=dict(actor.field_sources or {}),
        raw=dict(actor.raw or {}) if include_raw else {},
        locked_fields=normalize_actor_locks(actor.locked_fields),
        # (fork)
        data_exhausted_at=actor.data_exhausted_at,
        updated_at=actor.updated_at,
    )


# (fork)
def _source_response(source: OverviewSource | None) -> ActorOverviewSourceResponse | None:
    if source is None:
        return None
    return ActorOverviewSourceResponse(
        text=source.text,
        kind=source.kind,
        site=source.site,
        url=source.url,
        lang=source.lang if source.lang in ("ja", "en", "zh") else None,
        fetched_at=_parse_time(source.fetched_at),
    )


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _actor_user_tags(repo: RepoDep, actor_id: int) -> list[UserTagResponse]:
    return [to_resp(UserTagResponse, tag) for tag in await repo.list_actor_user_tags(actor_id)]


async def _detail_response(repo: RepoDep, actor: Actor) -> ActorResponse:
    """详情全量响应: count / 别名 / 用户标签 / raw 均补齐.

    不含收藏态: 该字段三态, 只有列表与详情查询填它, 写接口原样回条目 (见 ActorResponse).
    """
    assert actor.id is not None
    item = await repo.get_facet(FacetKind.ACTOR, actor.id)
    count = item.count if item is not None else 0
    aliases = await repo.get_actor_aliases(actor.id)
    user_tags = await _actor_user_tags(repo, actor.id)
    translation = (await repo.live_overview_translations([actor])).get(actor.id)
    records = await repo.list_actor_identity_records(actor.id)  # (fork)
    return _from_actor(
        actor,
        count=count,
        aliases=aliases,
        user_tags=user_tags,
        include_raw=True,
        translation=translation,
        tagline_row=(await repo.tagline_translations([actor.tagline])).get(actor.tagline or ""),
    ).model_copy(update={"source_urls": used_page_urls(actor, {r.site: r.status for r in records})})  # (fork)


@router.get("")
async def list_actors(
    repo: RepoDep, config: ConfigDep, params: Annotated[ActorBrowseParams, Query()]
) -> ActorListResponse:
    id_subquery_sql = None
    if params.saved_query_id is not None:
        id_subquery_sql = await resolve_saved_query_id_subquery(repo, params.saved_query_id, SavedQueryEntity.ACTOR)
    if params.favorite:  # (fork) 只看收藏
        id_subquery_sql = intersect_id_subqueries(
            id_subquery_sql, await favorite_id_subquery(repo, config.hot, "actor")
        )
    items, total = await repo.browse_actors(params, id_subquery_sql=id_subquery_sql)
    favorites = await favorited_ids(repo, config.hot, [item.id for item in items], scope="actor")
    statuses = await repo.overview_statuses([item.id for item in items])
    responses = [
        _from_browse(item).model_copy(
            update={
                "is_favorite": item.id in favorites,
                "overview_translation_status": _status_filter(statuses.get(item.id)),
            }
        )
        for item in items
    ]
    flags = await repo.actor_performer_flags([item.id for item in items])  # (fork)
    responses = [
        r.model_copy(update={"performer_flag": flag_info(flags[r.id]) if r.id in flags else None}) for r in responses
    ]
    return ActorListResponse(items=responses, total=total)


class OverviewTranslateCountResponse(BaseModel):
    count: int = Field(description="「全部重新翻译」会处理的演员数 (有简介、不含手写的)")


@router.get("/overview-translate-count")
async def overview_translate_count(repo: RepoDep) -> OverviewTranslateCountResponse:
    """全部重新翻译的确认框用: 数量与任务实际处理的口径一致 (手写的简介不算)."""
    return OverviewTranslateCountResponse(count=len(await repo.list_overview_translate_candidates(include_done=True)))


@router.post("/site-backfill", status_code=202)
async def backfill_actor_sites(
    req: ActorSiteBackfillRequest, repo: RepoDep, config: ConfigDep
) -> ActorSiteBackfillResponse:
    """(fork) 对存量演员补抓指定的资料站 (新增 / 新启用的站会自动补一次, 这里用于手动再补; 站点限速与失败重试沿用各站设定).

    (fork) 只给程序 / 脚本用, 界面没有入口. 这个站期限内答过「没有」的不排.
    """
    known = set(actor_registry.sites())
    unknown = [site for site in req.sites if site not in known]
    if unknown:
        raise HTTPException(status_code=422, detail=f"不是演员资料来源: {', '.join(unknown)}")
    queued = await queue_site_backfill(
        repo,
        req.sites,
        only_with_works=req.only_with_works,
        miss_days=config.hot.actor_scraping.cache_max_age_days,  # (fork)
    )
    return ActorSiteBackfillResponse(queued=queued)


@router.post("/recompute", status_code=202)
async def recompute_actors(
    request: Request, req: ActorRecomputeRequest, repo: RepoDep, config: ConfigDep
) -> ActorRecomputeResponse:
    """(fork) 演员按当前规则离线重算: 每位排一条离线演员刮削 (只用库里各站快照, 不联网、不下图), 规则改了之后让存量跟上.

    (fork) 只给程序 / 脚本用, 界面没有入口.
    """
    if config.hot.facet_dedup.sync_nfo:  # (fork) 排的重算带 sync_nfo
        require_approval(request)
    queued = await queue_actor_refresh(
        repo, ActorRefreshPayload(only_with_works=req.only_with_works), group_id=None, offline=True, sync_nfo=True
    )
    return ActorRecomputeResponse(queued=queued)


@router.post("/batch/user-tags")
# (fork)
async def batch_actor_user_tags(req: ActorUserTagsRequest, repo: RepoDep, response: Response) -> UserTagLinksResponse:
    """把一组用户标签应用到一组演员; 未知标签 id 返回 404, 不存在的演员 id 计入 missing."""
    batch = new_batch()  # (fork)
    try:
        result = await repo.apply_actor_user_tags(req.ids, req.user_tag_ids, action=req.action, batch=batch)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    logger.info(
        "actor user tags applied",
        action=req.action,
        changed=result.changed,
        unchanged=result.unchanged,
        missing=result.missing,
    )
    # (fork)
    offer_undo(response, batch, result.changed)
    return UserTagLinksResponse(changed=result.changed, unchanged=result.unchanged, missing=result.missing)


@router.post("/batch/gender")
# (fork)
async def batch_actor_gender(
    req: ActorGenderBatchRequest, repo: RepoDep, response: Response
) -> ActorGenderBatchResponse:
    """批量写入性别; 写入字段与单条 PATCH 一样自动加锁, 不存在的演员 id 计入 missing."""
    batch = new_batch()  # (fork)
    updated, missing = await repo.batch_set_actor_gender(req.ids, req.gender, batch=batch)
    logger.info("actor gender batch updated", updated=updated, missing=missing)
    offer_undo(response, batch, updated)
    return ActorGenderBatchResponse(updated=updated, missing=missing)


@router.post("/batch")
# (fork)
async def batch_actors(
    req: ActorBatchRequest, repo: RepoDep, config: ConfigDep, response: Response
) -> ActorBatchResponse:
    """对一批演员执行同一动作; 单个事务; 不存在的 id 计入 missing 而不报 404.

    收藏写入配置 ``feature_tags.favorite`` 名的用户标签, 由服务端现解析名称, 调用方不读配置.
    ``clear_person`` 清空人物档案并解除全部锁 (保留 name / gender).
    """
    ids = unique_ids(req.ids)
    skipped = len(req.ids) - len(ids)
    batch = new_batch()  # (fork)
    match req.action:
        case ActorBatchAction.FAVORITE | ActorBatchAction.UNFAVORITE:
            result = await repo.apply_feature_user_tag(
                ids,
                name=config.hot.feature_tags.favorite,
                action="attach" if req.action == ActorBatchAction.FAVORITE else "detach",
                scope="actor",
                # (fork)
                batch=batch,
            )
            logger.info(
                "actor batch favorite",
                action=req.action,
                changed=result.changed,
                unchanged=result.unchanged,
                missing=result.missing,
            )
            # (fork)
            offer_undo(response, batch, result.changed)
            return ActorBatchResponse(
                changed=result.changed,
                unchanged=result.unchanged,
                missing=result.missing,
                skipped=skipped,
            )
        case ActorBatchAction.CLEAR_PERSON:
            # (fork)
            cleared, missing = await repo.batch_clear_actor_person(ids, batch=batch)
            logger.info("actor person batch cleared", cleared=cleared, missing=missing)
            offer_undo(response, batch, cleared)  # (fork)
            return ActorBatchResponse(cleared=cleared, missing=missing, skipped=skipped)


@router.get("/{actor_id}")
async def get_actor(actor_id: int, repo: RepoDep, config: ConfigDep) -> ActorResponse:
    item = await repo.get_facet(FacetKind.ACTOR, actor_id)
    actor = await repo.get_actor(actor_id)
    if item is None or actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    response = await _detail_response(repo, actor)
    favorites = await favorited_ids(repo, config.hot, [actor_id], scope="actor")
    flag = (await repo.actor_performer_flags([actor_id])).get(actor_id)  # (fork)
    return response.model_copy(
        update={"is_favorite": actor_id in favorites, "performer_flag": flag_info(flag) if flag is not None else None}
    )


@router.get("/{actor_id}/identity")
async def get_actor_identity(actor_id: int, repo: RepoDep) -> ActorIdentityResponse:
    """演员各站点结果的身份核对判定与依据、多来源取值无法定论的待审行 (只读)."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    records = await repo.list_actor_identity_records(actor_id)
    reviews = await repo.list_actor_field_reviews(actor_id=actor_id)
    return ActorIdentityResponse(
        records=[
            to_resp(ActorIdentityRecordResponse, record).model_copy(
                update={"source_url": snapshot_page_url(actor.raw, record.site)}  # (fork)
            )
            for record in records
        ],
        reviews=[to_resp(ActorFieldReviewResponse, review) for review in reviews],
    )


@router.patch("/{actor_id}")
async def update_actor(actor_id: int, req: ActorUpdateRequest, repo: RepoDep) -> ActorResponse:
    """更新演员规范人物字段 (不含 name/raw/field_sources); 写入字段自动加锁."""
    updates = cast("ActorPersonFields", req.model_dump(exclude_unset=True))
    if not updates:
        raise HTTPException(status_code=422, detail="没有需要修改的字段")
    if "birthday" in updates:
        raw_bday = updates["birthday"]
        if raw_bday is None or (isinstance(raw_bday, str) and not raw_bday.strip()):
            updates["birthday"] = None
        elif isinstance(raw_bday, str):
            # (fork)
            normalized = normalize_partial_date(raw_bday)
            if normalized is None:
                # (fork)
                raise HTTPException(
                    status_code=422, detail="生日必须为 YYYY-MM-DD (只知道年份 / 年月时写 YYYY / YYYY-MM)"
                )
            updates["birthday"] = normalized
        else:
            # (fork)
            raise HTTPException(status_code=422, detail="生日必须为 YYYY-MM-DD (只知道年份 / 年月时写 YYYY / YYYY-MM)")
    actor = await repo.update_actor(actor_id, mode=WriteMode.MANUAL, **updates)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    return await _detail_response(repo, actor)


@router.put("/{actor_id}/locks")
async def set_actor_locks(actor_id: int, req: ActorLocksRequest, repo: RepoDep) -> ActorResponse:
    """整体替换锁定字段集合."""
    actor = await repo.set_actor_locks(actor_id, req.fields)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    logger.info("actor locks updated", actor_id=actor_id, fields=[str(field) for field in req.fields])
    return await _detail_response(repo, actor)


@router.post("/{actor_id}/clear-person", deprecated=True)
async def clear_actor_person(actor_id: int, repo: RepoDep) -> ActorResponse:
    """已弃用: 改用 `POST /actors/batch` 的 `clear_person` 动作用单元素列表 (只回计数).

    (fork) 只给程序 / 脚本用, 界面没有入口.
    """
    actor = await repo.clear_actor_person(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    logger.info("actor person cleared", actor_id=actor_id)
    return await _detail_response(repo, actor)


@router.post("/{actor_id}/crop-avatar")
async def crop_actor_avatar(
    actor_id: int,
    req: CropAvatarRequest,
    repo: RepoDep,
    runtime: RuntimeDep,
) -> ActorResponse:
    """从当前主图 (image_urls[0]) 按像素框裁切头像, 结果前插为主图并保留原图.

    先按 EXIF 转正、再顺时针旋转 ``req.rotation``, 框相对旋转后的图像.
    """
    actor = await repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    image_urls = list(actor.image_urls or [])
    if not image_urls:
        raise HTTPException(status_code=400, detail="无头像图可裁切")

    box = (req.left, req.top, req.right, req.bottom)
    try:
        cropped_url = await manual_crop_image(
            image_urls[0],
            box,
            runtime.resource_store,
            runtime.web_client,
            runtime.config.hot,
            runtime.config.cold.data_dir,
            subject="头像",
            rotation=req.rotation,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    updated = await repo.update_actor(
        actor_id, mode=WriteMode.MANUAL, image_urls=list(dict.fromkeys([cropped_url, *image_urls]))
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    logger.info("actor avatar cropped", actor_id=actor_id, box=box, rotation=req.rotation, image_url=cropped_url)
    return await _detail_response(repo, updated)


# (fork)
@router.post("/{actor_id}/image")
async def import_actor_image(
    actor_id: int,
    file: Annotated[UploadFile, File(description="图片文件")],
    repo: RepoDep,
    runtime: RuntimeDep,
) -> ActorResponse:
    """手动导入头像 (本 fork): 存为用户原件, 前插为主图并加用户锁, 原有的图保留在后面."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    try:
        url = await import_upload(runtime.resource_store, file, kind="actor")
    except ImageRejected as e:
        raise HTTPException(status_code=400, detail={"code": e.code, "message": str(e)}) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    updated = await repo.update_actor(
        actor_id, mode=WriteMode.MANUAL, image_urls=list(dict.fromkeys([url, *(actor.image_urls or [])]))
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    logger.info("actor image imported", actor_id=actor_id, image_url=url)
    return await _detail_response(repo, updated)


@router.post("/{actor_id}/scrape", status_code=202, deprecated=True)
# (fork)
async def scrape_actor(
    actor_id: int, request: Request, repo: RepoDep, config: ConfigDep, req: ActorScrapeRequest | None = None
) -> TaskResponse:
    """已弃用: 改用 `POST /tasks/batch/submit` 的单元素 `actor_scrape` 提交."""
    actor = await repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    body = req or ActorScrapeRequest()
    if config.hot.facet_dedup.sync_nfo:  # (fork)
        require_approval(request)
    task = await repo.create_task(
        task_type=TaskType.ACTOR_SCRAPE,
        payload=ActorScrapePayload(
            actor_id=actor_id, use_cache=body.use_cache, ask_javdb=True, sync_nfo=True, recheck_misses=True
        ),  # (fork) javdb 按需: 手动重刮要问
    )
    logger.info("actor scrape task created", actor_id=actor_id, task_id=task.id)
    return to_resp(TaskResponse, task)


@router.post("/{actor_id}/translate-overview", status_code=202)
async def translate_actor_overview(
    actor_id: int,
    repo: RepoDep,
    config: ConfigDep,
    force_lang: Annotated[Literal["ja", "en"] | None, Query(description="按日文 / 英文翻译, 覆盖来源语言判定")] = None,
) -> TaskResponse:
    """重新翻译该演员的简介 (不重新抓取; 跳过译文缓存). 批量请提交 ``actor_overview_translate`` 任务.

    幂等: 该演员已有排队中 / 运行中的翻译任务时返回那个任务, 不重复入队.
    简介为空、是用户手写并加锁的文字 (锁只防重刮覆盖原文, 不挡翻译)、大模型翻译未启用时返回 409.
    """
    actor = await repo.get_actor(actor_id)
    if actor is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    if not (actor.overview or "").strip():
        raise HTTPException(status_code=409, detail="该演员没有简介")
    source = overview_source(actor)
    if source is not None and source.kind == "manual":
        raise HTTPException(status_code=409, detail="简介是手写的, 不翻译")
    hot = config.hot
    if not hot.llm.enabled or not hot.llm.api_key or MetadataField.PLOT not in hot.llm.translate_fields:
        raise HTTPException(status_code=409, detail="大模型翻译未启用 (或简介不在翻译字段内)")
    if hot.scraping.field_language.get(MetadataField.PLOT) is None:
        raise HTTPException(status_code=409, detail="没有设置简介的目标语言")
    # 只复用还在排队、且同样是重新翻译的任务: 已经在跑的可能已处理过这个演员, 刮削后继的 (force=false) 不跳过缓存.
    for task in await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.ACTOR_OVERVIEW_TRANSLATE]):
        payload = task.payload or {}
        if (
            payload.get("actor_ids") == [actor_id]
            and payload.get("force_lang") == force_lang
            and (payload.get("force") or force_lang is not None)
        ):
            return to_resp(TaskResponse, task)
    task = await repo.create_task(
        task_type=TaskType.ACTOR_OVERVIEW_TRANSLATE,
        payload=ActorOverviewTranslatePayload(actor_ids=[actor_id], force=True, force_lang=force_lang),
        priority=interactive_priority(config.hot, TaskType.ACTOR_OVERVIEW_TRANSLATE),  # (fork) 交互任务提档
    )
    logger.info("actor overview translate task created", actor_id=actor_id, task_id=task.id)
    return to_resp(TaskResponse, task)
