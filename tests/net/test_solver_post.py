"""经 solver 的表单 POST: 请求负载 (FlareSolverr 兼容 ``request.post``)、错误映射、未配 solver 的明确报错、与渲染共用的限速与预算."""

from __future__ import annotations

from typing import Any

import pytest

from amane.crawlers.http import HttpClient
from amane.enums import BrowserBackendName
from amane.net.browser import BrowserPool, FormPostResult, SolverBackend
from amane.net.errors import FailureKind, FailureReason, RequestError, SourceError
from amane.net.site_session import BUDGET_EXHAUSTED_DETAIL

pytestmark = pytest.mark.asyncio(loop_scope="function")

URL = "https://www.javlibrary.com/ajax/ajax_cv_favoriteadd.php"
SECRET = "FAKE-COOKIE-VALUE"


class _Resp:
    def __init__(self, payload: object, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> object:
        if isinstance(self._payload, ValueError):
            raise self._payload
        return self._payload


class _Web:
    """solver 通道的替身: 记录出站请求, 按编程应答; 兼作 ``HttpClient`` 的 WebClient (限速许可 / 预算)."""

    def __init__(self, responses: list[object] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.acquired: list[str] = []
        self.budget_left: int | None = None

    async def request(self, method: str, url: str, **kwargs: Any) -> _Resp:
        self.calls.append((method, url, kwargs))
        result = self._responses.pop(0)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, tuple):
            return _Resp(result[1], result[0])
        return _Resp(result)

    async def acquire(self, url: str) -> None:
        if self.budget_left is not None:
            if self.budget_left <= 0:
                raise SourceError(FailureReason.RATE_LIMITED, url=url, detail=BUDGET_EXHAUSTED_DETAIL)
            self.budget_left -= 1
        self.acquired.append(url)


def _solver(web: _Web) -> SolverBackend:
    return SolverBackend(web_provider=lambda: web, url="http://solver.test:8191/", default_timeout=20000)  # type: ignore[arg-type]


_OK = {"status": "ok", "solution": {"response": "OK", "status": 200}}


async def test_post_form_payload_is_flaresolverr_request_post_without_session() -> None:
    web = _Web([_OK])

    result = await _solver(web).post_form(
        URL, data={"type": "3", "targetid": "585446"}, cookies={"session": SECRET}, timeout=30000
    )

    assert result == FormPostResult(status=200, body="OK")
    assert len(web.calls) == 1  # 没有建会话那一步
    method, url, kwargs = web.calls[0]
    assert (method, url) == ("POST", "http://solver.test:8191/v1")
    payload = kwargs["json"]
    assert payload["cmd"] == "request.post"
    assert payload["url"] == URL
    assert payload["postData"] == "type=3&targetid=585446"
    assert payload["maxTimeout"] == 30000
    assert payload["cookies"] == [{"name": "session", "value": SECRET}]
    assert "session" not in payload  # 不用 solver 会话
    assert payload["headers"] == {"Content-Type": "application/x-www-form-urlencoded"}
    assert kwargs["use_proxy"] is False and kwargs["max_attempts"] == 1


async def test_post_form_encodes_values_and_forwards_proxy_but_omits_empty_cookies() -> None:
    web = _Web([_OK])

    await _solver(web).post_form(URL, data={"a": "x y&z", "b": "é"}, proxy="http://user:pw@127.0.0.1:25970")

    payload = web.calls[0][2]["json"]
    assert payload["postData"] == "a=x+y%26z&b=%C3%A9"
    assert payload["proxy"] == {"url": "http://127.0.0.1:25970", "username": "user", "password": "pw"}
    assert "cookies" not in payload
    assert payload["maxTimeout"] == 20000  # 默认超时


@pytest.mark.parametrize(
    ("responses", "kind", "reason"),
    [
        (
            [{"status": "error", "message": "Challenge not solved"}],
            FailureKind.UNEXPECTED,
            FailureReason.CLOUDFLARE_CHALLENGE,
        ),
        ([{"status": "error", "message": "Timeout after 60000 ms"}], FailureKind.TIMEOUT, FailureReason.TIMEOUT),
        ([{"status": "error", "message": "boom"}], FailureKind.UNEXPECTED, FailureReason.UNEXPECTED),
        ([{"status": "ok"}], FailureKind.UNEXPECTED, FailureReason.UNEXPECTED),
        ([{"status": "ok", "solution": {"status": 200}}], FailureKind.UNEXPECTED, FailureReason.UNEXPECTED),
        (
            [{"status": "ok", "solution": {"response": "x", "status": "200"}}],
            FailureKind.UNEXPECTED,
            FailureReason.UNEXPECTED,
        ),
        ([(502, ValueError("not json"))], FailureKind.HTTP_STATUS, FailureReason.SERVER_ERROR),
        ([(200, ValueError("not json"))], FailureKind.UNEXPECTED, FailureReason.UNEXPECTED),
        (
            [(400, {"status": "error", "message": "body requires a Content-Type header to be set"})],
            FailureKind.UNEXPECTED,
            FailureReason.UNEXPECTED,
        ),
    ],
    ids=[
        "challenge",
        "timeout",
        "generic",
        "no-solution",
        "no-response",
        "status-not-int",
        "bad-gateway",
        "non-json-200",
        "solver-400-envelope",
    ],
)
async def test_post_form_errors_are_request_errors(
    responses: list[object], kind: FailureKind, reason: FailureReason
) -> None:
    with pytest.raises(RequestError) as raised:
        await _solver(_Web(responses)).post_form(URL, data={"type": "1"})

    assert raised.value.failure is not None and raised.value.failure.kind is kind
    assert raised.value.reason is reason


async def test_post_form_returns_site_error_statuses_to_the_caller() -> None:
    """站点自己的 403 / 500 不是 solver 的错: 状态与正文原样交给调用方判定."""
    web = _Web([{"status": "ok", "solution": {"response": "denied", "status": 403}}])

    result = await _solver(web).post_form(URL, data={})

    assert result == FormPostResult(403, "denied")


async def test_post_form_error_does_not_leak_cookie_values() -> None:
    web = _Web([{"status": "error", "message": "boom"}])

    with pytest.raises(RequestError) as raised:
        await _solver(web).post_form(URL, data={}, cookies={"session": SECRET})

    assert SECRET not in str(raised.value) and SECRET not in repr(raised.value.failure)


def _pool(solver_url: str, web: _Web) -> BrowserPool:
    return BrowserPool(
        default_backends=[BrowserBackendName.SOLVER],
        solver_url=solver_url,
        proxy=None,
        web_client=web,  # type: ignore[arg-type]
        timeout_ms=15000,
    )


async def test_pool_without_solver_url_fails_with_clear_error() -> None:
    web = _Web()

    with pytest.raises(SourceError) as raised:
        await _pool("", web).post_form(URL, data={"type": "1"})

    assert raised.value.reason is FailureReason.CRAWLER_UNAVAILABLE
    assert "solver" in str(raised.value) and "solver_url" in str(raised.value)
    assert web.calls == []


async def test_pool_post_form_goes_through_the_solver_with_pool_timeout() -> None:
    web = _Web([_OK])

    result = await _pool("http://solver.test:8191", web).post_form(URL, data={"type": "1"})

    assert result.status == 200
    assert web.calls[0][2]["json"]["maxTimeout"] == 15000


async def test_http_client_acquires_rate_permit_and_merges_default_cookies() -> None:
    web = _Web([_OK])
    client = HttpClient(
        web,  # type: ignore[arg-type]
        _pool("http://solver.test:8191", web),
        source="javlibrary",
        default_cookies={"session": SECRET},
        cookie_domains=frozenset({"javlibrary.com"}),
    )

    result = await client.post_form_via_solver(URL, data={"type": "3", "targetid": "1"})

    assert result.status == 200
    assert web.acquired == [URL]  # 与渲染同一套限速许可 (同时计入请求预算)
    assert web.calls[0][2]["json"]["cookies"] == [{"name": "session", "value": SECRET}]


async def test_http_client_budget_exhaustion_blocks_the_post() -> None:
    web = _Web([_OK])
    web.budget_left = 0
    client = HttpClient(web, _pool("http://solver.test:8191", web), source="javlibrary")  # type: ignore[arg-type]

    with pytest.raises(SourceError) as raised:
        await client.post_form_via_solver(URL, data={})

    assert raised.value.reason is FailureReason.RATE_LIMITED and raised.value.detail == BUDGET_EXHAUSTED_DETAIL
    assert web.calls == []


async def test_http_client_without_browser_channel_fails_clearly() -> None:
    client = HttpClient(_Web(), None, source="javlibrary")  # type: ignore[arg-type]

    with pytest.raises(SourceError) as raised:
        await client.post_form_via_solver(URL, data={})

    assert raised.value.reason is FailureReason.CRAWLER_UNAVAILABLE


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("<html><title>Just a moment...</title>Cloudflare</html>", FailureReason.CLOUDFLARE_CHALLENGE),
        ("<script>window._cf_chl_opt={}</script>", FailureReason.CLOUDFLARE_CHALLENGE),
        ("you have been banned your access", FailureReason.IP_BANNED),
    ],
    ids=["moment", "chl-opt", "banned"],
)
async def test_http_client_post_rejects_block_pages_even_with_status_200(body: str, reason: FailureReason) -> None:
    web = _Web([{"status": "ok", "solution": {"response": body, "status": 200}}])
    client = HttpClient(web, _pool("http://solver.test:8191", web), source="javlibrary")  # type: ignore[arg-type]

    with pytest.raises(SourceError) as raised:
        await client.post_form_via_solver(URL, data={})

    assert raised.value.reason is reason


@pytest.mark.parametrize("body", ["", "OK", '{"ok":true}'])
async def test_http_client_post_passes_empty_and_ordinary_bodies(body: str) -> None:
    web = _Web([{"status": "ok", "solution": {"response": body, "status": 200}}])
    client = HttpClient(web, _pool("http://solver.test:8191", web), source="javlibrary")  # type: ignore[arg-type]

    assert (await client.post_form_via_solver(URL, data={})).body == body
