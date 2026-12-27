"""(fork) ``net.clearance_gate.ClearanceGate`` 的实现: 复用取页面那条路的过盾记录 (``net.browser.SolverBackend``).

没有可用记录时, 用该来源的 ``solver_only`` 视图打开它的过盾页 (``CrawlerProfile.solver_warmup_url``): 限速、失败暂停、换会话都和取页面一样.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..net.anon_wall import SKIP_DETAILS_ALL
from ..net.errors import BROWSER_PAUSED_DETAIL, FailureKind, RequestError, RequestFailure, SourceError
from ..net.exit_errors import ExitsUnavailable

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from ..net.browser import BrowserPool
    from ..net.clearance_gate import DirectAccess
    from .http import HttpClient


_NO_CLEARANCE_COOLDOWN_S = 600.0
"""过盾页打开了仍没拿到记录: 该来源这么久 (秒) 内不再为直连下载去打开它. 取值是我们定的, 与熔断冷却同长."""


def _not_asked(exc: SourceError) -> bool:
    """过盾页请求根本没发出去 (预算 / 份额 / 熔断 / 账号停用 / 匿名登录墙 / 浏览器暂停 / 出口整站冷却): 不算拿不到记录,
    不进上面的冷却 (任务取消同样不进). 真发出去而被限流 (429、限速页) 的照样进."""
    return isinstance(exc, ExitsUnavailable) or exc.detail in SKIP_DETAILS_ALL or exc.detail == BROWSER_PAUSED_DETAIL


class SolverClearanceGate:
    def __init__(
        self, browser: BrowserPool, sites: Mapping[str, tuple[str, str]], view: Callable[[str], HttpClient]
    ) -> None:
        """``sites``: 主机 -> (来源, 过盾页); ``view``: 来源 -> 取它页面用的 ``HttpClient`` 视图."""
        self._browser = browser
        self._sites = dict(sites)
        self._view = view
        self._locks: dict[str, asyncio.Lock] = {}
        self._retry_after: dict[
            str, tuple[float, str]
        ] = {}  # 来源 -> (可再开过盾页的时刻 (monotonic), 上次为什么没拿到)

    def handles(self, host: str) -> bool:
        return host.lower() in self._sites

    def _site(self, url: str) -> tuple[str, str]:
        return self._sites[(urlsplit(url).hostname or "").lower()]

    async def access(self, url: str) -> DirectAccess:
        scope, warmup = self._site(url)
        self._check_allowed(url, scope)
        client = self._view(scope)
        try:
            proxy = client.render_proxy(url)
        except SourceError as exc:
            raise _unavailable(url, _why(exc)) from exc
        found = self._browser.solver_access(scope, url, proxy)
        if found is None:
            async with self._locks.setdefault(scope, asyncio.Lock()):  # 一批图同时要: 只验证一次
                found = self._browser.solver_access(scope, url, proxy)
                if found is None:
                    found = await self._warm_up(url, scope, warmup, client, proxy)
        return found

    async def _warm_up(self, url: str, scope: str, warmup: str, client: HttpClient, proxy: str | None) -> DirectAccess:
        self._check_allowed(url, scope)  # 排队期间可能刚熔断
        until, last = self._retry_after.get(scope, (0.0, ""))
        if time.monotonic() < until:
            raise _unavailable(url, f"no clearance last time ({last}), cooling down")
        try:
            await client.get_html(warmup)
        except SourceError as exc:
            if not _not_asked(exc):
                self._cool_down(scope, _why(exc))
            raise _unavailable(url, _why(exc)) from exc
        found = self._browser.solver_access(scope, url, proxy)
        if found is None:
            self._cool_down(scope, "solver gave no clearance")
            raise _unavailable(url, "solver gave no clearance")
        return found

    def _cool_down(self, scope: str, why: str) -> None:
        self._retry_after[scope] = (time.monotonic() + _NO_CLEARANCE_COOLDOWN_S, why)

    def _check_allowed(self, url: str, scope: str) -> None:
        if not self._browser.solver_reuse_allowed(scope):
            raise _unavailable(url, "clearance reuse is off or cooling down")

    def succeeded(self, url: str, access: DirectAccess) -> None:
        self._browser.solver_access_ok(self._site(url)[0], access)

    def rejected(self, url: str, access: DirectAccess, reason: str) -> None:
        self._browser.solver_access_rejected(self._site(url)[0], access, reason)


def _why(exc: SourceError) -> str:
    return f"{exc.reason}: {exc.detail}" if exc.detail else str(exc.reason)


def _unavailable(url: str, why: str) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.UNEXPECTED, message=f"clearance unavailable: {why}"))
