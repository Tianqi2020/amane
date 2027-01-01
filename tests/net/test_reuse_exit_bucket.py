"""(fork, Q485) 全局代理与过盾复用代理都设、又不相同时, 限速许可按每个请求实际走的出口归桶."""

from __future__ import annotations

from typing import Any

import pytest

from amane.enums import BrowserBackendName
from amane.net.browser import BrowserPool, SolverBackend
from amane.net.http import current_render_exit, render_exit

GLOBAL = "http://global.exit.test:1"
REUSE = "http://reuse.exit.test:2"
SITE = "http://site.exit.test:3"
_SOLUTION = {
    "response": "<html>ok</html>",
    "status": 200,
    "userAgent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/142.0.0.0 Safari/537.36",
    "cookies": [{"name": "cf_clearance", "value": "FAKE", "domain": ".example.org"}],
}


class _Reply:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.status_code, self._payload = 200, payload
        self.headers: dict[str, str] = {}

    def json(self) -> dict[str, Any]:
        return self._payload

    @property
    def content(self) -> bytes:
        import json

        return json.dumps(self._payload).encode()

    @property
    def text(self) -> str:
        return self.content.decode()


def _solver(charged: list[object], reuse: str) -> SolverBackend:
    class Web:
        async def request(self, method: str, url: str, **kwargs: Any) -> _Reply:
            cmd = kwargs["json"]["cmd"]
            return _Reply({"status": "ok"} if cmd.startswith("sessions.") else {"status": "ok", "solution": _SOLUTION})

    async def acquire(url: str) -> None:
        charged.append(current_render_exit())

    async def fetch(*args: object) -> tuple[int, str]:
        return 200, "<html>direct</html>"

    async def post(*args: object) -> tuple[int, str]:
        return 200, "ok"

    return SolverBackend(
        web_provider=lambda: Web(),  # type: ignore[arg-type,return-value]
        url="http://solver.test:8191",
        default_timeout=1000,
        reuse_clearance=True,
        reuse_proxy=reuse,
        acquire=acquire,
        covered=lambda: True,
        clearance_fetcher=fetch,
        clearance_poster=post,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("proxy", "reuse", "actual"),
    [(None, REUSE, REUSE), (SITE, REUSE, SITE), (None, "", None)],
    ids=["reuse-proxy", "site-proxy", "reuse-direct"],
)
async def test_clearance_reuse_is_charged_to_the_exit_it_leaves_from(
    proxy: str | None, reuse: str, actual: str | None
) -> None:
    charged: list[object] = []
    solver = _solver(charged, reuse)
    with render_exit(proxy or GLOBAL):  # 调用方按这个出口取了这一页的许可
        await solver.get_page("https://example.org/1", scope="example", proxy=proxy)
        charged.clear()
        html, _ = await solver.get_page("https://example.org/2", scope="example", proxy=proxy)
    assert html == "<html>direct</html>"
    assert charged == ([] if actual == (proxy or GLOBAL) else [(actual,)])


@pytest.mark.asyncio
async def test_solver_fetch_and_form_post_are_charged_to_the_reuse_exit() -> None:
    charged: list[object] = []
    solver = _solver(charged, REUSE)
    with render_exit(GLOBAL):
        await solver.get_page("https://example.org/1", scope="example")
    assert charged == [(REUSE,)]
    charged.clear()
    with render_exit(GLOBAL):
        await solver.post_form("https://example.org/post", data={"a": "1"}, cookies={"s": "FAKE"}, scope="example")
    assert charged == [(REUSE,)]


def test_pool_tells_the_local_browser_exit_from_the_solver_exit() -> None:
    def pool(proxy: str | None, reuse: str) -> BrowserPool:
        return BrowserPool(
            default_backends=[BrowserBackendName.SOLVER],
            solver_url="http://solver.test:8191",
            proxy=proxy,
            web_client=None,  # type: ignore[arg-type]
            timeout_ms=1000,
            solver_reuse_proxy=reuse,
        )

    both = pool(GLOBAL, REUSE)
    assert (both.default_proxy, both.solver_exit, both.has_default_proxy) == (None, REUSE, True)
    direct = pool(GLOBAL, "")
    assert (direct.default_proxy, direct.solver_exit, direct.has_default_proxy) == (None, None, False)
    for backend in (BrowserBackendName.PATCHRIGHT, BrowserBackendName.CAMOUFOX):  # (Q588 ①) 本机过盾直连
        assert direct._instance(backend)._proxy is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_solver_request_and_direct_reuse_share_the_direct_bucket() -> None:
    charged: list[object] = []
    solver = _solver(charged, "")
    with render_exit(GLOBAL):
        await solver.get_page("https://example.org/1", scope="example")
        await solver.get_page("https://example.org/2", scope="example")
    assert charged == [(None,), (None,)]
