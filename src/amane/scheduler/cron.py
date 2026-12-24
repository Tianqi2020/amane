"""到期 Schedule 创建对应 Task, 并更新 last_run / next_run."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, tzinfo
from functools import partial
from typing import TYPE_CHECKING

import structlog
from croniter import croniter
from structlog.contextvars import bound_contextvars

from .. import failures  # (fork)
from ..db import RoutineType, Schedule, TaskType
from ..db.models import TaskGroupKind
from ..db.repo_types import ScheduleUpdates
from ..handlers import (
    ActorRefreshPayload,  # (fork)
    CleanupPayload,
    PosterUpscalePayload,
    R18ImportPayload,
    RescrapePayload,
    SemanticIndexPayload,
    SeriesRefreshPayload,
    UpscalePayload,
    queue_actor_refresh,  # (fork)
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..db.repository import Repository

logger = structlog.get_logger()

_CHECK_INTERVAL = 60.0
_MAX_LOCAL_STEPS = 200


def next_run_after(cron: str, cron_local: bool, now: datetime, tz: tzinfo | None = None) -> datetime:
    """``now`` 之后的下一次触发时间 (带时区的 UTC).

    ``cron_local`` 为假时 cron 的各字段是 UTC. 为真时各字段是本机墙钟: 用 ``now`` 的本地墙钟喂 croniter,
    再按本地时区规则 (含夏令时) 把结果换算为 UTC, 因此本地触发时刻不随夏令时切换而漂移.
    ``tz`` 为 None 时取系统本地时区; 仅测试注入固定时区.
    """
    if not cron_local:
        return croniter(cron, now.astimezone(UTC)).get_next(datetime)
    local_now = now.astimezone(tz).replace(tzinfo=None)
    it = croniter(cron, local_now)
    # 去掉时区的墙钟丢了 fold: 回拨后重复的那一小时里, 墙钟换回 UTC 会落在第一遍, 早于 now. 逐个往后取直到晚于 now,
    # 该小时内本已触发过的时刻因此不再重复触发. 墙钟每步至少前进一分钟, 重复的一小时最多空转 60 步.
    for _ in range(_MAX_LOCAL_STEPS):
        local_next = it.get_next(datetime)
        aware = local_next.astimezone() if tz is None else local_next.replace(tzinfo=tz)
        result = aware.astimezone(UTC)
        if result > now:
            return result
    raise ValueError(f"cron 在 {_MAX_LOCAL_STEPS} 步内找不到晚于 {now.isoformat()} 的触发时间: {cron}")


def edit_updates(current: Schedule, updates: ScheduleUpdates, now: datetime | None = None) -> ScheduleUpdates:
    """补全 API / 智能体编辑所需的口径与下次运行时间.

    修改 cron 一律按本机时间理解 (``cron_local`` 置真) 并重算 ``next_run``; 停用改为启用同样重算, 避免过期的
    ``next_run`` 使其一启用就补跑. 仅修改名称或参数时不动 ``next_run``.
    """
    now = now or datetime.now(UTC)
    result = ScheduleUpdates(**updates)
    if "cron" in updates:
        result["cron_local"] = True
        result["next_run"] = next_run_after(updates["cron"], True, now)
    elif updates.get("enabled") and not current.enabled:
        result["next_run"] = next_run_after(current.cron, current.cron_local, now)
    return result


class CronScheduler:
    def __init__(self, repo: Repository, *, clock: Callable[[], datetime] | None = None, tz: tzinfo | None = None):
        """``clock`` 与 ``tz`` 仅测试注入 (固定时刻与时区); 生产取当前时间与系统本地时区."""
        self._repo = repo
        self._clock = clock or partial(datetime.now, UTC)
        self._tz = tz
        self._running = False
        self._stop_signal = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> None:
        self._running = True
        self._stop_signal.clear()
        logger.info("cron scheduler started", interval=_CHECK_INTERVAL)

        while self._running:
            try:
                with failures.watch("cron", "定时任务调度一直出错, 计划任务可能没跑"):
                    await self._tick()
            except Exception:
                logger.exception("cron scheduler tick error")
            # 可被 stop() 立刻唤醒, 不必等满检查间隔.
            with suppress(TimeoutError):
                await asyncio.wait_for(self._stop_signal.wait(), _CHECK_INTERVAL)

    async def stop(self) -> None:
        self._running = False
        self._stop_signal.set()
        logger.info("cron scheduler stopping")

    async def _tick(self) -> None:
        now = self._clock()
        schedules = await self._repo.list_schedules()

        for schedule in schedules:
            if not schedule.enabled:
                continue
            if schedule.id is None:
                continue

            if schedule.next_run is None:
                # 尚无 next_run: 只写入下次触发时间
                next_run = next_run_after(schedule.cron, schedule.cron_local, now, self._tz)
                await self._repo.update_schedule(schedule.id, next_run=next_run)
            else:
                # 无时区则按 UTC
                next_run = schedule.next_run if schedule.next_run.tzinfo else schedule.next_run.replace(tzinfo=UTC)

            if next_run > now:
                continue

            with bound_contextvars(schedule_id=schedule.id, schedule_name=schedule.name, task_type=schedule.task_type):
                logger.info("schedule triggered", payload=schedule.payload)
                await self._execute_task(schedule.id, schedule.task_type, schedule.payload, schedule.name or "")

            new_next_run = next_run_after(schedule.cron, schedule.cron_local, now, self._tz)
            await self._repo.update_schedule(schedule.id, last_run=now, next_run=new_next_run)

    async def _execute_task(self, schedule_id: int, task_type: RoutineType, payload: dict, title: str = "") -> None:
        # 每次运行一组: 例行任务派生的后继都归这组.
        group = await self._repo.create_task_group(
            TaskGroupKind.SCHEDULE, title, {"schedule_id": schedule_id, "task_type": str(task_type)}
        )
        create = partial(self._repo.create_task, group_id=group.id)
        match task_type:
            case RoutineType.CLEANUP:
                await create(
                    TaskType.CLEANUP,
                    CleanupPayload(
                        remove_missing_files=payload.get("remove_missing_files", True),
                        remove_unreferenced_resources=payload.get("remove_unreferenced_resources", True),
                    ),
                )
            case RoutineType.UPSCALE:
                await create(
                    TaskType.UPSCALE,
                    UpscalePayload(
                        max_dim_threshold=payload.get("max_dim_threshold"),
                        max_bytes_threshold=payload.get("max_bytes_threshold"),
                        limit=payload.get("limit", 200),
                    ),
                )
            case RoutineType.R18_IMPORT:
                await create(TaskType.R18_IMPORT, R18ImportPayload(force=payload.get("force", False)))
            case RoutineType.RESCRAPE:
                await create(TaskType.RESCRAPE, RescrapePayload.model_validate(payload))
            case RoutineType.SEMANTIC_INDEX:
                await create(TaskType.SEMANTIC_INDEX, SemanticIndexPayload.model_validate(payload))
            case RoutineType.SERIES_REFRESH:
                await create(TaskType.SERIES_REFRESH, SeriesRefreshPayload.model_validate(payload))
            case RoutineType.POSTER_UPSCALE:
                await create(TaskType.POSTER_UPSCALE, PosterUpscalePayload.model_validate(payload))
            case RoutineType.ACTOR_REFRESH:  # (fork)
                await queue_actor_refresh(self._repo, ActorRefreshPayload.model_validate(payload), group_id=group.id)
            case _:
                logger.warning("unknown task type", task_type=task_type)
