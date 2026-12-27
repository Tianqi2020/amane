"""(fork) ``net.clearance_gate.ClearanceGate`` 的实现: 复用取页面那条路的过盾记录 (``net.browser.SolverBackend``).

没有可用记录时, 用该来源的 ``solver_only`` 视图打开它的过盾页 (``CrawlerProfile.solver_warmup_url``): 限速、失败暂停、换会话都和取页面一样.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..net.errors import FailureKind, RequestError, RequestFailure, SourceError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from ..net.browser import BrowserPool
    from ..net.clearance_gate import DirectAccess
    from .http import HttpClient


class SolverClearanceGate:
    def __init__(
        self, browser: BrowserPool, sites: Mapping[str, tuple[str, str]], view: Callable[[str], HttpClient]
    ) -> None:
        """``sites``: 主机 -> (来源, 过盾页); ``view``: 来源 -> 取它页面用的 ``HttpClient`` 视图."""
        self._browser = browser
        self._sites = dict(sites)
        self._view = view
        self._locks: dict[str, asyncio.Lock] = {}

    def handles(self, host: str) -> bool:
        return host.lower() in self._sites

    def _site(self, url: str) -> tuple[str, str]:
        return self._sites[(urlsplit(url).hostname or "").lower()]

    async def access(self, url: str) -> DirectAccess:
        scope, warmup = self._site(url)
        client = self._view(scope)
        try:
            proxy = client.render_proxy(url)
            found = self._browser.solver_access(scope, url, proxy)
            if found is None:
                async with self._locks.setdefault(scope, asyncio.Lock()):  # 一批图同时要: 只验证一次
                    found = self._browser.solver_access(scope, url, proxy)
                    if found is None:
                        await client.get_html(warmup)
                        found = self._browser.solver_access(scope, url, proxy)
        except SourceError as exc:
            raise _unavailable(url, str(exc.reason)) from None
        if found is None:
            raise _unavailable(url, "solver gave no clearance")
        return found

    def succeeded(self, url: str, access: DirectAccess) -> None:
        self._browser.solver_access_ok(self._site(url)[0], access)

    def rejected(self, url: str, access: DirectAccess, reason: str) -> None:
        self._browser.solver_access_rejected(self._site(url)[0], access, reason)


def _unavailable(url: str, why: str) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.UNEXPECTED, message=f"clearance unavailable: {why}"))
