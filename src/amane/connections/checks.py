"""登录检查: 手动测试与每 30 分钟一次的定时检查共用 (复用 ``crawlers.login_probe.check_login``).

定时检查走各站自己的请求栈 (限速桶、代理、浏览器决策), 一次只取一个探测页; 站点正被暂停 (账号停用、登录熔断、请求预算用完、
匿名登录墙冷却) 时不发请求. 结果只写进 ``connection_log`` (状态与时间), 不改设置、不改熔断状态、不改 cookie.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

import structlog

from .. import failures  # (fork)
from ..crawlers.base import Crawler
from ..crawlers.login_probe import LoginCheck, LoginState, check_login
from ..net.anon_wall import anon_walls
from ..net.proxy_pool import login_exit
from ..net.site_session import account_bound
from .collector import login_cookie_state
from .log import TRIGGER_MANUAL, TRIGGER_SCHEDULED, connection_log
from .sites import LoginSite, login_targets

if TYPE_CHECKING:
    from ..app.runtime import AppRuntime

logger = structlog.get_logger()

CHECK_INTERVAL_S = 1800.0
FIRST_CHECK_DELAY_S = 120.0
SITE_GAP_S = 5.0


def record_check(site: str, trigger: str, result: LoginCheck) -> None:
    """把一次登录检查的结论记进状态页的记录 (只有状态、时间与固定的标记 / 失败类别)."""
    detail = result.marker or (str(result.reason) if result.reason is not None else None)
    if result.failure is not None and result.reason is not None:
        detail = f"{result.reason}:{result.failure}"
    connection_log().observe(site, trigger, str(result.state), detail)


def skip_reason(runtime: AppRuntime, site: LoginSite, now: float, *, manual: bool = False) -> str | None:
    """不该发检查请求的原因 (固定类别); ``None`` = 可以检查. ``manual``: 用户主动检查不受浏览器失败暂停限制, 定时检查在暂停期间不发."""
    sessions = runtime.sessions
    if sessions is not None:
        if sessions.suspension(site.key) is not None:
            return "suspended"
        session = sessions.get(site.key)
        if session is not None:
            if session.circuit_open():
                return "circuit_open"
            if session.budget_exhausted(now):
                return "budget_exhausted"
    if any(s.site == site.key and s.paused for s in anon_walls().status()):
        return "anon_wall"
    browser = getattr(runtime, "browser", None)
    if not manual and browser is not None and browser.paused(site.key):
        return "browser_paused"
    return None


async def check_site(runtime: AppRuntime, site: LoginSite, trigger: str = TRIGGER_SCHEDULED) -> str | None:
    """检查一个站; 返回跳过原因 (没发请求) 或 ``None`` (已检查并记录)."""
    if not site.enabled:
        return "account_disabled"
    if site.account is not None and login_exit(runtime.config.hot, site.site, site.account) is None:
        return "unknown_exit"  # 带着它的 cookie 从别的 IP 发出会掉登录
    now = time.time()
    cfg = site.entry(runtime.config.hot.scraping.site_config.get(site.site))
    has_cookie, _expired, _ = login_cookie_state(site, cfg, now)
    if site.probe is None or not has_cookie:
        return "no_cookie"
    manual = trigger == TRIGGER_MANUAL
    reason = skip_reason(runtime, site, now, manual=manual)
    if reason is not None:
        return reason
    crawler = await runtime.factory.get(site.site)
    if not isinstance(crawler, Crawler) or (site.account is None and not crawler.cookies):
        return "no_cookie"
    with account_bound(site.key):  # (fork) 多账号: 用这个账号的 cookie 与出口
        result = await check_login(
            crawler.client, site.probe, crawler.base_url, crawler.cookies, crawler.headers, bypass_pause=manual
        )
    record_check(site.key, trigger, result)
    logger.info("login check", site=site.key, trigger=trigger, state=result.state, reason=result.reason)
    return None


class ConnectionChecker:
    """每 ``CHECK_INTERVAL_S`` 对配了登录 cookie 的站做一次轻量登录检查 (站与站之间隔 ``SITE_GAP_S`` 秒)."""

    def __init__(
        self, runtime: AppRuntime, *, interval: float = CHECK_INTERVAL_S, first_delay: float = FIRST_CHECK_DELAY_S
    ):
        self._runtime = runtime
        self._interval = interval
        self._first_delay = first_delay
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop(), name="connection-checker")

    async def aclose(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        await asyncio.sleep(self._first_delay)
        while True:
            try:
                await self.tick()
                failures.ok("connection_check")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("connection_check", "连接检查一直失败, 显示的状态是旧的", exc)
                logger.warning("connection check tick failed", exc_info=True)
            await asyncio.sleep(self._interval)

    async def tick(self) -> dict[str, str | None]:
        """检查一轮; 返回每个站的结果 (``None`` = 已检查, 否则是跳过原因)."""
        outcome: dict[str, str | None] = {}
        for site in login_targets(self._runtime.config.hot.scraping.site_config):
            try:
                outcome[site.key] = await check_site(self._runtime, site)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("login check failed", site=site.key, exc_info=True)
                outcome[site.key] = "error"
            if outcome[site.key] is None:
                await asyncio.sleep(SITE_GAP_S)
        return outcome


__all__ = ["TRIGGER_MANUAL", "ConnectionChecker", "LoginState", "check_site", "record_check", "skip_reason"]
