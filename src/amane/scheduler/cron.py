"""到期 Schedule 创建对应 Task, 并更新 last_run / next_run."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta, tzinfo  # (fork) timedelta
from functools import partial
from typing import TYPE_CHECKING

import structlog
from croniter import croniter
from pydantic import BaseModel
from structlog.contextvars import bound_contextvars

from .. import failures  # (fork)
from ..crawlers.r18dev_version import (  # (fork)
    external_key,
    imported_at,
    load_state,
    read_instance_id,
    reset_version_cache,
    update_state,
)
from ..db import RoutineType, Schedule, TaskStatus, TaskType  # (fork) TaskStatus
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
    from collections.abc import Awaitable, Callable, Mapping  # (fork) Awaitable, Mapping
    from pathlib import Path
    from typing import Any  # (fork)

    from ..config import R18Config
    from ..db.repository import Repository

logger = structlog.get_logger()

_CHECK_INTERVAL = 60.0
_MAX_LOCAL_STEPS = 200
DISABLED_GROUP = "schedule_disabled"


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
    def __init__(
        self,
        repo: Repository,
        *,
        clock: Callable[[], datetime] | None = None,
        tz: tzinfo | None = None,
        r18: Callable[[], R18Config] | None = None,  # (fork)
        data_dir: Path | None = None,  # (fork)
        r18_record: Callable[[], Awaitable[Mapping[str, Any] | None]] | None = None,  # (fork)
    ):
        """``clock`` 与 ``tz`` 仅测试注入 (固定时刻与时区); 生产取当前时间与系统本地时区.
        (fork) ``r18`` 与 ``data_dir`` 都给了才做 r18 数据包的延时再查; ``r18_record`` (读库里的导入记录) 也有了才查外部导入."""
        self._repo = repo
        self._r18 = r18
        self._data_dir = data_dir
        self.r18_record = r18_record  # (fork) 启动时运行时建好之后才接上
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
            if not schedule.enabled or schedule.id is None:
                continue
            # (fork) 逐条跑: 一条坏了不挡后面的
            try:
                await self._run_schedule(schedule, now)
            except (ValueError, TypeError, KeyError) as exc:  # 时间表达式或参数本身不对, 再跑也一样
                await self._disable(schedule, exc)
            except Exception as exc:
                logger.exception("schedule failed", schedule_id=schedule.id)
                failures.note(f"schedule:{schedule.id}", f"定时任务「{schedule.name or schedule.id}」一直没跑成", exc)
            else:
                failures.ok(f"schedule:{schedule.id}")
                failures.item_ok(DISABLED_GROUP, schedule.id)

        # (fork) 放在定时任务后面且自己兜错: 它出问题不影响别的定时任务
        try:
            await self._r18_late_retry(now)
        except Exception:
            logger.debug("r18 late retry check failed", exc_info=True)
        try:  # (fork)
            await self._r18_external_check(now)
        except Exception:
            logger.warning("r18 external import check failed", exc_info=True)

    async def _r18_late_retry(self, now: datetime) -> None:
        """(fork) 远端还没出新包时导入器在状态文件记了再查时刻 (``late_retry.next_at``): 到点且没有排队 / 在跑的导入就提交一次.
        提交前清掉这个时刻 (不重复提交), 建任务失败写回; 这次仍没出新包时由导入器按次数重写."""
        if self._r18 is None or self._data_dir is None or not self._r18().enabled:
            return
        late = load_state(self._data_dir).get("late_retry")
        if not isinstance(late, dict) or not isinstance(late.get("next_at"), str):
            return
        due = datetime.fromisoformat(late["next_at"])
        if (due if due.tzinfo else due.replace(tzinfo=UTC)) > now:
            return
        active = await self._repo.count_tasks(
            statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.R18_IMPORT]
        )
        if active:
            return
        update_state(self._data_dir, late_retry={**late, "next_at": None})
        try:
            await self._repo.create_task_in_new_group(
                TaskGroupKind.SCHEDULE,
                "R18 导入 (远端还没出新包, 再查一次)",
                {"task_type": str(RoutineType.R18_IMPORT)},
                TaskType.R18_IMPORT,
                R18ImportPayload(),
            )
        except Exception:
            update_state(self._data_dir, late_retry=late)
            raise
        logger.info("r18 late retry queued", dump_date=late.get("dump_date"))

    async def _r18_external_check(self, now: datetime) -> None:
        """(fork) 数据包地址为空 (库由外部程序导入) 时, 每 ``external_check_hours`` 小时读一次库里的导入记录;
        是还没核对过的外部导入就提交一个 ``R18_IMPORT`` (它只核对, 不导入)."""
        if self._r18 is None or self._data_dir is None or self.r18_record is None:
            return
        config = self._r18()
        if not config.enabled or config.download_url or config.external_check_hours <= 0:
            return
        state = load_state(self._data_dir)
        with suppress(KeyError, TypeError, ValueError):  # 没查过 / 时刻读不懂: 现在查
            probed = datetime.fromisoformat(state["external_probe_at"])
            probed = probed if probed.tzinfo else probed.replace(tzinfo=UTC)
            if now - probed < timedelta(hours=config.external_check_hours):
                return
        if await self._repo.count_tasks(
            statuses=[TaskStatus.QUEUED, TaskStatus.RUNNING], task_types=[TaskType.R18_IMPORT]
        ):
            return  # 不记检查时刻: 下一轮再看
        try:
            record = await self.r18_record()
        except Exception:
            logger.debug("r18 import record unavailable", exc_info=True)
            record = None
        # ``imported_at`` 一并写: 状态文件缺这个键时会拿文件修改时间当导入时间
        update_state(self._data_dir, external_probe_at=now.isoformat(), imported_at=imported_at(self._data_dir))
        key = external_key(record, read_instance_id(self._data_dir))
        seen = state.get("external")
        if key is None or (isinstance(seen, dict) and seen.get("seen") == key):
            return
        try:
            await self._repo.create_task_in_new_group(
                TaskGroupKind.SCHEDULE,
                "R18 导入后核对（外部导入了新数据包）",
                {"task_type": str(RoutineType.R18_IMPORT)},
                TaskType.R18_IMPORT,
                R18ImportPayload(),
            )
        except Exception:
            update_state(self._data_dir, external_probe_at=state.get("external_probe_at"))
            raise
        reset_version_cache()
        logger.info("r18 external import check queued")

    async def _disable(self, schedule: Schedule, exc: Exception) -> None:
        """(fork) 停用坏掉的定时任务并说明怎么改."""
        assert schedule.id is not None
        logger.error("schedule disabled", schedule_id=schedule.id, error=str(exc))
        await self._repo.update_schedule(schedule.id, enabled=False)
        failures.item(
            DISABLED_GROUP,
            schedule.id,
            "有 {n} 个定时任务设置有误, 已停用",
            f"「{schedule.name or schedule.id}」(时间 {schedule.cron}): {exc}",
            hint="到定时任务页改好时间表达式或参数后重新启用",
        )

    async def _run_schedule(self, schedule: Schedule, now: datetime) -> None:
        assert schedule.id is not None
        if schedule.next_run is None:
            # 尚无 next_run: 只写入下次触发时间
            next_run = next_run_after(schedule.cron, schedule.cron_local, now, self._tz)
            await self._repo.update_schedule(schedule.id, next_run=next_run)
        else:
            # 无时区则按 UTC
            next_run = schedule.next_run if schedule.next_run.tzinfo else schedule.next_run.replace(tzinfo=UTC)

        if next_run > now:
            return

        new_next_run = next_run_after(schedule.cron, schedule.cron_local, now, self._tz)
        with bound_contextvars(schedule_id=schedule.id, schedule_name=schedule.name, task_type=schedule.task_type):
            logger.info("schedule triggered", payload=schedule.payload)
            # (fork) 先写下次时间再建任务: 反过来时写失败 (库忙 / 进程被杀) 会为同一个到点再建一次
            await self._repo.update_schedule(schedule.id, next_run=new_next_run)
            try:
                await self._execute_task(schedule.id, schedule.task_type, schedule.payload, schedule.name or "")
            except Exception:
                await self._restore_next_run(schedule.id, next_run)  # (fork) 没建成: 下一轮再试
                raise

        await self._repo.update_schedule(schedule.id, last_run=now)

    async def _restore_next_run(self, schedule_id: int, next_run: datetime) -> None:
        """(fork) 任务没建成时把到点时间写回去; 写不回去只记日志, 让建任务的原异常往外抛."""
        try:
            await self._repo.update_schedule(schedule_id, next_run=next_run)
        except Exception:
            logger.exception("restoring schedule next_run failed", schedule_id=schedule_id)

    async def _execute_task(self, schedule_id: int, task_type: RoutineType, payload: dict, title: str = "") -> None:
        # 每次运行一组: 例行任务派生的后继都归这组.
        meta: dict[str, object] = {"schedule_id": schedule_id, "task_type": str(task_type)}
        if task_type == RoutineType.ACTOR_REFRESH:  # (fork) 一批多个任务: 建不出来就连组一起删
            refresh = ActorRefreshPayload.model_validate(payload)
            group = await self._repo.create_task_group(TaskGroupKind.SCHEDULE, title, meta)
            assert group.id is not None
            try:
                await queue_actor_refresh(self._repo, refresh, group_id=group.id)
            except BaseException:
                await self._repo.delete_task_group_if_empty(group.id)
                raise
            return
        queued, typed = routine_task(task_type, payload)  # (fork) 先校验参数, 组和任务同一个事务里建
        await self._repo.create_task_in_new_group(TaskGroupKind.SCHEDULE, title, meta, queued, typed)


def routine_task(task_type: RoutineType, payload: dict) -> tuple[TaskType, BaseModel]:
    """(fork) 定时任务要建的任务; 参数不对抛 ``ValueError``."""
    match task_type:
        case RoutineType.CLEANUP:
            return TaskType.CLEANUP, CleanupPayload.model_validate(
                {
                    "remove_missing_files": payload.get("remove_missing_files", True),
                    "remove_unreferenced_resources": payload.get("remove_unreferenced_resources", True),
                }
            )
        case RoutineType.UPSCALE:
            return TaskType.UPSCALE, UpscalePayload.model_validate(
                {
                    "max_dim_threshold": payload.get("max_dim_threshold"),
                    "max_bytes_threshold": payload.get("max_bytes_threshold"),
                    "limit": payload.get("limit", 200),
                }
            )
        case RoutineType.R18_IMPORT:
            # (fork) 定时任务只认 ``force``: 「现在导入」「查不到也换库」是人看过之后的决定, 只能手动提交
            if ignored := [key for key in ("import_now", "allow_lost_hits") if payload.get(key)]:
                logger.warning("r18 schedule payload keys ignored", keys=ignored)
            return TaskType.R18_IMPORT, R18ImportPayload.model_validate({"force": payload.get("force", False)})
        case RoutineType.RESCRAPE:
            return TaskType.RESCRAPE, RescrapePayload.model_validate(payload)
        case RoutineType.SEMANTIC_INDEX:
            return TaskType.SEMANTIC_INDEX, SemanticIndexPayload.model_validate(payload)
        case RoutineType.SERIES_REFRESH:
            return TaskType.SERIES_REFRESH, SeriesRefreshPayload.model_validate(payload)
        case RoutineType.POSTER_UPSCALE:
            return TaskType.POSTER_UPSCALE, PosterUpscalePayload.model_validate(payload)
        case _:
            raise ValueError(f"不认识的定时任务类型: {task_type}")
