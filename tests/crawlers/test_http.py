"""HttpClient: HTML 拦截启发式, 浏览器渲染契约与按来源策略 (auto 直连遇挑战后切换)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import SiteConfig
from amane.crawlers.http import HttpClient
from amane.enums import BrowserBackendName, BrowserMode
from amane.net.connectivity import ConnectivityStatus
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError

_URL = "https://example.com/spa"


class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code


@pytest.fixture
def mock_web():
    return AsyncMock()


@pytest.fixture
def mock_browser():
    browser = AsyncMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.CAMOUFOX,))
    return browser


@pytest.fixture
def client(mock_web, mock_browser):
    """拦截启发式与显式渲染用例: 关掉 auto, 避免直连命中挑战时切换."""
    return HttpClient(web=mock_web, browser=mock_browser, browser_mode=BrowserMode.OFF)


@pytest.mark.asyncio
async def test_get_html_passes_through_normal_page(client, mock_web):
    mock_web.get_text.return_value = "<html><body>Normal Page</body></html>"
    assert await client.get_html("https://example.com/") == "<html><body>Normal Page</body></html>"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("html", "reason"),
    [
        ("", FailureReason.EMPTY_RESPONSE),
        ("just a moment... cloudflare challenge", FailureReason.CLOUDFLARE_CHALLENGE),
        ("This content is not available in your region", FailureReason.GEO_RESTRICTED),
    ],
)
async def test_get_html_raises_source_error_on_block(client, mock_web, html: str, reason: FailureReason):
    mock_web.get_text.return_value = html
    with pytest.raises(SourceError) as exc:
        await client.get_html("https://example.com/")
    assert exc.value.reason == reason


@pytest.mark.asyncio
async def test_post_html_forwards_form(client, mock_web):
    mock_web.post_text.return_value = "<html><body>Normal Page</body></html>"

    assert await client.post_html("https://example.com/search", data={"sn": "SERO-025"}) == (
        "<html><body>Normal Page</body></html>"
    )
    mock_web.post_text.assert_awaited_once_with(
        "https://example.com/search", data={"sn": "SERO-025"}, headers=None, cookies=None, encoding="utf-8"
    )


@pytest.mark.asyncio
async def test_post_html_raises_source_error_on_block(client, mock_web):
    mock_web.post_text.return_value = "just a moment... cloudflare challenge"

    with pytest.raises(SourceError) as exc:
        await client.post_html("https://example.com/search", data={"sn": "SERO-025"})

    assert exc.value.reason == FailureReason.CLOUDFLARE_CHALLENGE


@pytest.mark.asyncio
async def test_render_returns_page_with_host_scope(client, mock_browser):
    mock_browser.get_page.return_value = ("<html><body>Rendered</body></html>", None)

    assert await client._render(_URL) == "<html><body>Rendered</body></html>"

    call = mock_browser.get_page.await_args
    assert call.args == (_URL,)
    assert call.kwargs["scope"] == "example.com"
    assert call.kwargs["backend"] is None
    assert call.kwargs["timeout"] == 30000.0


# 后端失败已带结构化语义: 超时与未解决的挑战不能退化成通用错误.
_FAILURE_CASES: list[tuple[RequestFailure, FailureReason]] = [
    (RequestFailure(kind=FailureKind.TIMEOUT, message="timeout"), FailureReason.TIMEOUT),
    (
        RequestFailure(kind=FailureKind.UNEXPECTED, message="challenge", reason=FailureReason.CLOUDFLARE_CHALLENGE),
        FailureReason.CLOUDFLARE_CHALLENGE,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "reason"), _FAILURE_CASES)
async def test_render_maps_backend_failure(client, mock_browser, failure: RequestFailure, reason: FailureReason):
    mock_browser.get_page.return_value = (None, failure)

    with pytest.raises(RequestError) as exc:
        await client._render(_URL)

    assert (exc.value.reason, exc.value.message) == (reason, failure.message)


@pytest.mark.asyncio
async def test_render_rejects_block_page(client, mock_browser):
    mock_browser.get_page.return_value = ("<html>just a moment... cloudflare</html>", None)

    with pytest.raises(SourceError) as exc:
        await client._render(_URL)

    assert exc.value.reason == FailureReason.CLOUDFLARE_CHALLENGE


@pytest.mark.asyncio
async def test_render_no_browser_raises(mock_web):
    client = HttpClient(web=mock_web, browser=None)

    with pytest.raises(RequestError, match="browser backend disabled") as exc:
        await client._render(_URL)

    assert exc.value.reason == FailureReason.UNEXPECTED


def test_for_source_without_config_returns_same_client(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)

    assert client.for_source("javdb", None) is client
    assert client.for_source("javdb", SiteConfig()) is not client


@pytest.mark.asyncio
async def test_always_source_routes_get_html_through_browser(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser, browser_timeout=12345)
    view = client.for_source(
        "minnano",
        SiteConfig(use_browser=BrowserMode.ALWAYS, browser_backend=[BrowserBackendName.CAMOUFOX]),
    )
    mock_browser.get_page.return_value = ("<html><body>ok</body></html>", None)

    text = await view.get_html("https://www.minnano-av.com/search_result.php", cookies={"a": "b"})

    assert text == "<html><body>ok</body></html>"
    mock_web.get_text.assert_not_awaited()
    call = mock_browser.get_page.await_args
    assert call.args[0] == "https://www.minnano-av.com/search_result.php"
    assert call.kwargs["scope"] == "minnano"
    assert call.kwargs["backend"] == (BrowserBackendName.CAMOUFOX,)
    assert call.kwargs["cookies"] == {"a": "b"}
    assert call.kwargs["timeout"] == 12345
    assert call.kwargs["network_idle_timeout"] == 3000.0


@pytest.mark.asyncio
async def test_get_html_passes_selector_and_skips_network_idle(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig(use_browser=BrowserMode.ALWAYS))
    mock_browser.get_page.return_value = ("<html><body>ok</body></html>", None)

    await view.get_html("https://www.minnano-av.com/search_result.php", wait_for="#tbllist")

    call = mock_browser.get_page.await_args
    assert call.kwargs["wait_for"] == "#tbllist"
    assert call.kwargs["network_idle_timeout"] is None


@pytest.mark.asyncio
async def test_auto_challenge_switch_keeps_selector(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig())
    mock_web.get_text.return_value = "just a moment... cloudflare"
    mock_browser.get_page.return_value = ("<html><body>ok</body></html>", None)

    await view.get_html("https://www.minnano-av.com/search_result.php", wait_for="#tbllist")

    call = mock_browser.get_page.await_args
    assert call.kwargs["wait_for"] == "#tbllist"
    assert call.kwargs["network_idle_timeout"] is None


@pytest.mark.asyncio
async def test_get_html_ignores_selector_on_direct_response(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("javdb", SiteConfig())
    mock_web.get_text.return_value = "<html>ok</html>"

    assert await view.get_html("https://javdb.com/", wait_for="#x") == "<html>ok</html>"
    mock_browser.get_page.assert_not_awaited()


# auto: 默认直连; 首次命中 Cloudflare 挑战后该来源改用浏览器并保持.


@pytest.mark.asyncio
async def test_auto_source_uses_direct_first(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig())
    mock_web.get_text.return_value = "<html>ok</html>"

    assert await view.get_html("https://www.minnano-av.com/search_result.php") == "<html>ok</html>"
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_source_switches_to_browser_after_challenge(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig())
    mock_web.get_text.return_value = "just a moment... cloudflare"
    mock_browser.get_page.return_value = ("<html>rendered</html>", None)

    first = await view.get_html("https://www.minnano-av.com/search_result.php")
    second = await view.get_html("https://www.minnano-av.com/actress_list.php")

    assert (first, second) == ("<html>rendered</html>", "<html>rendered</html>")
    mock_web.get_text.assert_awaited_once()
    assert [call.kwargs["scope"] for call in mock_browser.get_page.await_args_list] == ["minnano", "minnano"]


def _http_403(body: str) -> RequestError:
    return RequestError(
        "https://www.javlibrary.com/cn/",
        RequestFailure(kind=FailureKind.HTTP_STATUS, status=403, message="HTTP 403", body=body.encode()),
    )


@pytest.mark.asyncio
async def test_auto_source_switches_to_browser_after_403_challenge(mock_web, mock_browser):
    """挑战页以 403 返回时直连层抛 ``RequestError``: 同样按正文判定切换到浏览器."""
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("javlibrary", SiteConfig())
    mock_web.get_text.side_effect = _http_403("<script>window._cf_chl_opt={}</script>")
    mock_browser.get_page.return_value = ("<html>rendered</html>", None)

    assert await view.get_html("https://www.javlibrary.com/cn/") == "<html>rendered</html>"
    mock_browser.get_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_auto_source_keeps_plain_403_as_request_error(mock_web, mock_browser):
    """没有挑战特征的 403 不切换浏览器, 原样抛出."""
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("javlibrary", SiteConfig())
    mock_web.get_text.side_effect = _http_403("forbidden")

    with pytest.raises(RequestError):
        await view.get_html("https://www.javlibrary.com/cn/")
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_switch_is_shared_across_views_of_same_source(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    first = client.for_source("minnano", SiteConfig())
    other = client.for_source("minnano", SiteConfig())
    mock_web.get_text.return_value = "just a moment... cloudflare"
    mock_browser.get_page.return_value = ("<html>rendered</html>", None)

    await first.get_html("https://a.example/")
    mock_web.get_text.reset_mock()

    assert await other.get_html("https://a.example/") == "<html>rendered</html>"
    mock_web.get_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_source_without_browser_reports_challenge(mock_web):
    client = HttpClient(web=mock_web, browser=None)
    view = client.for_source("minnano", SiteConfig())
    mock_web.get_text.return_value = "just a moment... cloudflare"

    with pytest.raises(SourceError) as exc:
        await view.get_html("https://a.example/")

    assert exc.value.reason is FailureReason.CLOUDFLARE_CHALLENGE


@pytest.mark.asyncio
async def test_auto_source_with_disabled_backend_reports_challenge(mock_web):
    browser = MagicMock()
    browser.resolve.return_value = ()
    browser.get_page = AsyncMock()
    client = HttpClient(web=mock_web, browser=browser)
    view = client.for_source("minnano", SiteConfig())
    mock_web.get_text.return_value = "just a moment... cloudflare"

    with pytest.raises(SourceError):
        await view.get_html("https://a.example/")

    browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_off_source_never_switches(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig(use_browser=BrowserMode.OFF))
    mock_web.get_text.return_value = "just a moment... cloudflare"

    with pytest.raises(SourceError):
        await view.get_html("https://a.example/")

    mock_browser.get_page.assert_not_awaited()


# 连通性探测与刮削同形态: 渲染视图落浏览器, 结论复用同一套失败语义.

_RENDER_CHECK_CASES: list[tuple[str | None, RequestFailure | None, ConnectivityStatus, FailureReason | None]] = [
    ("<html>ok</html>", None, ConnectivityStatus.OK, None),
    (
        None,
        RequestFailure(kind=FailureKind.UNEXPECTED, message="challenge", reason=FailureReason.CLOUDFLARE_CHALLENGE),
        ConnectivityStatus.FAILED,
        FailureReason.CLOUDFLARE_CHALLENGE,
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("html", "failure", "status", "reason"), _RENDER_CHECK_CASES)
async def test_check_uses_browser_for_render_view(
    mock_web,
    mock_browser,
    html: str | None,
    failure: RequestFailure | None,
    status: ConnectivityStatus,
    reason: FailureReason | None,
):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig(use_browser=BrowserMode.ALWAYS))
    mock_browser.get_page.return_value = (html, failure)

    outcome = await view.check(_URL)

    assert (outcome.status, outcome.reason) == (status, reason)
    mock_web.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_auto_keeps_direct_when_reachable(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig())
    mock_web.request.return_value = _FakeResponse("<html>ok</html>")

    outcome = await view.check(_URL)

    assert outcome.status is ConnectivityStatus.OK
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_check_auto_switches_on_challenge_and_stays(mock_web, mock_browser):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("minnano", SiteConfig())
    mock_web.request.return_value = _FakeResponse("just a moment... cloudflare")
    mock_browser.get_page.return_value = ("<html>ok</html>", None)

    first = await view.check(_URL)

    assert first.status is ConnectivityStatus.OK
    assert mock_browser.get_page.await_count == 1

    mock_web.request.reset_mock()
    second = await view.check(_URL)

    assert second.status is ConnectivityStatus.OK
    mock_web.request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", [None, "http://127.0.0.1:25980"], ids=["no_site_proxy", "site_proxy"])
async def test_render_hands_site_proxy_to_browser(mock_web, mock_browser, proxy):
    view = HttpClient(web=mock_web, browser=mock_browser).for_source(
        "javdb", SiteConfig(use_browser=BrowserMode.ALWAYS, proxy=proxy)
    )
    mock_browser.get_page.return_value = ("<html><body>ok</body></html>", None)

    await view.get_html("https://javdb.com/search")

    assert mock_browser.get_page.await_args.kwargs["proxy"] == proxy


@pytest.mark.asyncio
async def test_known_challenge_source_goes_straight_to_browser(mock_web, mock_browser):
    """profile 声明 needs_browser 的来源 (auto, 无 cookie) 首个请求就走浏览器, 不先直连."""
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("javlibrary", SiteConfig(), needs_browser=True)
    mock_browser.get_page.return_value = ("<html>rendered</html>", None)

    assert await view.get_html("https://www.javlibrary.com/cn/") == "<html>rendered</html>"
    mock_web.get_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_challenge_source_with_cookie_tries_direct_first(mock_web, mock_browser):
    """配了导入 cookie 时不预切换: cf_clearance 可能让直连放行, 命中挑战才切换, 且 cookie 照常带上."""
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("javlibrary", SiteConfig(cookie={"cf_clearance": "x"}), needs_browser=True)
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await view.get_html("https://www.javlibrary.com/cn/") == "<html>direct</html>"
    assert mock_web.get_text.await_args.kwargs["cookies"] == {"cf_clearance": "x"}
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [BrowserMode.OFF])
async def test_known_challenge_source_respects_off_mode(mock_web, mock_browser, mode):
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("javlibrary", SiteConfig(use_browser=mode), needs_browser=True)
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await view.get_html("https://www.javlibrary.com/cn/") == "<html>direct</html>"
    mock_browser.get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_challenge_source_without_browser_backend_goes_direct(mock_web, mock_browser):
    mock_browser.resolve.return_value = ()
    client = HttpClient(web=mock_web, browser=mock_browser)
    view = client.for_source("javlibrary", SiteConfig(), needs_browser=True)
    mock_web.get_text.return_value = "<html>direct</html>"

    assert await view.get_html("https://www.javlibrary.com/cn/") == "<html>direct</html>"


def test_javlibrary_profile_declares_needs_browser():
    from amane.crawlers.sites.javlibrary import JavLibraryCrawler

    assert JavLibraryCrawler.profile().needs_browser is True


def test_challenged_scopes_survive_network_stack_rebuild():
    """网络栈热重建时浏览器池保留, 已确认被质询挡住的来源不必再直连试探一次."""
    from amane.app.runtime import build_network_stack
    from amane.config import HotSettings

    hot = HotSettings()
    first = build_network_stack(hot)
    first.browser.challenged_scopes.add("javlibrary")
    second = build_network_stack(hot, browser=first.browser)

    view = second.http_client.for_source("javlibrary", SiteConfig())
    assert view._policy.should_render("javlibrary")
