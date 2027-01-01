"""合集识别 (fork): 一部片收录了哪些、被哪些收录, 用户修改与手动重算. 列表徽标与筛选随 ``/metadata`` 给出."""

import structlog
from fastapi import APIRouter, HTTPException

from ...compilation.service import edit_link
from ...compilation.sound.service import SoundService
from ...compilation.store import COMPILATION_DB_NAME, CompilationStore
from ...db.models import TaskType
from ...handlers import CompilationSyncPayload
from ...handlers.compilation_sync import LAST_RUN, PENDING
from ...scheduler.interactive import interactive_priority
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.compilation_detail import (
    CompilationLinkEdit,
    CompilationSoundFailure,
    CompilationSoundStatus,
    CompilationStatus,
    CompilationSyncResponse,
    LinkDecision,
    MovieCompilationDetail,
)
from ..support.compilations import compilation_detail, linked_ids
from .metadata import build_metadata_responses

logger = structlog.get_logger()

router = APIRouter(prefix="/compilations", tags=["compilations"])

_KEEP: dict[LinkDecision, bool | None] = {
    LinkDecision.KEEP: True,
    LinkDecision.REMOVE: False,
    LinkDecision.CLEAR: None,
}


def _sound(runtime: RuntimeDep) -> SoundService:
    if runtime.sound is None:
        raise HTTPException(status_code=503, detail="声纹没有启动")
    return runtime.sound


@router.get("/movie/{metadata_id}")
async def get_movie_compilation(
    metadata_id: int, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> MovieCompilationDetail:
    view = await repo.compilation_view(metadata_id)
    films = await repo.get_metadata_by_ids(linked_ids(view))
    movies = {item.id: item for item in await build_metadata_responses(repo, films, config=config)}
    detail = compilation_detail(view, movies)
    if runtime.sound is not None and (film := await repo.get_metadata(metadata_id)) is not None:
        detail.listening = await runtime.sound.asked(film.number)
    return detail


@router.post("/movie/{metadata_id}/links")
async def edit_movie_compilation(
    metadata_id: int, req: CompilationLinkEdit, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> MovieCompilationDetail:
    """确认、手动添加、去掉一条收录关系, 或撤销之前的决定. 决定按番号保存, 重算与重新入库后仍然有效."""
    try:
        found = await edit_link(repo, metadata_id, req.source, _KEEP[req.decision])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not found:
        raise HTTPException(status_code=404, detail="影片不存在")
    return await get_movie_compilation(metadata_id, repo, config, runtime)


@router.post("/movie/{metadata_id}/sound", status_code=202)
async def recheck_movie_sound(metadata_id: int, config: ConfigDep, runtime: RuntimeDep) -> None:
    """用声纹重新核对这部合集收录了哪些: 没有声纹的先取, 不等设定的时段. 在后台做, 完成后重算."""
    service = _sound(runtime)
    if not config.hot.compilation.enabled:
        raise HTTPException(status_code=409, detail="合集识别未启用")
    if not await service.recheck(metadata_id):
        raise HTTPException(status_code=404, detail="影片不存在")


@router.get("/sound")
async def compilation_sound_status(runtime: RuntimeDep) -> CompilationSoundStatus:
    service = _sound(runtime)
    status = await service.status()
    failures = sorted((await service.store.failures()).items())  # (fork, Q422)
    return CompilationSoundStatus(
        phase=status.phase,
        number=status.number,
        films=status.usage.films,
        size=status.usage.size,
        waiting=status.waiting,
        asked=status.asked,
        failed=[
            CompilationSoundFailure(number=film, part=part, reason=f.reason, tried_at=f.tried_at)
            for (film, part), f in failures
        ]
        + [  # (fork, Q611)
            CompilationSoundFailure(
                number=film, part=part, reason=f"视频不在 (盘没挂上或已删除), 等它回来: {path}", tried_at=""
            )
            for film, part, path in service.waiting_for_files()
        ],
    )


@router.post("/sync", status_code=202)
async def sync_compilations(repo: RepoDep, config: ConfigDep, online: bool = True) -> CompilationSyncResponse:
    """立即重算合集; ``online`` 为假时不联网补查. 已有同类任务在排队或运行时 409."""
    if not config.hot.compilation.enabled:
        raise HTTPException(status_code=409, detail="合集识别未启用")
    task = await repo.create_task_if_none_active(
        TaskType.COMPILATION_SYNC,
        CompilationSyncPayload(online=online),
        priority=interactive_priority(config.hot, TaskType.COMPILATION_SYNC),
    )
    if task is None or task.id is None:
        raise HTTPException(status_code=409, detail="已有合集识别任务在排队或运行")
    logger.info("compilation sync submitted", task_id=task.id)
    return CompilationSyncResponse(task_id=task.id)


@router.get("/status")
async def compilation_status(repo: RepoDep, config: ConfigDep) -> CompilationStatus:
    works, pending, last_run = 0, 0, None
    path = config.cold.data_dir / COMPILATION_DB_NAME
    if path.exists():
        store = CompilationStore(path)
        try:
            works = await store.work_count()
            pending = int(await store.get_state(PENDING) or 0)
            last_run = await store.get_state(LAST_RUN)
        finally:
            await store.close()
    return CompilationStatus(
        enabled=config.hot.compilation.enabled,
        kinds=await repo.compilation_counts(),
        works=works,
        pending=pending,
        last_run=last_run,
    )
