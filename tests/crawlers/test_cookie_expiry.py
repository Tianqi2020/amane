"""站点 cookie 的有效期与导入后的生效证明 (自造假值).

覆盖: 过期的 cookie 不再发送 (直连 / 浏览器渲染 / 来源实例的副本); 导入的 cookie 到达三条出站通道
(普通请求、本地浏览器 ``add_cookies``、solver 请求体与复用 clearance 的直连); javlibrary 专项.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from curl_cffi.requests import Headers
from structlog.testing import capture_logs

from amane.config import SiteConfig
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.http import HttpClient
from amane.enums import BrowserBackendName, BrowserMode
from amane.net.browser import SolverBackend
from amane.net.errors import FailureKind, RequestError, RequestFailure
from tests.net.test_browser import _clearance_ok, _FakeFetcher, _SolverWeb

_CF_PAGE = "<html><script>window._cf_chl_opt = {};</script>Just a moment...</html>"
_JL = "https://www.javlibrary.com"
_FUTURE = time.time() + 90 * 86400
_PAST = time.time() - 60


class _Web:
    def __init__(self, text: str = "<html>ok</html>", fail_first: bool = False) -> None:
        self.calls: list[tuple[str, dict[str, str] | None]] = []
        self.text = text
        self.fail_first = fail_first

    async def acquire(self, url: str) -> None:
        return None

    async def get_text(self, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> str:
        self.calls.append((url, dict((cookies() if callable(cookies) else cookies) or {}) or None))
        if self.fail_first:
            self.fail_first = False
            raise RequestError(
                url, RequestFailure(kind=FailureKind.HTTP_STATUS, message="403", status=403, body=_CF_PAGE.encode())
            )
        return self.text

    async def request(self, method: str, url: str, *, cookies: dict[str, str] | None = None, **_: Any) -> Any:
        self.calls.append((url, dict((cookies() if callable(cookies) else cookies) or {}) or None))
        return SimpleNamespace(headers=Headers(), status_code=200, text=self.text, content=b"", url=url)


def test_config_prunes_orphan_expiry_records() -> None:
    cfg = SiteConfig(cookie={"a": "1"}, cookie_expires={"a": 5.0, "gone": 9.0})
    assert cfg.cookie_expires == {"a": 5.0}
    cfg2 = SiteConfig.model_validate({"cookie": {}, "cookie_expires": {"a": 1.0}})
    assert cfg2.cookie_expires == {}


@pytest.mark.asyncio
async def test_expired_cookie_is_not_sent_direct() -> None:
    """``cookie_expires`` 取不同值, 发出的 Cookie 随之不同."""
    sent: list[dict[str, str] | None] = []
    for expiry in (_FUTURE, _PAST):
        web = _Web()
        view = HttpClient(web=web).for_source(  # type: ignore[arg-type]
            "jl", SiteConfig(cookie={"dm": "x", "session": "y"}, cookie_expires={"dm": expiry}), [_JL]
        )
        await view.get_text(f"{_JL}/cn/")
        sent.append(web.calls[0][1])
    assert sent == [{"dm": "x", "session": "y"}, {"session": "y"}]


@pytest.mark.asyncio
async def test_expiry_is_checked_at_request_time_and_warns_once_without_values() -> None:
    web = _Web()
    soon = time.time() + 1
    view = HttpClient(web=web).for_source(  # type: ignore[arg-type]
        "jl", SiteConfig(cookie={"dm": "SECRETVALUE"}, cookie_expires={"dm": soon}), [_JL]
    )
    await view.get_text(f"{_JL}/a")
    assert web.calls[0][1] == {"dm": "SECRETVALUE"}
    view._cookie_expires["dm"] = time.time() - 1  # 时间越过过期点, 配置没有重建
    with capture_logs() as logs:
        await view.get_text(f"{_JL}/b")
        await view.get_text(f"{_JL}/c")
    assert web.calls[1][1] is None and web.calls[2][1] is None
    warnings = [e for e in logs if e["event"] == "site cookie expired, not sent"]
    assert len(warnings) == 1 and "SECRETVALUE" not in str(logs)


@pytest.mark.asyncio
@pytest.mark.usefixtures("javlibrary_direct_fetch")
async def test_crawler_instance_copy_of_expired_cookie_is_dropped(tmp_path: Path) -> None:
    web = _Web()
    cfg = SiteConfig(cookie={"dm": "x", "session": "y"}, cookie_expires={"dm": _PAST})
    factory = CrawlerFactory(HttpClient(web=web), {"javlibrary": cfg}, data_dir=tmp_path)  # type: ignore[arg-type]
    crawler = await factory.get("javlibrary")
    assert crawler is not None and crawler.cookies == {"session": "y"}
    await crawler.client.get_html(f"{_JL}/cn/", cookies=crawler.cookies)
    assert web.calls[0][1] == {"session": "y"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("javlibrary_direct_fetch")
async def test_javlibrary_direct_path_carries_cookie(tmp_path: Path) -> None:
    web = _Web()
    cfg = SiteConfig(cookie={"dm": "x", "session": "y"}, cookie_expires={"dm": _FUTURE})
    factory = CrawlerFactory(HttpClient(web=web), {"javlibrary": cfg}, data_dir=tmp_path)  # type: ignore[arg-type]
    crawler = await factory.get("javlibrary")
    assert crawler is not None
    assert await crawler._scrape(f"{_JL}/cn/?v=x") is None  # 假页面解析不出结果, 只看出站请求
    await crawler.client.get_html(f"{_JL}/cn/vl_searchbyid.php?keyword=ABC-1")
    assert [c for _, c in web.calls] == [{"dm": "x", "session": "y"}] * len(web.calls) and web.calls


class _SolverBrowser:
    """HttpClient 与真实 SolverBackend 之间的最小接线 (与 ``BrowserPool`` 对 solver 的转发一致)."""

    def __init__(self, solver: SolverBackend) -> None:
        self.solver = solver

    def resolve(self, backend: Any = None) -> tuple[BrowserBackendName, ...]:
        return (BrowserBackendName.SOLVER,)

    def has_usable_backend(self, backend: Any = None) -> bool:
        return True

    async def get_page(self, url: str, **kw: Any) -> Any:
        return await self.solver.get_page(
            url,
            scope=kw["scope"],
            cookies=kw["cookies"],
            headers=kw["headers"],
            timeout=kw["timeout"],
            proxy=kw["proxy"],
        )


def _clearance_handler(payload: dict[str, Any]) -> object:
    if payload["cmd"] == "sessions.create":
        return (400, {"status": "error", "message": "unsupported"})
    return _clearance_ok(payload["url"])


@pytest.mark.asyncio
async def test_javlibrary_auto_escalation_solver_and_clearance_reuse_carry_cookie() -> None:
    """auto 模式: 直连命中挑战 → solver 请求体带 cookie → 之后复用 clearance 的直连也带 cookie (过期项除外)."""
    solver_web = _SolverWeb(_clearance_handler)
    fetcher = _FakeFetcher([(200, "<html>direct</html>")])
    solver = SolverBackend(
        web_provider=lambda: solver_web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        reuse_clearance=True,
        clearance_fetcher=fetcher,
        reuse_proxy="",
    )
    web = _Web(fail_first=True)
    cfg = SiteConfig(
        cookie={"dm": "x", "session": "y", "old": "z"},
        cookie_expires={"dm": _FUTURE, "old": _PAST},
        use_browser=BrowserMode.AUTO,
        browser_backend=[BrowserBackendName.SOLVER],
    )
    view = HttpClient(web=web, browser=_SolverBrowser(solver)).for_source("javlibrary", cfg, [_JL])  # type: ignore[arg-type]

    await view.get_html(f"{_JL}/cn/a")  # 直连 403 挑战 → 升级到 solver
    await view.get_html(f"{_JL}/cn/b")  # 复用 clearance 直连

    assert web.calls[0][1] == {"dm": "x", "session": "y"}
    get_payload = next(c for c in solver_web.calls if c["cmd"] == "request.get")
    assert sorted((c["name"], c["value"]) for c in get_payload["cookies"]) == [("dm", "x"), ("session", "y")]
    assert fetcher.calls[0][0] == f"{_JL}/cn/b"
    assert fetcher.calls[0][2] == {"cf_clearance": "abc", "dm": "x", "session": "y"}


@pytest.mark.asyncio
async def test_imported_cf_clearance_does_not_override_solver_clearance_on_reuse() -> None:
    """导入的 cf_clearance 绑的是另一个 UA / 出口: 复用 solver clearance 直连时以 solver 的为准."""
    solver_web = _SolverWeb(_clearance_handler)
    fetcher = _FakeFetcher([(200, "<html>direct</html>")])
    solver = SolverBackend(
        web_provider=lambda: solver_web,  # type: ignore[arg-type]
        url="http://solver.test:8191",
        default_timeout=1000,
        reuse_clearance=True,
        clearance_fetcher=fetcher,
        reuse_proxy="",
    )
    cfg = SiteConfig(
        cookie={"cf_clearance": "imported", "session": "y"},
        use_browser=BrowserMode.AUTO,
        browser_backend=[BrowserBackendName.SOLVER],
    )
    view = HttpClient(web=_Web(fail_first=True), browser=_SolverBrowser(solver)).for_source("javlibrary", cfg, [_JL])  # type: ignore[arg-type]

    await view.get_html(f"{_JL}/cn/a")
    await view.get_html(f"{_JL}/cn/b")

    assert fetcher.calls[0][2] == {"cf_clearance": "abc", "session": "y"}


class _Ctx:
    def __init__(self) -> None:
        self.cookies: list[dict[str, str]] = []

    async def add_cookies(self, cookies: Any) -> None:
        self.cookies = list(cookies)

    async def set_extra_http_headers(self, headers: Any) -> None:
        return None

    async def new_page(self) -> Any:
        raise RuntimeError("stop after cookies")  # add_cookies 已执行; 页面不是本测试关心的


@pytest.mark.asyncio
async def test_local_browser_add_cookies_receives_live_cookies() -> None:
    """渲染路径把合并后的 (已剔除过期) cookie 交给浏览器后端, 本地后端用 ``add_cookies`` 注入."""
    from amane.net.browser import _LocalBackend

    ctx = _Ctx()

    class _Backend(_LocalBackend):
        async def _launch(self, stack: Any) -> Any:  # pragma: no cover - 不会走到
            raise AssertionError

        async def _context(self, scope: str, proxy: str | None) -> Any:
            return ctx

    backend = _Backend(proxy=None, default_timeout=1000)

    class _Browser:
        def resolve(self, backend_names: Any = None) -> tuple[BrowserBackendName, ...]:
            return (BrowserBackendName.CAMOUFOX,)

        async def get_page(self, url: str, **kw: Any) -> Any:
            return await backend.get_page(url, scope=kw["scope"], cookies=kw["cookies"], timeout=1000)

    cfg = SiteConfig(cookie={"dm": "x", "old": "z"}, cookie_expires={"old": _PAST}, use_browser=BrowserMode.ALWAYS)
    view = HttpClient(web=_Web(), browser=_Browser()).for_source("javlibrary", cfg, [_JL])  # type: ignore[arg-type]
    with pytest.raises(RequestError):
        await view.get_html(f"{_JL}/cn/")
    assert ctx.cookies == [{"name": "dm", "value": "x", "url": f"{_JL}/cn/"}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("javlibrary_direct_fetch")
async def test_logged_out_page_warns_once_for_probe_sites_without_values(tmp_path: Path) -> None:
    web = _Web(text='<html><title>登入 - JAVLibrary</title><input type="password"></html>')
    cfg = SiteConfig(cookie={"dm": "SECRETVALUE"})
    factory = CrawlerFactory(HttpClient(web=web), {"javlibrary": cfg}, data_dir=tmp_path)  # type: ignore[arg-type]
    crawler = await factory.get("javlibrary")
    assert crawler is not None
    with capture_logs() as logs:
        await crawler.client.get_html(f"{_JL}/cn/")
        await crawler.client.get_html(f"{_JL}/cn/")
    warnings = [e for e in logs if e["event"] == "site cookie configured but page looks logged out"]
    assert len(warnings) == 1 and "SECRETVALUE" not in str(logs)
