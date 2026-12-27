"""详情页截取器: 只截文本类应答、不记请求头与 Cookie、5 MB 上限、嵌套并入外层; 重写 fetch 的爬虫必须调 capture_detail."""

import ast
import inspect
import json
import sys
import textwrap
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.crawlers import registry
from amane.crawlers.base import Crawler
from amane.crawlers.http import (
    CAPTURE_MAX_BYTES,
    MAX_SEARCH_PAGES,
    HttpClient,
    capture_detail,
    collect_details,
    current_capture,
)
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.sougouwiki_film import SougouWikiFilmCrawler, clear_cache
from amane.enums import BrowserBackendName, BrowserMode
from amane.net.errors import SourceError
from amane.net.http import RateLimiters, WebClient
from tests.crawlers.test_rescue_wiki_sources import (
    LABEL,
    SUB_URL,
    _hits,
    _label_page,
    _label_url,
    _query,
    _search_url,
    _series_page,
    _sub_page,
)


class _Resp:
    def __init__(self, body: bytes, *, content_type: str = "text/html; charset=utf-8", status: int = 200) -> None:
        self.content = body
        self.status_code = status
        self.url = "https://example.com/final"
        self.headers = {"Content-Type": content_type, "Set-Cookie": "sid=SECRET"}
        self.encoding = "utf-8"

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")

    def json(self) -> Any:
        return json.loads(self.content)


def _web(resp: _Resp) -> WebClient:
    web = WebClient(limiters=RateLimiters(default_rate=100))
    web.request = AsyncMock(return_value=resp)  # type: ignore[method-assign]
    return web


@pytest.mark.asyncio
async def test_no_capture_outside_scope() -> None:
    client = HttpClient(web=_web(_Resp(b"<html>ok</html>")), browser_mode=BrowserMode.OFF)
    await client.get_html("https://example.com/a")
    assert current_capture() is None


@pytest.mark.asyncio
async def test_records_text_responses_without_headers_or_cookies() -> None:
    client = HttpClient(web=_web(_Resp(b"<html>ok</html>")), browser_mode=BrowserMode.OFF)
    with capture_detail() as capture:
        await client.get_html("https://example.com/a", cookies={"sid": "SECRET"}, headers={"X-Key": "SECRET"})
    assert len(capture.pages) == 1
    page = capture.pages[0]
    assert (page.method, page.url, page.final_url, page.http_status) == (
        "GET",
        "https://example.com/a",
        "https://example.com/final",
        200,
    )
    assert page.content_type == "text/html; charset=utf-8"
    assert page.body == b"<html>ok</html>" and not page.truncated and not page.rendered
    assert page.fetched_at.tzinfo is not None
    assert "SECRET" not in repr(page)
    assert set(page.__dataclass_fields__) == {
        "method",
        "url",
        "final_url",
        "http_status",
        "content_type",
        "fetched_at",
        "exit",  # (fork) 出口名
        "rendered",
        "truncated",
        "body",
        "origin_kind",
        "origin_time",
        "origin_version",
        "origin_detail",
    }


@pytest.mark.asyncio
async def test_json_post_and_get_text_are_captured() -> None:
    client = HttpClient(web=_web(_Resp(b'{"a": 1}', content_type="application/json")), browser_mode=BrowserMode.OFF)
    with capture_detail() as capture:
        assert await client.get_json("https://example.com/api") == {"a": 1}
        assert await client.post_json("https://example.com/api", json={"q": 1}) == {"a": 1}
        await client.get_text("https://example.com/t")
        await client.post_html("https://example.com/f", data={"x": 1})
    assert [p.method for p in capture.pages] == ["GET", "POST", "GET", "POST"]


@pytest.mark.asyncio
async def test_binary_responses_are_not_captured() -> None:
    client = HttpClient(web=_web(_Resp(b"PNGDATA", content_type="image/png")), browser_mode=BrowserMode.OFF)
    with capture_detail() as capture:
        await client.get_text("https://example.com/img.png")
    assert capture.pages == []


@pytest.mark.asyncio
async def test_get_bytes_is_not_captured() -> None:
    web = _web(_Resp(b"<html>x</html>"))
    web.get_bytes = AsyncMock(return_value=b"abc")  # type: ignore[method-assign]
    client = HttpClient(web=web, browser_mode=BrowserMode.OFF)
    with capture_detail() as capture:
        await client.get_bytes("https://example.com/a.jpg")
    assert capture.pages == []


@pytest.mark.asyncio
async def test_oversized_body_keeps_metadata_only() -> None:
    client = HttpClient(web=_web(_Resp(b"x" * (CAPTURE_MAX_BYTES + 1))), browser_mode=BrowserMode.OFF)
    with capture_detail() as capture:
        await client.get_text("https://example.com/big")
    page = capture.pages[0]
    assert page.truncated and page.body == b""
    assert page.http_status == 200


@pytest.mark.asyncio
async def test_exact_limit_is_kept() -> None:
    client = HttpClient(web=_web(_Resp(b"x" * CAPTURE_MAX_BYTES)), browser_mode=BrowserMode.OFF)
    with capture_detail() as capture:
        await client.get_text("https://example.com/edge")
    assert not capture.pages[0].truncated and len(capture.pages[0].body) == CAPTURE_MAX_BYTES


@pytest.mark.asyncio
async def test_rendered_page_is_captured_with_flag() -> None:
    browser = MagicMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.CAMOUFOX,))
    browser.has_usable_backend = MagicMock(return_value=True)
    browser.get_page = AsyncMock(return_value=("<html>rendered</html>", None))
    web = _web(_Resp(b""))
    web.acquire = AsyncMock()  # type: ignore[method-assign]
    client = HttpClient(web=web, browser=browser, browser_mode=BrowserMode.ALWAYS)
    with capture_detail() as capture:
        await client.get_html("https://example.com/spa")
    assert [(p.rendered, p.body) for p in capture.pages] == [(True, b"<html>rendered</html>")]


@pytest.mark.asyncio
async def test_challenge_page_is_dropped_when_escalating_to_browser() -> None:
    browser = MagicMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.CAMOUFOX,))
    browser.has_usable_backend = MagicMock(return_value=True)
    browser.get_page = AsyncMock(return_value=("<html>real</html>", None))
    web = _web(_Resp(b"just a moment... cloudflare challenge"))
    web.acquire = AsyncMock()  # type: ignore[method-assign]
    client = HttpClient(web=web, browser=browser, browser_mode=BrowserMode.AUTO)
    with capture_detail() as capture:
        await client.get_html("https://example.com/spa")
    assert [(p.rendered, p.body) for p in capture.pages] == [(True, b"<html>real</html>")]


@pytest.mark.asyncio
async def test_nested_scope_merges_into_outer() -> None:
    client = HttpClient(web=_web(_Resp(b"<html>1</html>")), browser_mode=BrowserMode.OFF)
    with capture_detail() as outer:
        with capture_detail() as inner:
            await client.get_html("https://example.com/in")
        assert len(inner.pages) == 1
        await client.get_html("https://example.com/out")
    assert [p.url for p in outer.pages] == ["https://example.com/in", "https://example.com/out"]
    assert current_capture() is None


class _TwoStep(Crawler):
    @classmethod
    def profile(cls):  # type: ignore[no-untyped-def]
        from amane.crawlers.base import CrawlerProfile

        return CrawlerProfile(name="two_step", base_url="https://example.com")  # type: ignore[arg-type]

    async def _search(self, query: SearchQuery, options=None) -> str | None:
        await self.client.get_html("https://example.com/search")
        return "https://example.com/detail"

    async def _scrape(self, url: str, options=None) -> MediaMetadata | None:
        await self.client.get_html(url)
        return MediaMetadata(number="X-1", title="t", source_url=url)


@pytest.mark.asyncio
async def test_crawler_fetch_captures_detail_stage_only() -> None:
    client = HttpClient(web=_web(_Resp(b"<html>p</html>")), browser_mode=BrowserMode.OFF)
    with collect_details() as capture:
        result = await _TwoStep(client).fetch(SearchQuery("X-1"))
    assert result is not None
    assert [p.url for p in capture.pages] == ["https://example.com/detail"]


class _Misses(_TwoStep):
    """搜索请求了两个网址、没有命中."""

    async def _search(self, query: SearchQuery, options=None) -> str | None:
        await self.client.get_html("https://example.com/search?q=a")
        await self.client.get_html("https://example.com/search?q=b")
        return None


@pytest.mark.asyncio
async def test_search_stage_pages_go_to_search_trace_not_detail_pages() -> None:
    """搜索阶段的页面单独收在 ``search``, 不混进 ``pages`` (详情页); 命中时调用方不用它, 不额外存."""
    client = HttpClient(web=_web(_Resp(b"<html>p</html>")), browser_mode=BrowserMode.OFF)
    with collect_details() as hit:
        await _TwoStep(client).fetch(SearchQuery("X-1"))
    assert [p.url for p in hit.pages] == ["https://example.com/detail"]
    assert [p.url for p in hit.search.pages] == ["https://example.com/search"]
    with collect_details() as miss:
        assert await _Misses(client).fetch(SearchQuery("X-1")) is None
    assert miss.pages == []
    assert [p.url for p in miss.search.pages] == ["https://example.com/search?q=a", "https://example.com/search?q=b"]


@pytest.mark.asyncio
async def test_search_trace_is_bounded_and_skips_non_text() -> None:
    client = HttpClient(web=_web(_Resp(b"<html>p</html>")), browser_mode=BrowserMode.OFF)
    with collect_details() as collector:
        for i in range(MAX_SEARCH_PAGES + 3):
            await client.get_html(f"https://example.com/s{i}")
    assert len(collector.search.pages) == MAX_SEARCH_PAGES
    assert [p.url for p in collector.search.pages] == [
        f"https://example.com/s{i}" for i in range(3, MAX_SEARCH_PAGES + 3)
    ]  # 留最后几份
    binary = HttpClient(web=_web(_Resp(b"PNG", content_type="image/png")), browser_mode=BrowserMode.OFF)
    with collect_details() as collector:
        await binary.get_text("https://example.com/x.png")
    assert collector.search.pages == []


def _calls_of(node: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


def _attr_call_name(call: ast.Call) -> str | None:
    return call.func.attr if isinstance(call.func, ast.Attribute) else None


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _opens_capture_detail(func: ast.AST) -> bool:
    """函数里有 ``with capture_detail():`` (AST 判断, 注释和字符串里的名字不算)."""
    for node in ast.walk(func):
        if isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                expr = item.context_expr
                if isinstance(expr, ast.Call) and _call_name(expr) == "capture_detail":
                    return True
    return False


def _crawler_modules() -> list[Any]:
    from amane.crawlers import archive, factory  # noqa: F401  (注册全部爬虫)

    modules = {archive}
    for site in registry.sites():
        cls = registry.get(site)
        assert cls is not None
        modules.update(sys.modules[c.__module__] for c in cls.__mro__ if c.__module__.startswith("amane.crawlers"))
    return sorted(modules, key=lambda m: m.__name__)


def test_every_film_crawler_overriding_fetch_captures_detail() -> None:
    """合同 (AST): 重写了 ``fetch`` 的影片爬虫, 定义它的类里必须有 ``with capture_detail():`` (在 ``fetch`` 或它调用的详情阶段方法里) (否则详情页不进原文库)."""
    from amane.crawlers import factory  # noqa: F401  (注册全部爬虫)

    missing = []
    checked = 0
    for site in registry.sites():
        cls = registry.get(site)
        assert cls is not None
        if cls.fetch is Crawler.fetch:
            continue
        checked += 1
        owner = next(c for c in cls.__mro__ if "fetch" in vars(c))  # 实际定义 fetch 的那个类
        tree = ast.parse(
            textwrap.dedent(inspect.getsource(owner))
        )  # 整个类: dmm 的 capture_detail 在 fetch 调用的 _scrape_cached 里
        if not _opens_capture_detail(tree):
            missing.append(site)
    assert checked > 0
    assert not missing, f"重写 fetch 却没有 with capture_detail(): {missing}"


# 不是详情页的二进制 / 原始请求 (年龄确认入口、站点地图、HEAD 探测), 不要求截取
_NOT_DETAIL_PAGES = frozenset(
    {
        ("amane.crawlers.sites.giga", "_request_age_gate"),
        ("amane.crawlers.sites.wayback_dmm", "_image_alive"),  # DMM 图床探测 (HEAD), 不是详情页
        ("amane.crawlers.archive", "find_snapshots_cdx"),  # 存档快照清单 (CDX 文本), 不是详情页
        ("amane.crawlers.archive", "find_snapshots_cdx_prefix"),  # (fork) 同上, 按网址前缀列的
        ("amane.crawlers.sites.mgstage", "_refresh_index"),
        ("amane.crawlers.sites.prestige", "_refresh_index"),
    }
)


def test_detail_paths_using_raw_requests_capture_explicitly() -> None:
    """合同 (AST): 影片爬虫里直接用 ``client.request(`` / ``get_bytes(`` 取页面的函数 (它们绕开 get_html / get_json 的自动截取),
    必须在同一函数里显式调 ``capture_response(...)``; 不是详情页的请求列入 ``_NOT_DETAIL_PAGES``. 演员爬虫不在范围内 (D1=a 只存影片详情页)."""
    offenders: list[str] = []
    seen_allowed: set[tuple[str, str]] = set()
    for module in _crawler_modules():
        if ".actor." in module.__name__ or ".r18dev.importer" in module.__name__:
            continue
        tree = ast.parse(inspect.getsource(module))
        for func in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)):
            raw = {_attr_call_name(c) for c in _calls_of(func)}  # 只看 ``x.request(`` / ``x.get_bytes(`` 形式
            if not raw & {"request", "get_bytes"} or "capture_response" in {_call_name(c) for c in _calls_of(func)}:
                continue
            key = (module.__name__, func.name)
            if key in _NOT_DETAIL_PAGES:
                seen_allowed.add(key)
            else:
                offenders.append(f"{module.__name__}.{func.name}")
    assert not offenders, f"直接取页面却没有显式截取 (capture_response): {offenders}"
    assert seen_allowed <= _NOT_DETAIL_PAGES


def _always_render_client(pages: dict[str, str]) -> HttpClient:
    browser = MagicMock()
    browser.resolve = MagicMock(return_value=(BrowserBackendName.CAMOUFOX,))
    browser.has_usable_backend = MagicMock(return_value=True)
    browser.get_page = AsyncMock(side_effect=lambda url, **_kw: (pages[url], None))
    web = _web(_Resp(b""))
    web.acquire = AsyncMock()  # type: ignore[method-assign]
    return HttpClient(web=web, browser=browser, browser_mode=BrowserMode.ALWAYS)


@pytest.mark.asyncio
async def test_m1_always_render_two_step_crawler_captures_detail_page_only() -> None:
    """M1: BrowserMode.ALWAYS 时搜索页也走渲染; 罩着整个 fetch 的 ``collect_details()`` 不能把搜索页收进来."""
    client = _always_render_client(
        {"https://example.com/search": "<html>SEARCH</html>", "https://example.com/detail": "<html>DETAIL</html>"}
    )
    with collect_details() as capture:
        result = await _TwoStep(client).fetch(SearchQuery("X-1"))
    assert result is not None
    assert [(p.url, p.body, p.rendered) for p in capture.pages] == [
        ("https://example.com/detail", b"<html>DETAIL</html>", True)
    ]


@pytest.mark.asyncio
async def test_m1_render_outside_detail_stage_records_nothing() -> None:
    client = _always_render_client({"https://example.com/s": "<html>S</html>"})
    with collect_details() as capture:
        await client.get_html("https://example.com/s")
    assert capture.pages == []


@pytest.fixture(autouse=True)
def _clear_wiki_cache() -> None:
    clear_cache()  # 厂牌页 / 号段子页有进程内缓存, 不清会让别的用例的页面串进来


def _wiki_web(pages: dict[str, str]) -> WebClient:
    web = WebClient(limiters=RateLimiters(default_rate=100))

    async def request(_method: str, url: str, **_kw: Any) -> _Resp:
        resp = _Resp(pages[url].encode("utf-8"))
        resp.url = url
        return resp

    web.request = AsyncMock(side_effect=request)  # type: ignore[method-assign]
    return web


@pytest.mark.asyncio
async def test_sougouwiki_film_keeps_only_the_page_that_hit() -> None:
    """第 2 轮建议 2: 走过的厂牌页 / 对不上的页面不算这部片的原文, 只留最后命中的号段子页."""
    other = "別レーベル"
    web = _wiki_web(
        {_label_url(other): _label_page(with_ranges=False), _label_url(LABEL): _label_page(), SUB_URL: _sub_page()}
    )
    crawler = SougouWikiFilmCrawler(HttpClient(web=web, browser_mode=BrowserMode.OFF))
    with collect_details() as capture:
        meta = await crawler.fetch(_query(publisher=other, studio=LABEL))
    assert meta is not None and meta.source_url == SUB_URL
    assert [p.url for p in capture.pages] == [SUB_URL]


@pytest.mark.asyncio
async def test_sougouwiki_film_keeps_both_pages_a_merged_result_came_from() -> None:
    listed = _sub_page(cast_cell="?").replace("テスト作品の標題 試験花子 試験二郎子", "試験(秘)クラブⅡ")
    series, other = f"{SUB_URL}8", f"{SUB_URL}9"
    pages = {SUB_URL: listed, series: _series_page(), other: _sub_page(number_cell="TSTA-999")}
    web = _wiki_web({_search_url(): _hits((SUB_URL, "TSTA-123"), (other, "TSTA-123"), (series, "TSTA-123")), **pages})
    crawler = SougouWikiFilmCrawler(HttpClient(web=web, browser_mode=BrowserMode.OFF))
    with collect_details() as capture:
        meta = await crawler.fetch(_query())
    assert meta is not None and meta.source_url == series
    assert [p.url for p in capture.pages] == [SUB_URL, series]


@pytest.mark.asyncio
async def test_sougouwiki_film_miss_keeps_no_pages() -> None:
    web = _wiki_web({_label_url(LABEL): _label_page(with_ranges=False), _search_url(): _hits()})
    crawler = SougouWikiFilmCrawler(HttpClient(web=web, browser_mode=BrowserMode.OFF))
    with collect_details() as capture, pytest.raises(SourceError):
        await crawler.fetch(_query(publisher=LABEL))
    assert capture.pages == []


# ---------------------------------------------------------------- 进程缓存命中也带页面 (W6)


@pytest.mark.asyncio
async def test_sougouwiki_film_cache_hit_replays_the_stored_pages() -> None:
    """命中进程内缓存时没有请求, 靠缓存里留着的页面把原文放回当前截取: ``origin_kind=reuse``, 原时刻保留, 原文与首次相同."""
    clear_cache()
    web = _wiki_web(
        {_label_url(LABEL): _label_page(), SUB_URL: _sub_page()},
    )
    crawler = SougouWikiFilmCrawler(HttpClient(web=web, browser_mode=BrowserMode.OFF))
    with collect_details() as first:
        assert await crawler.fetch(_query(publisher=LABEL)) is not None
    requests_before = web.request.await_count  # type: ignore[attr-defined]
    with collect_details() as second:
        assert await crawler.fetch(_query(publisher=LABEL)) is not None
    assert web.request.await_count == requests_before  # type: ignore[attr-defined]  # 第二次一个请求也没发
    assert [p.url for p in second.pages] == [p.url for p in first.pages] == [SUB_URL]
    replayed = second.pages[0]
    assert (replayed.origin_kind, replayed.origin_detail) == ("reuse", {"reused": "process_cache"})
    assert replayed.body == first.pages[0].body and replayed.fetched_at == first.pages[0].fetched_at
    assert first.pages[0].origin_kind == "http" or first.pages[0].origin_kind is None
    clear_cache()


@pytest.mark.asyncio
async def test_avwiki_perfect_actor_page_cache_hit_replays_the_stored_pages() -> None:
    """演员页缓存同样: 第二次命中不请求, 但页面放回当前截取."""
    from unittest.mock import AsyncMock as _AsyncMock

    from amane.aggregate.models import AggregatedMetadata
    from amane.crawlers.http import record_source_page
    from amane.crawlers.models import FilmActor
    from amane.crawlers.sites import avwiki_perfect as film_module
    from amane.enums import ActorGender

    film_module.clear_cache()
    requested: list[str] = []

    async def get_html(url: str, **_: object) -> str:
        requested.append(url)
        record_source_page(
            method="GET", url=url, body=b"<html>actor</html>", content_type="text/html", origin_kind="http"
        )
        return "<html><body>actor</body></html>"

    client = _AsyncMock(spec=HttpClient)
    client.get_html.side_effect = get_html
    crawler = film_module.AvWikiPerfectFilmCrawler(client=client)
    query = SearchQuery(
        "JUR-920",
        partial_result=AggregatedMetadata(
            number="JUR-920", actors=[FilmActor(name="山田ゆり", gender=ActorGender.FEMALE)]
        ),
    )

    async def run() -> list:
        with collect_details() as cap:
            await crawler.fetch(query)
        return list(cap.pages)

    first = await run()
    seen = list(requested)
    second = await run()
    assert first and requested == seen  # 第二次没有新请求
    assert sorted(p.url for p in second) == sorted(p.url for p in first)
    assert {p.origin_kind for p in second} == {"reuse"}
    assert all(p.origin_detail == {"reused": "process_cache"} for p in second)
    film_module.clear_cache()


def test_film_page_caches_are_bounded_and_drop_expired_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    """进程缓存带着页面原文, 条数必须有上限: 写入时先清过期项, 还超就丢最早写入的."""
    from amane.crawlers.sites import avwiki_perfect as av
    from amane.crawlers.sites import sougouwiki_film as sg

    for module, put in ((sg, lambda u: sg._cache_put(u, object(), [])), (av, lambda u: av._cache_put(u, [], []))):  # type: ignore[arg-type]
        module.clear_cache()
        monkeypatch.setattr(module, "PAGE_CACHE_MAX", 3)
        for i in range(5):
            put(f"u{i}")
        assert list(module._CACHE) == ["u2", "u3", "u4"]
        at, *rest = module._CACHE["u2"]
        module._CACHE["u2"] = (at - module.CACHE_TTL - 1, *rest)  # 过期
        put("new")
        assert "u2" not in module._CACHE and list(module._CACHE) == ["u3", "u4", "new"]
        module.clear_cache()
