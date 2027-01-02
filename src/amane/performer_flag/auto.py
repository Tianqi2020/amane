"""定时同步: 后台循环按设置到期时入队 ``PERFORMER_FLAG_SYNC`` (与手动「立即同步」同一路径, 已有同类任务在排队 / 运行时不重复入队);
同一个循环里还按「最短间隔」把刮削 / 改别名留下的「待重算」标记合成一条 ``PERFORMER_FLAG_RECOMPUTE``."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskType
from ..db.task_group_context import as_system_origin
from ..handlers.models import PerformerFlagSyncPayload
from ..handlers.performer_flag_sync import STORE_FILENAME
from .kinds import ListSource
from .store import ListStore

if TYPE_CHECKING:
    from ..config import ConfigManager
    from ..db.repository import Repository

logger = structlog.get_logger()

CHECK_INTERVAL = 3600.0
"""同步到期检查的间隔."""
RECOMPUTE_CHECK_INTERVAL = 60.0
"""「待重算」检查的间隔 (只看一个标记文件, 很便宜)."""
FIRST_DELAY = 120.0
CATCH_UP_DAYS = 1
"""NHpedia 还有没取过的演员页、或上次同步没做完时, 隔这么多天再同步一次 (NHpedia 每批受 ``nhpedia_pages_per_run`` 限制)."""


def _parse(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    parsed = datetime.fromisoformat(stamp)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def is_due(store: ListStore, *, interval_days: int, refresh_days: int, now: datetime) -> bool:
    latest = [run for source in ListSource for run in await store.last_runs(source, 1)]
    unfinished = [t for r in latest if r.status in ("partial", "failed") and (t := _parse(r.finished_at)) is not None]
    if unfinished:  # 被挡或出错: 隔一天接着补; 从没成功过也不每小时去撞
        return now - max(unfinished) >= timedelta(days=CATCH_UP_DAYS)
    last = max((t for t in [_parse(await store.last_success_at(s)) for s in ListSource] if t is not None), default=None)
    if last is None:
        return True
    if now - last >= timedelta(days=interval_days):
        return True
    stale = (now - timedelta(days=refresh_days)).isoformat(timespec="seconds")
    pending = await store.pages_to_fetch(ListSource.NHPEDIA, 1, stale_before=stale)
    return bool(pending) and now - last >= timedelta(days=CATCH_UP_DAYS)


class PerformerFlagAutoSync:
    def __init__(self, repo: Repository, config: ConfigManager, data_dir: Path) -> None:
        self._repo = repo
        self._config = config
        self._path = data_dir / STORE_FILENAME
        self._last_recompute: float | None = None
        """上次排标记重算的 ``time.monotonic()`` (进程内; 重启后第一次不受限)."""
        self._held_since: float | None = None
        """(fork, Q589) 因为有刮削在排队 / 运行而推迟重算, 从何时 (``time.monotonic()``) 起."""
        self._was_enabled: bool | None = None
        """上一轮看到的「启用」开关 (进程内); 从关变开时记一次「待重算」."""

    async def tick(self) -> int | None:
        """到期就入队, 返回任务 id; 没到期 / 未启用 / 已有任务返回 ``None``."""
        cfg = self._config.hot.performer_flag
        if not (cfg.enabled and cfg.auto_sync and (cfg.av_somurie or cfg.nhpedia)):
            return None
        store = ListStore(self._path)
        try:
            due = await is_due(
                store,
                interval_days=cfg.sync_interval_days,
                refresh_days=cfg.nhpedia_refresh_days,
                now=datetime.now(UTC),
            )
        finally:
            await store.close()
        if not due:
            return None
        with as_system_origin():
            task = await self._repo.create_task_if_none_active(TaskType.PERFORMER_FLAG_SYNC, PerformerFlagSyncPayload())
        return task.id if task is not None else None

    async def tick_recompute(self, *, now: float | None = None) -> bool:
        """有「待重算」标记、且距上次排重算已过最短间隔就排一条 RECOMPUTE (已有排队中的不重复排); 返回是否新建了任务.

        刮削与改别名只记标记, 不各自排任务: 批量刮削时若干分钟内的变动合成一次全量重算.
        这里不清标记: 重算任务拿到锁、开读数据前才认领 (清) 标记, 失败或被取消时写回 (``PerformerFlagRecomputeHandler``);
        排队中的任务被取消 / 跳过时标记还在, 下一轮照样排.
        功能从关变开 (热配置) 时记一次标记: 关着期间的刮削与改别名都没记.
        """
        cfg = self._config.hot.performer_flag
        was_enabled, self._was_enabled = self._was_enabled, cfg.enabled
        if not cfg.enabled:
            return False
        if was_enabled is False:
            self._repo.mark_performer_flags_pending()
        if not self._repo.performer_flags_pending():
            self._held_since = None
            return False
        now = time.monotonic() if now is None else now
        # (fork, Q589) 一批刮削做完再一次重算, 不边取边算; 队列暂停等会让刮削一直排着, 最多等这么久
        if await self._repo.has_active_scrapes():
            if self._held_since is None:
                self._held_since = now
            if now - self._held_since < cfg.recompute_max_wait_hours * 3600:
                return False
        if self._last_recompute is not None and now - self._last_recompute < cfg.recompute_min_interval_minutes * 60:
            return False
        group = await self._repo.queue_performer_flag_recompute()
        self._last_recompute = now
        self._held_since = None
        return group is not None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        next_sync = 0.0
        while True:
            if time.monotonic() >= next_sync:
                next_sync = time.monotonic() + CHECK_INTERVAL
                try:
                    with failures.watch("performer_flag_sync", "演员类别自动同步一直失败"):
                        task_id = await self.tick()
                except Exception:
                    logger.warning("performer flag auto sync check failed", exc_info=True)
                else:
                    if task_id is not None:
                        logger.info("performer flag auto sync queued", task_id=task_id)
            try:
                with failures.watch("performer_flag_recompute", "演员类别重算排队一直失败"):
                    if await self.tick_recompute():
                        logger.info("performer flag recompute queued")
            except Exception:
                logger.warning("performer flag recompute check failed", exc_info=True)
            await asyncio.sleep(RECOMPUTE_CHECK_INTERVAL)
