"""变性/伪娘类演员标记 (fork): 手动同步与状态. 标记本身随影片 / 演员响应与片库筛选给出."""

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import TaskType
from ...handlers import PerformerFlagSyncPayload
from ...handlers.performer_flag_sync import STORE_FILENAME
from ...performer_flag.kinds import ListSource
from ...performer_flag.store import ListStore
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ..deps import ConfigDep, RepoDep
from ..models.performer_flag import PerformerFlagSourceStatus, PerformerFlagStatus, PerformerFlagSyncResponse

logger = structlog.get_logger()

router = APIRouter(prefix="/performer-flag", tags=["performer-flag"])


@router.post("/sync", status_code=202)
async def sync_performer_flag(
    repo: RepoDep, config: ConfigDep, recompute_only: bool = False
) -> PerformerFlagSyncResponse:
    """立即同步名单来源 (av-somurie / NHpedia) 并重算标记; ``recompute_only`` 只用已存的名单重算. 已有同类任务在排队或运行时 409."""
    if not config.hot.performer_flag.enabled:
        raise HTTPException(status_code=409, detail="变性 / 伪娘类演员标记未启用")
    task = await repo.create_task_if_none_active(
        TaskType.PERFORMER_FLAG_SYNC,
        PerformerFlagSyncPayload(recompute_only=recompute_only),
        priority=interactive_priority(config.hot, TaskType.PERFORMER_FLAG_SYNC),  # (fork) 交互任务提档
    )
    if task is None:
        raise HTTPException(status_code=409, detail="已有同步任务在排队或运行")
    assert task.id is not None
    logger.info("performer flag sync submitted", task_id=task.id)
    return PerformerFlagSyncResponse(task_id=task.id)


@router.get("/status")
async def performer_flag_status(repo: RepoDep, config: ConfigDep) -> PerformerFlagStatus:
    path = config.cold.data_dir / STORE_FILENAME
    sources: list[PerformerFlagSourceStatus] = []
    if path.exists():
        store = ListStore(path)
        try:
            for source in ListSource:
                actors, works = await store.counts(source)
                sources.append(
                    PerformerFlagSourceStatus(
                        source=str(source),
                        actors=actors,
                        works=works,
                        last_success_at=await store.last_success_at(source),
                        pages=await store.page_counts(source),
                    )
                )
        finally:
            await store.close()
    movies, actors = await repo.performer_flag_counts()
    return PerformerFlagStatus(
        enabled=config.hot.performer_flag.enabled, sources=sources, movie_flags=movies, actor_flags=actors
    )
