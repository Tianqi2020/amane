"""(fork) 数据库备份自动清理的接线: 按热配置给出规则与跳过原因, 启动后和每天各跑一次. 规则见 ``db/backup_retention``."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING

import structlog

from .. import failures
from ..db import backup_trash
from ..db.backup_daily import daily_backup, daily_backup_others
from ..db.backup_retention import (
    AutoSettings,
    CleanupRunner,
    LastRun,
    RetentionPolicy,
    backup_usage,
    get_cleanup_runner,
    partial_backups,
    set_cleanup_runner,
)
from ..db.models import TaskStatus
from ..db.sqlite_migrate import BackupSpaceError
from .alerts import CODE_BACKUP_CLEANUP, CODE_BACKUP_DISK, CODE_DAILY_BACKUP

logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from pathlib import Path

    from ..config import ConfigManager
    from ..config.manager import BackupConfig
    from ..db.repository import Repository
    from .alerts import AlertBoard

RUN_INTERVAL_SECONDS = 24 * 3600.0
DAILY_CHECK_SECONDS = 1800.0
"""每日备份多久看一次: 顺延和失败重试都按它."""
FIRST_RUN_DELAY_SECONDS = 600.0
"""启动后先等一会儿再做第一次, 不和启动时的其它事抢硬盘 (迁移时做备份触发的也等); 手动清理不等."""


def backup_policy(settings: BackupConfig) -> RetentionPolicy:
    return RetentionPolicy(
        keep_last=settings.keep_last,
        keep_days=settings.keep_days,
        keep_weeks=settings.keep_weeks,
        max_total_gb=settings.max_total_gb,
        over_keep_days=settings.over_keep_days,
        over_keep_weeks=settings.over_keep_weeks,
    )


def auto_settings(config: ConfigManager) -> AutoSettings:
    """测试模式不影响: 它管媒体库里的文件, 备份在数据目录里."""
    settings = config.hot.backup
    return AutoSettings(
        policy=backup_policy(settings),
        skip_reason=None if settings.enabled else "disabled",
        cleanup=settings.auto_cleanup,
    )


def register_backup_cleanup(config: ConfigManager) -> CleanupRunner:
    runner = CleanupRunner(config.cold.data_dir, partial(auto_settings, config), hold_auto=True)
    set_cleanup_runner(runner)
    return runner


def _gb(size: int) -> str:
    return f"{size / 1024**3:.1f} GB"


async def report_backup_disk(config: ConfigManager, alerts: AlertBoard) -> None:
    """磁盘快满时提醒备份占了多少: 不自动清理时备份只增不减."""
    data_dir = config.cold.data_dir
    free = backup_trash.free_bytes(data_dir)
    if free is None or free >= backup_trash.LOW_DISK_BYTES:
        alerts.clear(CODE_BACKUP_DISK)
        return
    count, size = await asyncio.to_thread(backup_usage, data_dir)
    try:
        total = shutil.disk_usage(data_dir).total
    except OSError:
        total = 0
    alerts.raise_alert(
        CODE_BACKUP_DISK,
        CODE_BACKUP_DISK,
        "warning",
        count=str(count),
        size=_gb(size),
        percent=f"{size * 100 / total:.0f}" if total else "?",
        free=_gb(free),
        cleanup="on" if config.hot.backup.auto_cleanup else "off",  # (fork, Q619) 说明按开没开来说
    )


def report_partial_backups(data_dir: Path) -> None:
    """(fork) 启动时看一眼没写完的备份: 只告诉用户, 不删."""
    parts = partial_backups(data_dir)
    if not parts:
        failures.ok("partial_backups")
        return
    size = sum(path.stat().st_size for path in parts)
    shown = f"{size / 1024**2:.0f} MB" if size < 1024**3 else _gb(size)
    failures.note(
        "partial_backups",
        f"有 {len(parts)} 个没写完的数据库备份文件",
        f"共 {shown}, 文件名以 .bak.part 结尾, 在 {data_dir} 和它下面的 backups 里",
        threshold=1,
        hint="多半是备份写到一半程序被强行关掉留下的; 软件不会删, 确认不需要后可以手动删",
    )


async def run_daily_backup(config: ConfigManager, repo: Repository, alerts: AlertBoard) -> None:
    """做一次当天的备份 (不到时间、没变化、任务在跑都跳过); 失败告警, 下一轮再试. 磁盘不足的提醒不看开关."""
    try:
        await report_backup_disk(config, alerts)
    except Exception as exc:  # 提醒算不出来不能耽误备份
        logger.warning("backup disk check failed", exc_info=True)
        failures.note("backup_disk_check", "备份占用磁盘的提醒没算出来", exc, threshold=1)
    else:
        failures.ok("backup_disk_check")
    if not config.hot.backup.enabled:
        alerts.clear("daily_backup")
        failures.ok("daily_backup_space")
        return
    try:
        running = await repo.list_tasks(statuses=[TaskStatus.RUNNING], limit=1)
        outcome = await asyncio.to_thread(daily_backup, config.cold.data_dir, busy=bool(running))
        settings = config.hot.backup  # (fork) 主库以外的库; 自动清理开着时删旧的归保留规则
        others = await asyncio.to_thread(
            daily_backup_others,
            config.cold.data_dir,
            busy=bool(running),
            max_bytes=int(settings.daily_other_max_gb * 1024**3),
            keep=0 if settings.auto_cleanup else settings.daily_other_keep,
            policy=None if settings.auto_cleanup else backup_policy(settings),
        )
    except BackupSpaceError as exc:  # (fork) 没写任何东西, 下一轮只是再看一眼空间
        logger.warning("daily database backup skipped, not enough space")
        failures.note(
            "daily_backup_space",
            "硬盘空间不够, 数据库的每日备份跳过了",
            str(exc),
            threshold=1,
            hint="腾出空间后会自动补做",
        )
        return
    except Exception as exc:
        logger.error("daily database backup failed", exc_info=True)
        alerts.raise_alert("daily_backup", CODE_DAILY_BACKUP, "error", detail=failures.reason_of(exc))
        return
    if "busy" not in (
        outcome,
        *others.values(),
    ):  # (fork) 每个库都要看; 有任务在跑而顺延: 上次的失败还没有被成功的一次盖过
        alerts.clear("daily_backup")
    failures.ok("daily_backup_space")


async def run_backup_cleanup_daily(
    runner: CleanupRunner,
    daily: Callable[[], Awaitable[None]] | None = None,
    upkeep: Callable[[], Awaitable[None]] | None = None,  # (fork) 图片资源的每日维护 (自己控制一天一次)
) -> None:
    """清理在后台线程里跑, 这里只管定时发起."""
    await asyncio.sleep(FIRST_RUN_DELAY_SECONDS)
    runner.release()
    waited = RUN_INTERVAL_SECONDS
    while True:
        if daily is not None:
            try:
                await daily()
            except Exception as exc:  # 循环停了就再也不备份、不清理, 到重启为止
                logger.error("daily database backup check failed", exc_info=True)
                failures.note("daily_backup_check", "每日备份检查出错", exc, threshold=1)
            else:
                failures.ok("daily_backup_check")
        if upkeep is not None:
            await upkeep()  # 它自己接住各步的异常
        if waited >= RUN_INTERVAL_SECONDS:
            runner.request()
            waited = 0.0
        await asyncio.sleep(DAILY_CHECK_SECONDS)
        waited += DAILY_CHECK_SECONDS


def report_cleanup(alerts: AlertBoard, run: LastRun) -> None:
    """清理没做成或有提醒时进告警栏, 好了自动消掉."""
    if run.skipped is None and not run.warnings:
        alerts.clear(CODE_BACKUP_CLEANUP)
        return
    targets = list(dict.fromkeys(w.target for w in run.warnings))
    alerts.raise_alert(
        CODE_BACKUP_CLEANUP,
        CODE_BACKUP_CLEANUP,
        "warning",
        reason=run.skipped or "",
        count=str(len(targets)),
        detail=run.detail or ", ".join(targets[:3]),
    )


def watch_backup_cleanup(runner: CleanupRunner, alerts: AlertBoard, finished: Callable[[], None] | None = None) -> None:
    """清理在别的线程里跑完, 回到事件循环上登记告警 (告警变化要在这里广播); ``finished`` 同样在事件循环上调."""
    loop = asyncio.get_running_loop()

    def listen(run: LastRun) -> None:
        if not loop.is_closed():
            if finished is not None:
                loop.call_soon_threadsafe(finished)
            loop.call_soon_threadsafe(report_cleanup, alerts, run)

    runner.listen(listen)


async def stop_backup_cleanup() -> None:
    runner = get_cleanup_runner()
    if runner is not None:
        await asyncio.to_thread(runner.stop)
        set_cleanup_runner(None)
