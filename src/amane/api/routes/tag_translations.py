"""标签译名表: 查看原文与译名, 改译名时库里的影片与 NFO 跟着改."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query, Request

from ...db.models import FacetKind, SortOrder, TagTranslation
from ...db.repos.genre_changes import LOG_TRANSLATION  # (fork)
from ...db.review_sort import TagTranslationSortField
from ...handlers.genre_canon import GenreCanonService  # (fork)
from ...parsing.genre_canon import Outcome  # (fork)
from ..deps import ConfigDep, RepoDep
from ..models.tag_translations import (
    TagTranslationItem,
    TagTranslationListResponse,
    TagTranslationUpdateRequest,
    TagTranslationUpdateResponse,
)
from ..support.change_log import request_actor  # (fork)
from ..support.facet_sync import submit_change_sync

logger = structlog.get_logger()

router = APIRouter(prefix="/tag-translations", tags=["tag-translations"])


def _item(row: TagTranslation) -> TagTranslationItem:
    assert row.id is not None
    return TagTranslationItem(
        id=row.id,
        source=row.source,
        translated=row.translated,
        target_lang=row.target_lang,
        manual=row.manual,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("")
async def list_tag_translations(
    repo: RepoDep,
    search: Annotated[str | None, Query(description="按原文或译名搜索")] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    sort: TagTranslationSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> TagTranslationListResponse:
    rows, total = await repo.list_tag_translations(search=search, offset=offset, limit=limit, sort=sort, order=order)
    return TagTranslationListResponse(items=[_item(row) for row in rows], total=total)


@router.patch("/{translation_id}")
async def update_tag_translation(
    translation_id: int, req: TagTranslationUpdateRequest, repo: RepoDep, config: ConfigDep, request: Request
) -> TagTranslationUpdateResponse:
    """改译名并置为手动. 库里用旧译名的标签换成新译名 (新译名已存在则合并), 并同步受影响影片的 NFO."""
    old = await repo.get_tag_translation(translation_id)
    if old is not None:  # (fork) 类别表有结论的标签以类别表为准, 改译名不生效
        service = GenreCanonService(repo, old.target_lang, [], record_unknown=False)
        if (await service.canonicalizer()).decide(old.source).outcome in (Outcome.MAPPED, Outcome.KEPT, Outcome.ATTR):
            raise HTTPException(status_code=409, detail="这个原文在类别表里已有结论, 要改叫法请改类别显示名")
    try:
        change = await repo.set_tag_translation(translation_id, req.translated)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if change is None:
        raise HTTPException(status_code=404, detail="译名不存在")
    assert old is not None
    await repo.record_genre_change(  # (fork)
        LOG_TRANSLATION,
        request_actor(request),
        old.source,
        {"id": translation_id, "translated": change.old, "manual": change.old_manual},
        {"id": translation_id, "translated": change.item.translated, "manual": change.item.manual},
    )
    sync: list[int] = []
    changed = 0
    if change.facet is not None:
        changed = len(change.facet.changes)
        sync = await submit_change_sync(repo, config, FacetKind.TAG, change.facet)
    logger.info("tag translation updated", translation_id=translation_id, changed_metadata=changed, nfo_sync_tasks=sync)
    return TagTranslationUpdateResponse(item=_item(change.item), changed_metadata=changed, sync_task_ids=sync)
