"""(fork) 数据库备份自动清理的接线: 按热配置给出规则与跳过原因, 启动后和每天各跑一次. 规则见 ``db/backup_retention``."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import TYPE_CHECKING

from ..db.backup_retention import (
    AutoSettings,
    CleanupRunner,
    RetentionPolicy,
    get_cleanup_runner,
    set_cleanup_runner,
)

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..config.manager import BackupConfig

RUN_INTERVAL_SECONDS = 24 * 3600.0
FIRST_RUN_DELAY_SECONDS = 600.0
"""启动后先等一会儿再做第一次, 不和启动时的其它事抢硬盘; 手动清理与做完备份触发的不等."""


def backup_policy(settings: BackupConfig) -> RetentionPolicy:
    return RetentionPolicy(
        keep_last=settings.keep_last,
        keep_days=settings.keep_days,
        keep_weeks=settings.keep_weeks,
        max_total_gb=settings.max_total_gb,
    )


def auto_settings(config: ConfigManager) -> AutoSettings:
    """测试模式不影响: 它管媒体库里的文件, 备份在数据目录里."""
    settings = config.hot.backup
    return AutoSettings(policy=backup_policy(settings), skip_reason=None if settings.enabled else "disabled")


def register_backup_cleanup(config: ConfigManager) -> CleanupRunner:
    runner = CleanupRunner(config.cold.data_dir, partial(auto_settings, config))
    set_cleanup_runner(runner)
    return runner


async def run_backup_cleanup_daily(runner: CleanupRunner) -> None:
    """清理在后台线程里跑, 这里只管定时发起."""
    await asyncio.sleep(FIRST_RUN_DELAY_SECONDS)
    while True:
        runner.request()
        await asyncio.sleep(RUN_INTERVAL_SECONDS)


async def stop_backup_cleanup() -> None:
    runner = get_cleanup_runner()
    if runner is not None:
        await asyncio.to_thread(runner.stop)
        set_cleanup_runner(None)
