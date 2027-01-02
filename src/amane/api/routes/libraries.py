from pathlib import Path
from typing import TYPE_CHECKING, cast

import structlog
from fastapi import APIRouter, HTTPException, Request  # (fork)

from ...app.runtime import AppRuntime  # (fork)
from ...db.models import Library, TaskGroupKind, TaskType
from ...db.repos.libraries import LibraryBusy, LibraryDeleteBlockers
from ...db.repository import Repository
from ...handlers import RefreshPayload, ScanMode
from ...handlers.scan_duplicates import library_changed
from ...library.outputs import refresh_library_registry
from ...operator_context import refuse_unattended_organize  # (fork)
from ...utils.model import to_resp
from ..deps import RepoDep, RuntimeDep
from ..human_only import require_approval, touches_library_guard  # (fork)
from ..models import (
    LibraryCreateRequest,
    LibraryDeleteResponse,
    LibraryListResponse,
    LibraryResponse,
    LibraryUpdateRequest,
    PathTemplateSchemaResponse,
    path_template_schema,
)
from ..support.path_validation import check_creatable_directory_path, validate_directory_path  # (fork)

if TYPE_CHECKING:
    from ...db.repo_types import LibraryUpdates

logger = structlog.get_logger()

router = APIRouter(prefix="/libraries", tags=["libraries"])


async def _library_responses(repo: Repository, libs: list[Library]) -> list[LibraryResponse]:  # (fork)
    """响应里的去向路径来自去向库的根目录, 要连同全部库一起查."""
    paths = {lib.id: lib.path for lib in await repo.list_libraries()}
    items: list[LibraryResponse] = []
    for lib in libs:
        resp = to_resp(LibraryResponse, lib)
        if lib.organize_target_id is not None:
            resp.organize_target_path = paths.get(lib.organize_target_id)
        if lib.misfit_target_id is not None:
            resp.misfit_target_path = paths.get(lib.misfit_target_id)
        items.append(resp)
    return items


async def _check_target_paths(runtime: AppRuntime, *raw_paths: str | None) -> None:
    """去向文件夹可以还不存在 (保存时自动建), 但必须在安全目录内; 不合格按 422 报告."""
    for raw in raw_paths:
        if raw is None or not raw.strip():
            continue
        try:
            await check_creatable_directory_path(raw, runtime.safe_dirs)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/path-template-schema")
async def get_path_template_schema() -> PathTemplateSchemaResponse:
    """与 ORGANIZE 实际使用的默认值同源."""
    return path_template_schema()


@router.get("")
async def list_libraries(repo: RepoDep) -> LibraryListResponse:
    return LibraryListResponse(items=await _library_responses(repo, await repo.list_libraries()))  # (fork)


@router.post("", status_code=201)
async def create_library(req: LibraryCreateRequest, repo: RepoDep, runtime: RuntimeDep) -> LibraryResponse:
    if req.auto_organize:  # (fork, Q505) 建开着自动整理的库不在无人模式之内
        refuse_unattended_organize()
    # 校验路径: 须存在、是目录、位于 safe_dirs 内
    await validate_directory_path(req.path, runtime.safe_dirs)
    for extra in req.extra_paths:  # (fork)
        if extra.strip():
            await validate_directory_path(extra, runtime.safe_dirs)
    await _check_target_paths(runtime, req.organize_target_path, req.misfit_target_path)

    name = req.name or Path(req.path).name

    try:
        lib = await repo.create_library(
            name=name,
            path=req.path,
            extra_paths=req.extra_paths,  # (fork)
            automation=req.automation,
            auto_organize=req.auto_organize,
            ingest=req.ingest,
            cloud_path=req.cloud_path,
            recursive=req.recursive,
            patterns=req.patterns,
            move_mode=req.move_mode,
            video_template=req.video_template,
            link_template=req.link_template,
            link_mode=req.link_mode,
            strm_content_template=req.strm_content_template,
            thumb_template=req.thumb_template,
            poster_template=req.poster_template,
            fanart_template=req.fanart_template,
            extrafanart_template=req.extrafanart_template,
            extrafanart_name_template=req.extrafanart_name_template,
            nfo_template=req.nfo_template,
            trailer_template=req.trailer_template,
            subtitle_template=req.subtitle_template,
            subtitle_extensions=req.subtitle_extensions,
            write_nfo=req.write_nfo,
            copy_resources=req.copy_resources,
            trailer_pattern=req.trailer_pattern,
            blacklist_patterns=req.blacklist_patterns,
            min_file_size=req.min_file_size,
            series_kind=req.series_kind,  # (fork)
            organize_target_id=req.organize_target_id,
            misfit_target_id=req.misfit_target_id,
            organize_target_path=req.organize_target_path,
            misfit_target_path=req.misfit_target_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    assert lib.id is not None
    await refresh_library_registry(repo)  # (fork)

    logger.info(
        "library created",
        library_id=lib.id,
        name=name,
        path=req.path,
        automation=req.automation,
        ingest=req.ingest,
    )

    if runtime.watcher_service:
        runtime.watcher_service.sync_library(lib)

    # 提交初始 Refresh 任务
    if req.scan:
        # (fork)
        group = await repo.create_task_group(TaskGroupKind.SCAN, lib.name, {"library_id": lib.id, "path": lib.path})
        # 额外文件夹由这次整库扫描以后继任务各扫一次 (RefreshHandler).
        await repo.create_task(
            TaskType.REFRESH,
            RefreshPayload(
                library_id=lib.id,
                recursive=req.recursive,
                patterns=req.patterns,
                # 用落库后的路径: 入口已把库路径解析为真实路径, 首次扫描必须与它同一形式.
                path=lib.path,
                scan={ScanMode.add},
                scrape=set(),
            ),
            group_id=group.id,  # (fork)
        )

    return (await _library_responses(repo, [lib]))[0]  # (fork)


@router.get("/{library_id}")
async def get_library(library_id: int, repo: RepoDep) -> LibraryResponse:
    lib = await repo.get_library(library_id)
    if lib is None:
        raise HTTPException(status_code=404, detail="媒体库不存在")
    return (await _library_responses(repo, [lib]))[0]  # (fork)


@router.patch("/{library_id}")
async def update_library(
    library_id: int,
    req: LibraryUpdateRequest,
    repo: RepoDep,
    runtime: RuntimeDep,
    request: Request,  # (fork)
) -> LibraryResponse:
    updates = cast("LibraryUpdates", req.model_dump(exclude_unset=True))
    if not updates:
        raise HTTPException(status_code=422, detail="没有需要修改的字段")
    if touches_library_guard(updates):  # (fork) 决定整理行为的字段只认本人
        require_approval(request, organize=True)

    # 仅 path 被显式更新时才校验
    if "path" in updates and updates["path"] is not None:
        await validate_directory_path(updates["path"], runtime.safe_dirs)
    for extra in updates.get("extra_paths") or []:  # (fork)
        if extra.strip():
            await validate_directory_path(extra, runtime.safe_dirs)
    await _check_target_paths(runtime, updates.get("organize_target_path"), updates.get("misfit_target_path"))

    before = await repo.get_library(library_id)  # (fork)
    try:
        lib = await repo.update_library(library_id, **updates)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if lib is None:
        raise HTTPException(status_code=404, detail="媒体库不存在")
    logger.info("library updated", library_id=library_id, fields=list(updates.keys()))
    if updates.keys() & {"path", "extra_paths"}:  # (fork)
        await refresh_library_registry(repo)

    watch_fields = {
        "automation",
        "ingest",
        "cloud_path",
        "path",
        "extra_paths",  # (fork)
        "recursive",
        "patterns",
        "trailer_pattern",
        "blacklist_patterns",
        "min_file_size",
    }
    if runtime.watcher_service and watch_fields & updates.keys():
        runtime.watcher_service.sync_library(lib)
    # 清单记录生成时的库根: 路径改掉后按新库根重解释相对路径会删错文件.
    if "path" in updates:
        runtime.inventory_store.drop_library(library_id)
        runtime.legacy_cleanup_store.drop_library(library_id)
    # 去向 / 自动整理 / 库名的值变了: 谁是只扫描库、告警正文里的库名跟着变. 读盘的重算放后台限时, 不拖请求.
    library_changed(repo, runtime.alerts, library_id, before=before, after=lib)

    return (await _library_responses(repo, [lib]))[0]


def _refuse_delete(blockers: LibraryDeleteBlockers) -> None:
    """(fork) 有挡路的任务时回 409."""
    if blockers.test_undo:
        raise HTTPException(status_code=409, detail="测试模式撤回在排队或运行, 请等它结束后再删除媒体库")
    if blockers.organizing:
        raise HTTPException(
            status_code=409,
            detail=f"本库、或以它为整理 / 纠错去向的媒体库有整理任务在排队或运行, 请先等待或取消: {'、'.join(blockers.organizing)}",
        )


@router.delete("/{library_id}", responses={409: {"description": "本库或指向它的源库有整理任务在排队或运行"}})  # (fork)
async def delete_library(library_id: int, repo: RepoDep, runtime: RuntimeDep) -> LibraryDeleteResponse:
    """级联删除该库 MediaFile (library_id 非空 FK). 仅删除数据库索引, 不动磁盘文件.

    把它当整理 / 纠错去向的源库会失去去向: 自动整理随之关闭、系列检查回到「不检查」, 响应里列出这些库名.
    本库或这些源库有整理任务在排队或运行时拒绝 (409): 否则正在跑的整理会在去向被删的半途改成在源库原地整理.
    """
    existing = await repo.list_libraries()
    if not any(lib.id == library_id for lib in existing):
        raise HTTPException(status_code=404, detail="媒体库不存在")
    _refuse_delete(await repo.library_delete_blockers(library_id))  # (fork)

    # 先停止监控, 避免删库后 watcher 仍为已删库 id 创建悬空 MediaFile
    if runtime.watcher_service:
        runtime.watcher_service.remove_library(library_id)

    try:
        report = await repo.delete_library_report(library_id, refuse_busy=True)  # (fork) 事务里再查一次
    except LibraryBusy as exc:
        if runtime.watcher_service and (kept := await repo.get_library(library_id)) is not None:
            runtime.watcher_service.sync_library(kept)
        _refuse_delete(exc.blockers)
        raise
    await refresh_library_registry(repo)
    runtime.inventory_store.drop_library(library_id)
    runtime.legacy_cleanup_store.drop_library(library_id)  # (fork)
    library_changed(repo, runtime.alerts, library_id, deleted=True)  # 清它自己的告警, 别的库的在后台重算
    logger.info(
        "library deleted",
        library_id=library_id,
        deleted_media=report.media_count,
        auto_organize_disabled=report.auto_organize_off,
        series_check_disabled=report.series_check_off,
    )
    return LibraryDeleteResponse(
        deleted_media=report.media_count,
        auto_organize_disabled=report.auto_organize_off,
        series_check_disabled=report.series_check_off,
    )
