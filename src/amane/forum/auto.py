"""定时任务: 后台循环按设置 ``forum.cron`` (``forum.cron_local`` 开时按本机时间, 否则 UTC; 新装默认本机 04:00) 入队 ``FORUM_SEARCH`` (与手动「立即搜索」同一路径, 已有搜索在排队 / 运行时不重复入队;
续登录任务不挡搜索: 排着的并成这次搜索, 在跑的让搜索排在它后面).

总开关 ``forum.enabled`` 关着不入队.

用户在用电脑时任务推迟 (``StopReason.USER_ACTIVE``, 处理器让 ``ForumHub.defer_retry``): 15 分钟后 ``tick`` 再入队同样的任务 (不管这次推迟的是定时还是手动「立即搜索」), 一直到下一个 cron 触发时刻为止
(那时按 cron 正常入队并清掉重试, 一天一个「当天」); 重试时仍不空闲就再推迟 15 分钟. 重试时刻落在 ``forum-state.json``, 重启后读回 (已过期的下一次 ``tick`` 照常处理).
 进程重启后从下一个触发时刻起算, 不补跑错过的 (到期的追踪项下次照常处理); 改了 cron 马上按新值重算.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..db.models import TaskType
from ..db.task_group_context import as_system_origin
from ..handlers.models import ForumSearchPayload
from ..scheduler.cron import next_run_after
from .hub import IDLE_RETRY_DELAY
from .offscreen import keepalive_config, launch_blocker
from .state import LoginStatus

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..config import ConfigManager, ForumConfig
    from ..db.repository import Repository
    from .errors import StopReason
    from .hub import ForumHub

logger = structlog.get_logger()

CHECK_INTERVAL = 60.0
FIRST_DELAY = 180.0


def next_run_at(cron: str, now: datetime, local: bool = False) -> datetime:
    """``now`` 之后的下一次触发时间 (UTC). ``local`` 为真时 cron 各字段是本机时间 (``forum.cron_local``), 否则是 UTC."""
    return next_run_after(cron, local, now)


class ForumAuto:
    def __init__(
        self,
        repo: Repository,
        config: ConfigManager,
        hub: ForumHub | None = None,
        blocker: Callable[[ForumConfig], StopReason | None] | None = None,
    ) -> None:
        self._repo = repo
        self._config = config
        self._hub = hub
        self._blocker = blocker or (lambda c: launch_blocker(c.window_mode, c.idle_minutes))
        self._next: datetime | None = None
        self._cron: tuple[str, bool] | None = None
        self._kept_tried: datetime | None = None  # (fork, Q588)

    async def tick(self, now: datetime | None = None) -> int | None:
        """到点入队, 返回任务 id; 没到点 / 未启用 / 已有任务返回 ``None``."""
        now = now or datetime.now(UTC)
        task_id = await self._search_tick(now)
        return task_id if task_id is not None else await self._keepalive_tick(now)

    async def _keepalive_tick(self, now: datetime) -> int | None:
        """(fork, Q588) 登录着、超过设定时间没用过论坛: 排一次只续登录的任务."""
        cfg = self._config.hot.forum
        if not cfg.enabled or not cfg.keepalive_hours or self._hub is None:
            return None
        state = self._hub.state.get()
        seen = max(state.visited_at or 0.0, state.last_login_at or 0.0)
        if state.status is not LoginStatus.LOGGED_IN or not seen or now.timestamp() - seen < cfg.keepalive_hours * 3600:
            return None
        retry = timedelta(minutes=cfg.keepalive_retry_minutes)
        if self._kept_tried is not None and now - self._kept_tried < retry:
            return None
        if TaskType.FORUM_SEARCH in self._config.hot.worker.held_types:  # 这类任务被扣住: 排了也不会跑
            return None
        if self._blocker(keepalive_config(cfg)) is not None:  # 用户在用电脑 / 锁屏 / 全屏: 不开浏览器, 也不算试过
            return None
        with as_system_origin():
            task = await self._repo.create_task_if_none_active(
                TaskType.FORUM_SEARCH, ForumSearchPayload(keepalive=True)
            )
        if task is None:
            return None
        self._kept_tried = now
        return task.id

    async def _search_tick(self, now: datetime) -> int | None:
        cfg = self._config.hot.forum
        if not cfg.enabled:
            self._next = None
            self._clear_retry("disabled")
            return None
        if self._next is None or self._cron != (cfg.cron, cfg.cron_local):
            if self._next is None:
                self._expire_stale_deferral(cfg, now)  # 启动后第一次检查: 停机期间过期的重试与计时不补
            self._cron = (cfg.cron, cfg.cron_local)
            self._next = next_run_at(cfg.cron, now, cfg.cron_local)
            return None
        if now < self._next:
            retry_at = self._hub.retry_at if self._hub is not None else None
            if retry_at is None or now < retry_at:
                return None
            if next_run_at(cfg.cron, retry_at - IDLE_RETRY_DELAY, cfg.cron_local) <= now:
                self._drop_retry("superseded_by_schedule")  # 推迟之后已经到过一次定时: 取代这次重试, 不补跑
                return None
            # 推迟的搜索到点再试 (下一个 cron 触发时刻之前才会走到这里). 现在仍不适合启动浏览器 (用户在用电脑 / 锁屏 / 全屏)
            # 就不建任务, 只把重试时刻往后推; 入队成功才清掉重试时刻
            logger.info("forum retry due", retry_at=retry_at.isoformat())
            if self._hub is not None and (blocked := self._blocker(cfg)) is not None:
                self._hub.defer_retry(now, reason=str(blocked))
                return None
            task_id = await self._enqueue()
            if task_id is not None:
                self._drop_retry("enqueued")
            else:
                logger.debug("forum retry kept: a forum search is already queued or running")
            return task_id
        self._next = next_run_at(cfg.cron, now, cfg.cron_local)
        self._drop_retry(
            "superseded_by_schedule"
        )  # 下一次定时到了: 它取代还没做的重试 (连续推迟的计时不清, 由处理器在真正没被推迟时清)
        return await self._enqueue()

    def _expire_stale_deferral(self, cfg: ForumConfig, now: datetime) -> None:
        """进程刚起来读回的推迟记录: 推迟之后已经到过一次定时的重试作废 (``superseded_by_schedule``, 不补跑).

        连续推迟的计时按「停机多久」判断: 重试时刻早于现在超过两个重试间隔, 说明停过机, 计时重新开始 (只清 ``deferred_since``, 不动重试时刻),
        不把停机时间算成「连续推迟超过 24 小时」; 只是短暂重启 (含每天重启一次) 的计时照旧, 24 小时的 warning 仍会出现."""
        hub = self._hub
        if hub is None:
            return
        retry_at = hub.retry_at
        if retry_at is not None and next_run_at(cfg.cron, retry_at - IDLE_RETRY_DELAY, cfg.cron_local) <= now:
            self._drop_retry("superseded_by_schedule")
        if retry_at is not None and hub.deferred_since is not None and now - retry_at > 2 * IDLE_RETRY_DELAY:
            hub.deferred_since = None
            logger.info("forum deferral timer reset after downtime", reason="stale_after_restart")

    def _drop_retry(self, reason: str) -> None:
        """只作废重试时刻; ``deferred_since`` 留给处理器 (入队的任务可能又被推迟)."""
        if self._hub is not None:
            self._hub.drop_retry(reason)

    def _clear_retry(self, reason: str) -> None:
        if self._hub is not None:
            self._hub.clear_deferral(reason)

    async def _enqueue(self) -> int | None:
        with as_system_origin():
            task = await self._repo.create_task_if_none_active(TaskType.FORUM_SEARCH, ForumSearchPayload())
        return task.id if task is not None else None

    async def run_forever(self) -> None:
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                with failures.watch("forum_auto", "论坛自动检查一直失败"):
                    task_id = await self.tick()
            except Exception:
                logger.warning("forum auto check failed", exc_info=True)
            else:
                if task_id is not None:
                    logger.info("forum search auto queued", task_id=task_id)
            await asyncio.sleep(CHECK_INTERVAL)
