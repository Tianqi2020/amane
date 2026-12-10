"""清除旧文件的预览接口: 产出与分页读取; 执行经任务 (``legacy_cleanup``), 设置关闭时一律拒绝."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Annotated, Literal

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...handlers import DISABLED_MESSAGE, LegacyCleanupPreview, build_preview
from ...organize.legacy_cleanup import FilmPlan
from ...utils.threads import path_is_dir
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.legacy_cleanup import (
    LegacyCleanupFileResponse,
    LegacyCleanupFilmResponse,
    LegacyCleanupFilmsPage,
    LegacyCleanupPreviewResponse,
    LegacyCleanupSkipResponse,
)

logger = structlog.get_logger()
router = APIRouter(prefix="/libraries", tags=["legacy-cleanup"])

PAGE_SIZE = 50
MAX_PAGE_SIZE = 5000


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else path.as_posix()


def _film_response(root: Path, plan: FilmPlan) -> LegacyCleanupFilmResponse:
    return LegacyCleanupFilmResponse(
        media_file_id=plan.inputs.media_file_id,
        number=plan.inputs.number,
        source_dir=_relative(root, plan.source_dir),
        files=[
            LegacyCleanupFileResponse(
                path=_relative(root, item.path), name=item.path.name, kind=item.kind, size=item.size
            )
            for item in plan.files
        ],
        skips=[
            LegacyCleanupSkipResponse(
                reason=item.reason,
                path=_relative(root, item.path) if item.path is not None else None,
                name=item.path.name if item.path is not None else None,
                detail=item.detail,
            )
            for item in plan.skips
        ],
        total_size=plan.total_size,
        film_skip=plan.film_skip,
        film_skip_detail=plan.film_skip_detail,
    )


def _summary(preview: LegacyCleanupPreview) -> LegacyCleanupPreviewResponse:
    by_kind: Counter = Counter(item.kind for plan in preview.plans for item in plan.files)
    reasons: Counter = Counter()
    skipped_files = 0
    for plan in (*preview.plans, *preview.reported):
        if plan.film_skip is not None:
            reasons[plan.film_skip] += 1
        for item in plan.skips:
            reasons[item.reason] += 1
            skipped_files += 1
    return LegacyCleanupPreviewResponse(
        preview_id=preview.preview_id,
        created_at=preview.created_at,
        films=len(preview.plans),
        files=preview.total_files,
        total_size=preview.total_size,
        by_kind=dict(by_kind),
        reported_films=len(preview.reported),
        skipped_files=skipped_files,
        skip_reasons=dict(reasons),
        already_clean=len(preview.clean_history_ids),
    )


@router.post("/{library_id}/legacy-cleanup/preview")
async def create_legacy_cleanup_preview(
    library_id: int, repo: RepoDep, runtime: RuntimeDep, config: ConfigDep
) -> LegacyCleanupPreviewResponse:
    """生成一份清除预览 (只读磁盘, 存在进程内存里). 「清除旧文件」设置关闭时 409."""
    if not config.hot.legacy_cleanup.enabled:
        raise HTTPException(status_code=409, detail=DISABLED_MESSAGE)
    library = await repo.get_library(library_id)
    if library is None:
        raise HTTPException(status_code=404, detail="Library not found")
    if not await path_is_dir(Path(library.path)):
        raise HTTPException(status_code=404, detail=f"Library root not found: {library.path}")
    preview = await build_preview(repo, library, config.hot, store=runtime.legacy_cleanup_store)
    logger.info(
        "legacy cleanup preview built",
        library_id=library_id,
        films=len(preview.plans),
        files=preview.total_files,
        reported=len(preview.reported),
    )
    return _summary(preview)


@router.get("/{library_id}/legacy-cleanup/preview/{preview_id}/films")
async def list_legacy_cleanup_films(
    library_id: int,
    preview_id: str,
    runtime: RuntimeDep,
    section: Annotated[
        Literal["cleanable", "reported"], Query(description="可清除的影片 / 只报告不清除的影片")
    ] = "cleanable",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = PAGE_SIZE,
) -> LegacyCleanupFilmsPage:
    preview = runtime.legacy_cleanup_store.get(preview_id)
    if preview is None or preview.library_id != library_id:
        raise HTTPException(status_code=404, detail="预览不存在或已过期, 请重新生成")
    plans = preview.plans if section == "cleanable" else preview.reported
    return LegacyCleanupFilmsPage(
        section=section,
        items=[_film_response(preview.library_root, plan) for plan in plans[offset : offset + limit]],
        total=len(plans),
        offset=offset,
        limit=limit,
    )
