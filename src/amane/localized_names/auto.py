"""名称中文版的排队: 后台循环.

- 每 5 分钟看一次有没有还没有中文版行的原名 (新刮削的片带来的新名字、换了简繁), 有就排一条不机翻的生成 (手动 / 公认 / 字形, 几秒钟);
- 到了设置里的 cron (本机时间) 排一条带机翻的, 跑满 ``machine_minutes`` 就停, 剩下的下一次接着翻.

总开关关着不排. 同类任务在排队 / 运行时不重复排; 到点时正好有任务在跑, 下一轮再排, 不丢这一次. 进程重启后从下一个 cron 时刻起算.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskType
from ..db.task_group_context import as_system_origin
from ..handlers.models import NameLocalizePayload
from ..handlers.name_localize import NAME_LOCALIZE_PRIORITY, enabled_kinds
from ..scheduler.cron import next_run_after

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = ["NameLocalizeAuto"]

CHECK_INTERVAL = 60.0
MISSING_EVERY = 5
"""每几轮 (分钟) 查一次缺中文版的原名."""
FIRST_DELAY = 120.0


class NameLocalizeAuto:
    def __init__(self, repo: Repository, config: ConfigManager) -> None:
        self._repo = repo
        self._config = config
        self._next: datetime | None = None
        self._cron: str | None = None
        self._machine_due = False
        self._rounds = 0

    async def has_missing(self) -> bool:
        cfg = self._config.hot.name_zh
        for kind in enabled_kinds(cfg):
            names = await self._repo.names_to_localize(kind)
            if not names:
                continue
            existing = await self._repo.localized_names(kind, cfg.target)
            if any(name not in existing for name in names):
                return True
        return False

    async def tick(self, now: datetime | None = None) -> int | None:
        """该排就排, 返回任务 id; 没到点 / 未启用 / 已有任务返回 ``None``."""
        cfg = self._config.hot.name_zh
        if not cfg.enabled:
            self._next, self._machine_due = None, False
            return None
        now = now or datetime.now(UTC)
        if self._next is None or self._cron != cfg.cron:
            self._cron = cfg.cron
            self._next = next_run_after(cfg.cron, True, now)
        elif now >= self._next:
            self._next = next_run_after(cfg.cron, True, now)
            self._machine_due = True
        if self._machine_due:
            with as_system_origin():  # 定时任务归当天「系统任务」组
                task = await self._repo.create_task_if_none_active(
                    TaskType.NAME_LOCALIZE, NameLocalizePayload(machine=True), priority=NAME_LOCALIZE_PRIORITY
                )
            if task is not None:
                self._machine_due = False
                return task.id
            return None
        self._rounds += 1
        if self._rounds % MISSING_EVERY != 1 or not await self.has_missing():
            return None
        with as_system_origin():
            task = await self._repo.create_task_if_none_active(
                TaskType.NAME_LOCALIZE, NameLocalizePayload(), priority=NAME_LOCALIZE_PRIORITY
            )
        return task.id if task is not None else None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                with failures.watch("name_localize_auto", "名字本地化自动检查一直失败"):
                    task_id = await self.tick()
            except Exception:
                logger.warning("name localize auto check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("name localize auto queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
