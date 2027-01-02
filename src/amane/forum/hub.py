"""论坛的进程内共用件: 浏览器配置目录的互斥、登录状态记录、浏览器启动器、系统告警.

论坛会员数据只在完成登录的那个浏览器配置里有效, 所以登录窗口与后台任务共用同一个持久配置目录 (``browser-profiles/forum-x999x``),
而同一个 Firefox 配置目录同一时间只能有一个进程用它: ``ProfileLock`` 是这把锁. 登录窗口开着时后台任务跳过, 后台任务在跑时登录窗口起不来 (状态里是 ``ForumProfileBusy``).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol

import structlog

from ..enums import ForumWindowMode
from .launcher import launch_camoufox
from .profile import ForumLauncher, ForumLaunchOptions, ForumProfileBusy, ProfileLock
from .state import ForumStateStore, LoginStatus

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from ..net.login_window import LoginLauncher

logger = structlog.get_logger()

TARGET_KEY = "forum:x999x"
"""登录窗口管理器里论坛的站点键."""
PROFILE_SUBDIR = "forum-x999x"
DOWNLOADS_SUBDIR = "forum-downloads"
STATE_FILE = "forum-state.json"

IDLE_RETRY_DELAY = timedelta(minutes=15)
"""用户在用电脑而推迟的论坛搜索, 多久之后再试 (``forum.auto.ForumAuto`` 到点补入队)."""
LONG_DEFERRAL = timedelta(hours=24)
"""连续推迟超过这么久记一次 warning (多半是非交互会话 / 读不到输入桌面, 永远等不到「适合启动」)."""

ALERT_LOGIN_REQUIRED = "forum_login_required"
"""系统告警: 论坛登录失效, 需要在设置里点「登录」. 无参数."""
ALERT_CHALLENGE_REQUIRED = "forum_challenge_required"
"""系统告警: 论坛的人机验证没过, 需要在登录窗口里过一次验证. 无参数."""


class AlertSink(Protocol):
    def raise_alert(self, key: str, code: str, severity: Literal["warning", "error"], **params: str) -> bool: ...

    def clear(self, key: str) -> bool: ...


class ForumHub:
    def __init__(
        self, data_dir: Path, *, launcher: ForumLauncher | None = None, alerts: AlertSink | None = None
    ) -> None:
        self.data_dir = data_dir
        self.profile_dir = data_dir / "browser-profiles" / PROFILE_SUBDIR
        self.downloads_dir = data_dir / DOWNLOADS_SUBDIR
        self.lock = ProfileLock()
        self.state = ForumStateStore(data_dir / STATE_FILE)
        self.launcher: ForumLauncher = launcher if launcher is not None else launch_camoufox
        self.alerts = alerts
        self._long_deferral_logged = False

    @staticmethod
    def _at(stamp: float | None) -> datetime | None:
        return datetime.fromtimestamp(stamp, UTC) if stamp is not None else None

    @property
    def retry_at(self) -> datetime | None:
        """因「用户在用电脑」推迟的搜索的重试时刻 (UTC); 落在 ``forum-state.json``, 重启后读回. ``ForumAuto`` 到点入队并清掉."""
        return self._at(self.state.get().retry_at)

    @retry_at.setter
    def retry_at(self, value: datetime | None) -> None:
        self.state.set_deferral(value.timestamp() if value is not None else None, self.state.get().deferred_since)

    @property
    def deferred_since(self) -> datetime | None:
        """连续推迟从什么时候开始 (一次没被推迟的运行清掉); 超过 ``LONG_DEFERRAL`` 记一次 warning."""
        return self._at(self.state.get().deferred_since)

    @deferred_since.setter
    def deferred_since(self, value: datetime | None) -> None:
        self.state.set_deferral(self.state.get().retry_at, value.timestamp() if value is not None else None)

    def defer_retry(self, now: datetime | None = None, *, reason: str = "user_active") -> datetime:
        """记下 ``IDLE_RETRY_DELAY`` 之后再试, 返回重试时刻; 连续推迟超过 ``LONG_DEFERRAL`` 记一次 warning."""
        now = now or datetime.now(UTC)
        retry_at = now + IDLE_RETRY_DELAY
        since = self.deferred_since or now
        self.state.set_deferral(retry_at.timestamp(), since.timestamp())
        logger.info(
            "forum search postponed, retry scheduled",
            reason=reason,
            retry_at=retry_at.isoformat(),
            deferred_since=since.isoformat(),
        )
        if since != now and not self._long_deferral_logged and now - since >= LONG_DEFERRAL:
            self._long_deferral_logged = True
            logger.warning(
                "forum search postponed for over 24 hours; the session may be non-interactive or the input desktop unreadable",
                since=since.isoformat(),
            )
        return retry_at

    def drop_retry(self, reason: str) -> None:
        """只作废重试时刻 (``deferred_since`` 留着), 并记 info 写明原因; 本来就没有重试时刻不记."""
        previous = self.retry_at
        if previous is None:
            return
        self.retry_at = None
        logger.info("forum retry dropped", reason=reason, retry_at=previous.isoformat())

    def clear_deferral(self, reason: str = "not_postponed") -> None:
        """重试作废, 连续推迟的计时清零 (原因写进 info 日志; 本来就没有推迟记录不记)."""
        previous = self.retry_at
        had = previous is not None or self.deferred_since is not None
        self.state.set_deferral(None, None)
        self._long_deferral_logged = False
        if had:
            logger.info("forum deferral cleared", reason=reason, retry_at=previous.isoformat() if previous else None)

    # --- 登录窗口 ---

    def login_launcher(self) -> LoginLauncher:
        """登录窗口用的启动器: 先拿配置目录的锁 (拿不到抛 ``ForumProfileBusy``), 窗口方式固定为可见, 关窗时交还."""

        def launch(profile_dir: Path, proxy: str | None) -> AbstractAsyncContextManager[Any]:
            @asynccontextmanager
            async def session() -> AsyncGenerator[Any]:
                if not self.lock.try_acquire():
                    raise ForumProfileBusy
                try:
                    async with self.launcher(
                        profile_dir, ForumLaunchOptions(proxy, ForumWindowMode.VISIBLE)
                    ) as context:
                        yield context
                finally:
                    self.lock.release()

            return session()

        return launch

    # --- 状态与告警 ---

    def mark_logged_in(self) -> None:
        self.state.mark_logged_in()
        self._clear_alerts()

    def mark_login_required(self) -> None:
        self.state.mark(LoginStatus.LOGGED_OUT)
        if self.alerts is not None:
            self.alerts.raise_alert(ALERT_LOGIN_REQUIRED, ALERT_LOGIN_REQUIRED, "error")

    def mark_challenge_required(self) -> None:
        self.state.mark(LoginStatus.NEEDS_VERIFY)
        if self.alerts is not None:
            self.alerts.raise_alert(ALERT_CHALLENGE_REQUIRED, ALERT_CHALLENGE_REQUIRED, "warning")

    def mark_working(self) -> None:
        """后台任务顺利用上了登录态: 状态回到已登录, 清掉告警 (最近登录时间不动)."""
        if self.state.get().status is not LoginStatus.LOGGED_IN:
            self.state.mark(LoginStatus.LOGGED_IN)
        self.state.visited()  # (fork, Q588)
        self._clear_alerts()

    def _clear_alerts(self) -> None:
        if self.alerts is not None:
            self.alerts.clear(ALERT_LOGIN_REQUIRED)
            self.alerts.clear(ALERT_CHALLENGE_REQUIRED)
