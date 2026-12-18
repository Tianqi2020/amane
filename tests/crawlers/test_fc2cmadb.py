"""fc2ppvdb 来源 (fc2cmadb.com): Inertia 首屏解析、作品字段、出演者部分重载与请求次数.

真实应答 (``fixtures/fc2cmadb/*.gz``, 原样): 2026-12-13 在用户电脑上直连、不带 cookie 采集 (Chrome 131 UA, 每次请求间隔 5 秒以上);
``*_actresses.json`` 是对同一作品页发 Inertia 部分重载 (``X-Inertia-Partial-Data: actresses``) 的应答. 网络一律用假客户端.
演员页 (``_actress_page`` / ``_works_payload``) 只对登录用户开放, 已登录的真实应答带账号信息, 不留存: 按 2026-12-18 登录后实测的结构
(首屏 ``Actresses/Show``、``deferredProps.default = ["articles"]``、``articles`` 是 Laravel 分页对象、条目键与取值写法) 在这里构造, 取值是中性的.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.config import SiteConfig
from amane.crawlers import registry
from amane.crawlers.http import HttpClient
from amane.crawlers.login_probe import LoginState, detect_login_state
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.fc2cmadb import (
    LOGIN_FORM,
    LOGIN_PROBE,
    REMEMBER_COOKIE,
    ActressWork,
    CastState,
    CommunityActress,
    CommunityCast,
    FC2CMADBCrawler,
    InertiaPage,
    WorksState,
    article_url,
    is_logged_in,
    parse_actress_works,
    parse_actresses,
    parse_article,
    parse_duration,
    parse_inertia_page,
)
from amane.enums import SiteName
from amane.net.errors import FailureKind, RequestError, RequestFailure, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "fc2cmadb"
BASE = "https://fc2cmadb.com"
VERSION = "8ba626de3e5ea6deb7d401b883df1ce4"


def _text(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.gz").read_bytes()).decode("utf-8")


def _json(name: str) -> Any:
    return json.loads(_text(name))


def _http_error(url: str, status: int) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status))


def _crawler(
    pages: dict[str, str | RequestError], partials: dict[str, Any] | None = None, *, cookie: str | None = None
) -> tuple[FC2CMADBCrawler, list[str], list[tuple[str, dict[str, str]]]]:
    """假客户端: 页面按地址给出或抛错, 部分重载按地址给 JSON; 记下两类请求."""
    pages_requested: list[str] = []
    partials_requested: list[tuple[str, dict[str, str]]] = []

    async def get_html(url: str, **_: object) -> str:
        pages_requested.append(url)
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    async def get_json(url: str, *, headers: dict[str, str], **_: object) -> Any:
        partials_requested.append((url, headers))
        return (partials or {})[url]

    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = get_html
    client.get_json.side_effect = get_json
    client.access_gate = MagicMock(return_value=(None, False))  # 没有停用 / 熔断 / 预算限制
    config = SiteConfig(cookie={"fc2cmadb-session": cookie}) if cookie else None
    return FC2CMADBCrawler(client=client, config=config), pages_requested, partials_requested


def test_registered_under_fc2ppvdb_id() -> None:
    assert registry.get(SiteName.FC2PPVDB) is FC2CMADBCrawler
    assert FC2CMADBCrawler.profile().base_url == BASE


# (id, 番号, 期望网址)
_URL_CASES: list[tuple[str, str, str | None]] = [
    ("管线写法", "FC2-1389730", f"{BASE}/articles/1389730"),
    ("官方写法", "FC2-PPV-1389730", f"{BASE}/articles/1389730"),
    ("小写无分隔", "fc2ppv1389730", f"{BASE}/articles/1389730"),
    ("有码番号", "SSIS-001", None),
    ("空串", "", None),
    ("FC2 后面不是数字", "FC2-PPV-ABC", None),
]


@pytest.mark.parametrize(("number", "expected"), [c[1:] for c in _URL_CASES], ids=[c[0] for c in _URL_CASES])
def test_article_url_and_accepts(number: str, expected: str | None) -> None:
    assert article_url(BASE, number) == expected
    crawler, _, _ = _crawler({})
    assert crawler.accepts(SearchQuery(number=number)) is (expected is not None)


# (id, 文本, 期望分钟)
_DURATION_CASES: list[tuple[str, str | None, int | None]] = [
    ("时分秒", "01:48:02", 108),
    ("分秒", "19:20", 19),
    ("满半分钟进位", "00:43:30", 44),
    ("不足半分钟舍去", "00:43:29", 43),
    ("不足一分钟记 1", "00:00:20", 1),
    ("小时可多位", "100:00:00", 6000),
    ("全零是没有", "00:00:00", None),
    ("空串", "", None),
    ("None", None, None),
    ("不是时长", "1時間48分", None),
    ("秒只有一位", "01:48:2", None),
]


@pytest.mark.parametrize(("text", "minutes"), [c[1:] for c in _DURATION_CASES], ids=[c[0] for c in _DURATION_CASES])
def test_parse_duration(text: str | None, minutes: int | None) -> None:
    assert parse_duration(text) == minutes


class TestInertiaPage:
    @pytest.mark.parametrize("name", ["3757674.html", "1389730.html"])
    def test_article_page(self, name: str) -> None:
        page = parse_inertia_page(_text(name))
        assert page is not None
        assert (page.component, page.version) == ("Articles/Show", VERSION)
        # 出演者是延迟加载 prop, 首屏里没有.
        assert page.deferred == frozenset({"actresses"})
        assert "actresses" not in page.props["article"]
        assert page.props["auth"] == {"user": None, "notifications": []}

    def test_not_found_page_is_error_component(self) -> None:
        page = parse_inertia_page(_text("1066192_404.html"))
        assert page is not None
        assert page.component == "Error"
        assert "article" not in page.props

    # (id, 页面)
    _BROKEN: ClassVar[list[tuple[str, str]]] = [
        ("没有首屏 JSON", "<html><body><p>Access denied</p></body></html>"),
        ("JSON 坏掉", '<script data-page="app" type="application/json">{"component":</script>'),
        ("没有 props", '<script data-page="app" type="application/json">{"component":"Articles/Show"}</script>'),
        ("props 不是对象", '<script data-page="app" type="application/json">{"props":[1]}</script>'),
        ("顶层不是对象", '<script data-page="app" type="application/json">[1, 2]</script>'),
        ("空串", ""),
    ]

    @pytest.mark.parametrize("text", [c[1] for c in _BROKEN], ids=[c[0] for c in _BROKEN])
    def test_broken_pages(self, text: str) -> None:
        assert parse_inertia_page(text) is None

    def test_legacy_div_attribute(self) -> None:
        text = '<div id="app" data-page="{&quot;component&quot;:&quot;Articles/Show&quot;,&quot;props&quot;:{}}"></div>'
        page = parse_inertia_page(text)
        assert page == InertiaPage(component="Articles/Show", version=None, props={})


class TestArticle:
    def test_full_fields(self) -> None:
        page = parse_inertia_page(_text("3757674.html"))
        assert page is not None
        meta = parse_article(page, f"{BASE}/articles/3757674")
        assert meta is not None
        assert meta.number == "FC2-3757674"
        assert meta.title is not None and meta.title.startswith("東京ドームのNo.１美女売り子。")
        assert meta.studio == "Dの計画"
        assert meta.release == "2023-09-03"
        assert meta.runtime == 108
        assert meta.tags == ["スレンダー", "潮吹き", "美女", "モデル", "絶頂", "痙攣"]
        assert meta.thumb_urls == [
            "https://contents-thumbnail2.fc2.com/w276/storage86000.contents.fc2.com/file/286/28519270/1693664542.6.jpg"
        ]
        assert meta.source_url == f"{BASE}/articles/3757674"
        # 出演者是社区记载, 不进影片出演者.
        assert meta.actors == []

    def test_short_duration_and_other_cover_host(self) -> None:
        page = parse_inertia_page(_text("1389730.html"))
        assert page is not None
        meta = parse_article(page, f"{BASE}/articles/1389730")
        assert meta is not None
        assert (meta.number, meta.studio, meta.release, meta.runtime) == ("FC2-1389730", "ハメpay", "2020-05-31", 19)
        assert meta.thumb_urls == ["https://storage51000.contents.fc2.com/file/366/36554790/1590903268.33.jpg"]
        assert meta.actors == []

    # (id, article)
    _INCOMPLETE: ClassVar[list[tuple[str, object]]] = [
        ("没有 article", None),
        ("article 不是对象", "x"),
        ("缺商品 ID", {"title": "t"}),
        ("缺标题", {"video_id": 1}),
        ("标题只有空白", {"video_id": 1, "title": "  "}),
    ]

    @pytest.mark.parametrize("article", [c[1] for c in _INCOMPLETE], ids=[c[0] for c in _INCOMPLETE])
    def test_incomplete_article_is_none(self, article: object) -> None:
        props: dict[str, Any] = {} if article is None else {"article": article}
        assert parse_article(InertiaPage(component="Articles/Show", version=None, props=props), "u") is None

    def test_missing_optional_fields_stay_empty(self) -> None:
        page = InertiaPage(
            component="Articles/Show",
            version=None,
            props={
                "article": {"video_id": 1234567, "title": "t", "writer": None, "tags": [{"x": 1}, "y"], "duration": "?"}
            },
        )
        meta = parse_article(page, "u")
        assert meta is not None
        assert (meta.studio, meta.release, meta.runtime, meta.tags, meta.thumb_urls) == (None, None, None, [], [])


class TestActresses:
    def test_single(self) -> None:
        assert parse_actresses(_json("1389730_actresses.json"), BASE) == [
            CommunityActress(
                actress_id=3353,
                name="馬場ふみか",
                aliases=("ばばふみか", "市原真由美", "まなみ"),
                url=f"{BASE}/actresses/3353",
            )
        ]

    def test_two_actresses_keep_order(self) -> None:
        got = parse_actresses(_json("1401542_actresses.json"), BASE)
        assert [(a.actress_id, a.name) for a in got] == [(3839, "海空花"), (3794, "持田栞里")]
        assert len(got[0].aliases) == 10
        assert got[1].aliases[:2] == ("もちだしおり", "仲宗根りずむ")

    # (id, 应答)
    _ODD: ClassVar[list[tuple[str, object, list[tuple[int, str, tuple[str, ...]]]]]] = [
        ("不是对象", None, []),
        ("没有 props", {}, []),
        ("actresses 不是列表", {"props": {"actresses": "x"}}, []),
        ("空列表 (站内未关联演员)", {"props": {"actresses": []}}, []),
        ("id 不是整数的项跳过", {"props": {"actresses": [{"id": "1", "name": "a"}]}}, []),
        ("空名的项跳过", {"props": {"actresses": [{"id": 1, "name": " "}]}}, []),
        (
            "别名去重并去掉与主名相同的",
            {"props": {"actresses": [{"id": 1, "name": "a", "alias_name": "b  a b　c"}]}},
            [(1, "a", ("b", "c"))],
        ),
        ("没有别名", {"props": {"actresses": [{"id": 2, "name": "z", "alias_name": None}]}}, [(2, "z", ())]),
    ]

    @pytest.mark.parametrize(("payload", "expected"), [c[1:] for c in _ODD], ids=[c[0] for c in _ODD])
    def test_odd_payloads(self, payload: object, expected: list[tuple[int, str, tuple[str, ...]]]) -> None:
        assert [(a.actress_id, a.name, a.aliases) for a in parse_actresses(payload, BASE)] == expected


class TestFetch:
    @pytest.mark.asyncio
    async def test_hit_requests_the_page_once(self) -> None:
        url = f"{BASE}/articles/1389730"
        crawler, pages, _ = _crawler({url: _text("1389730.html")})
        meta = await crawler.fetch(SearchQuery(number="FC2-1389730"))
        assert meta is not None
        assert meta.title is not None and meta.title.startswith("(個人撮影)アラサーOLふみか")
        assert pages == [url]

    @pytest.mark.asyncio
    async def test_404_is_miss(self) -> None:
        url = f"{BASE}/articles/1066192"
        crawler, pages, _ = _crawler({url: _http_error(url, 404)})
        assert await crawler.fetch(SearchQuery(number="FC2-PPV-1066192")) is None
        assert pages == [url]

    @pytest.mark.asyncio
    async def test_error_component_with_200_is_miss(self) -> None:
        url = f"{BASE}/articles/1066192"
        crawler, _, _ = _crawler({url: _text("1066192_404.html")})
        assert await crawler.fetch(SearchQuery(number="FC2-1066192")) is None

    @pytest.mark.asyncio
    async def test_server_error_propagates(self) -> None:
        url = f"{BASE}/articles/1389730"
        crawler, _, _ = _crawler({url: _http_error(url, 503)})
        with pytest.raises(RequestError):
            await crawler.fetch(SearchQuery(number="FC2-1389730"))

    @pytest.mark.asyncio
    async def test_non_fc2_number_sends_nothing(self) -> None:
        crawler, pages, _ = _crawler({})
        assert await crawler.fetch(SearchQuery(number="SSIS-001")) is None
        assert pages == []


def _logged_in(text: str) -> str:
    """把游客首屏改成已登录: 真实的已登录页面带账号信息, 不留存; 站点只在这里不同 (``props.auth.user`` 由 null 变成对象)."""
    assert text.count('"auth":{"user":null') == 1
    return text.replace('"auth":{"user":null', '"auth":{"user":{"id":1}')


class TestCommunityActresses:
    @pytest.mark.asyncio
    async def test_without_cookie_sends_nothing(self) -> None:
        crawler, pages, partials = _crawler({})
        got = await crawler.community_actresses("FC2-1389730")
        assert got == CommunityCast(CastState.NOT_LOGGED_IN, f"{BASE}/articles/1389730")
        assert (pages, partials) == ([], [])

    @pytest.mark.asyncio
    async def test_partial_reload_with_page_version(self) -> None:
        url = f"{BASE}/articles/1401542"
        crawler, pages, partials = _crawler(
            {url: _logged_in(_text("1389730.html"))}, {url: _json("1401542_actresses.json")}, cookie="x"
        )
        got = await crawler.community_actresses("FC2-PPV-1401542")
        assert got is not None and got.state is CastState.FOUND and got.url == url
        assert [a.actress_id for a in got.actresses] == [3839, 3794]
        assert pages == [url]
        assert len(partials) == 1
        sent_url, headers = partials[0]
        assert sent_url == url
        assert headers["X-Inertia"] == "true"
        assert headers["X-Inertia-Version"] == VERSION
        assert headers["X-Inertia-Partial-Component"] == "Articles/Show"
        assert headers["X-Inertia-Partial-Data"] == "actresses"

    @pytest.mark.asyncio
    async def test_guest_page_with_cookie_is_login_expired(self) -> None:
        url = f"{BASE}/articles/1389730"
        crawler, pages, partials = _crawler({url: _text("1389730.html")}, cookie="x")
        got = await crawler.community_actresses("FC2-1389730")
        assert got == CommunityCast(CastState.LOGIN_EXPIRED, url)
        assert pages == [url] and partials == []

    @pytest.mark.asyncio
    async def test_missing_article_sends_no_partial(self) -> None:
        url = f"{BASE}/articles/1066192"
        crawler, _, partials = _crawler({url: _http_error(url, 404)}, cookie="x")
        assert await crawler.community_actresses("FC2-1066192") == CommunityCast(CastState.NOT_FOUND, url)
        assert partials == []

    @pytest.mark.asyncio
    async def test_page_without_deferred_actresses_sends_no_partial(self) -> None:
        url = f"{BASE}/articles/1389730"
        page = _logged_in(_text("1389730.html")).replace(
            '"deferredProps":{"default":["actresses"]}', '"deferredProps":{}'
        )
        crawler, _, partials = _crawler({url: page}, cookie="x")
        assert await crawler.community_actresses("FC2-1389730") == CommunityCast(CastState.NO_CAST_FIELD, url)
        assert partials == []

    @pytest.mark.asyncio
    async def test_server_error_propagates(self) -> None:
        url = f"{BASE}/articles/1389730"
        crawler, _, partials = _crawler({url: _http_error(url, 503)}, cookie="x")
        with pytest.raises(RequestError):
            await crawler.community_actresses("FC2-1389730")
        assert partials == []

    @pytest.mark.asyncio
    async def test_access_gate_blocks_before_any_request(self) -> None:
        # 账号停用 / 熔断 / 请求预算用完时与刮削同一道闸: 不发请求, 抛给调用方.
        crawler, pages, partials = _crawler({}, cookie="x")
        crawler.client.access_gate = MagicMock(return_value=("budget_exhausted", False))
        with pytest.raises(SourceError):
            await crawler.community_actresses("FC2-1389730")
        assert (pages, partials) == ([], [])

    @pytest.mark.asyncio
    async def test_not_fc2_number(self) -> None:
        crawler, pages, _ = _crawler({}, cookie="x")
        assert await crawler.community_actresses("SSIS-001") is None
        assert pages == []


def _actress_page(
    *, logged_in: bool = True, deferred: list[str] | None = None, component: str = "Actresses/Show"
) -> str:
    data = {
        "component": component,
        "props": {
            "auth": {"user": {"id": 1} if logged_in else None},
            "errors": {},
            "actress": {"id": 6061, "name": "演员甲", "alias_name": "えんいんこう 演员乙  演员甲", "image_url": None},
            "comments": [],
        },
        "url": "/actresses/6061",
        "version": VERSION,
        "deferredProps": {"default": ["articles"] if deferred is None else deferred},
    }
    return f'<html><body><script data-page="app" type="application/json">{json.dumps(data, ensure_ascii=False)}</script></body></html>'


def _work(video_id: object, **extra: object) -> dict[str, Any]:
    item: dict[str, Any] = {
        "title": f"作品 {video_id}",
        "video_id": video_id,
        "censored": None,
        "uncensored_image": None,
        "not_found": None,
        "status": None,
        "writer_id": 2,
        "id": 900000,
        "release_date": "2026-12-13",
        "duration": "01:16:42",
        "writer": {"id": 2, "slug": "seller", "name": "卖家甲", "uncensored_image": 0},
        "pivot": {"actress_id": 6061, "article_id": 900000},
    }
    return {**item, **extra}


def _works_payload(items: list[object], *, page: int = 1, total: int = 202, last_page: int = 7) -> dict[str, Any]:
    return {
        "component": "Actresses/Show",
        "props": {
            "errors": {},
            "articles": {
                "current_page": page,
                "data": items,
                "per_page": 30,
                "last_page": last_page,
                "total": total,
                "next_page_url": f"{BASE}/actresses/6061?page={page + 1}",
            },
        },
        "url": f"/actresses/6061?page={page}",
        "version": VERSION,
    }


# (id, 条目, 期望)
_WORK_CASES: list[tuple[str, dict[str, Any], ActressWork | None]] = [
    ("普通", _work(5022865), ActressWork(5022865, "作品 5022865", "2026-12-13", 77, "卖家甲", False, False)),
    (
        "下架且有码, 时长 MM:SS",
        _work(4594740, not_found=1, censored="有", duration="45:10"),
        ActressWork(4594740, "作品 4594740", "2026-12-13", 45, "卖家甲", True, True),
    ),
    (
        "没有卖家与日期",
        _work(1, writer=None, release_date=None, duration=None),
        ActressWork(1, "作品 1", None, None, None, False, False),
    ),
    ("缺商品号", _work(None), None),
    ("商品号是字符串", _work("5022865"), None),
    ("商品号是布尔", _work(True), None),
    ("空标题", _work(2, title="  "), None),
]


class TestActressWorksParse:
    @pytest.mark.parametrize(("item", "expected"), [c[1:] for c in _WORK_CASES], ids=[c[0] for c in _WORK_CASES])
    def test_item(self, item: dict[str, Any], expected: ActressWork | None) -> None:
        got = parse_actress_works(_works_payload([item, "不是对象"]))
        assert got is not None
        assert got[2] == ([expected] if expected else [])

    def test_paging_fields(self) -> None:
        assert parse_actress_works(_works_payload([], page=2, total=202, last_page=7)) == (202, 7, [])

    def test_missing_paging_fields_fall_back(self) -> None:
        payload = _works_payload([_work(1)])
        del payload["props"]["articles"]["total"], payload["props"]["articles"]["last_page"]
        got = parse_actress_works(payload)
        assert got is not None and got[:2] == (1, 1)

    @pytest.mark.parametrize(
        "payload",
        [None, [], {}, {"props": None}, {"props": {"articles": []}}, {"props": {"articles": {"data": None}}}],
        ids=["None", "列表", "空对象", "props 为空", "articles 是列表", "data 为空"],
    )
    def test_broken_payloads(self, payload: object) -> None:
        assert parse_actress_works(payload) is None


class TestActressWorks:
    URL = f"{BASE}/actresses/6061"

    @pytest.mark.asyncio
    async def test_without_cookie_sends_nothing(self) -> None:
        crawler, pages, partials = _crawler({})
        got = await crawler.actress_works(6061)
        assert got.state is WorksState.NOT_LOGGED_IN and got.url == self.URL
        assert (pages, partials) == ([], [])

    @pytest.mark.asyncio
    async def test_first_page(self) -> None:
        crawler, pages, partials = _crawler(
            {self.URL: _actress_page()}, {self.URL: _works_payload([_work(5022865)])}, cookie="x"
        )
        got = await crawler.actress_works(6061)
        assert got.state is WorksState.FOUND and (got.page, got.total, got.last_page) == (1, 202, 7)
        assert [w.video_id for w in got.works] == [5022865]
        assert got.actress == CommunityActress(6061, "演员甲", ("えんいんこう", "演员乙"), self.URL)
        assert pages == [self.URL]
        ((sent_url, headers),) = partials
        assert sent_url == self.URL
        assert headers["X-Inertia-Version"] == VERSION
        assert headers["X-Inertia-Partial-Component"] == "Actresses/Show"
        assert headers["X-Inertia-Partial-Data"] == "articles"

    @pytest.mark.asyncio
    async def test_later_page_uses_page_query(self) -> None:
        url = f"{self.URL}?page=3"
        crawler, pages, partials = _crawler({url: _actress_page()}, {url: _works_payload([], page=3)}, cookie="x")
        got = await crawler.actress_works(6061, 3)
        assert got.state is WorksState.FOUND and got.page == 3
        assert pages == [url] and partials[0][0] == url

    @pytest.mark.parametrize(
        ("answer", "state"),
        [
            (_actress_page(logged_in=False), WorksState.LOGIN_EXPIRED),
            (_http_error(URL, 403), WorksState.LOGIN_EXPIRED),
            (_http_error(URL, 404), WorksState.NOT_FOUND),
            (_actress_page(component="Errors/Show"), WorksState.NOT_FOUND),
            ("<html>不是 Inertia 页面</html>", WorksState.NOT_FOUND),
            (_actress_page(deferred=[]), WorksState.NO_WORKS_FIELD),
        ],
        ids=["游客首屏", "403", "404", "错误页组件", "不是 Inertia", "没有延迟作品列表"],
    )
    @pytest.mark.asyncio
    async def test_no_partial_reload(self, answer: str | RequestError, state: WorksState) -> None:
        crawler, _, partials = _crawler({self.URL: answer}, cookie="x")
        assert (await crawler.actress_works(6061)).state is state
        assert partials == []

    @pytest.mark.asyncio
    async def test_unreadable_partial_is_no_works_field(self) -> None:
        crawler, _, partials = _crawler({self.URL: _actress_page()}, {self.URL: {"props": {}}}, cookie="x")
        got = await crawler.actress_works(6061)
        assert got.state is WorksState.NO_WORKS_FIELD and got.actress is not None
        assert len(partials) == 1

    @pytest.mark.asyncio
    async def test_server_error_propagates(self) -> None:
        crawler, _, _ = _crawler({self.URL: _http_error(self.URL, 503)}, cookie="x")
        with pytest.raises(RequestError):
            await crawler.actress_works(6061)

    @pytest.mark.asyncio
    async def test_access_gate_blocks_before_any_request(self) -> None:
        crawler, pages, partials = _crawler({}, cookie="x")
        crawler.client.access_gate = MagicMock(return_value=("budget_exhausted", False))
        with pytest.raises(SourceError):
            await crawler.actress_works(6061)
        assert (pages, partials) == ([], [])


# (id, auth, 期望)
_AUTH_CASES: list[tuple[str, object, bool]] = [
    ("用户对象", {"user": {"id": 1}}, True),
    ("游客", {"user": None}, False),
    ("没有 user", {}, False),
    ("user 不是对象", {"user": "x"}, False),
    ("auth 不是对象", "x", False),
    ("没有 auth", None, False),
]


@pytest.mark.parametrize(("auth", "expected"), [c[1:] for c in _AUTH_CASES], ids=[c[0] for c in _AUTH_CASES])
def test_is_logged_in(auth: object, expected: bool) -> None:
    props: dict[str, Any] = {} if auth is None else {"auth": auth}
    assert is_logged_in(InertiaPage(component="Articles/Show", version=None, props=props)) is expected


class TestLoginDeclarations:
    def test_profile_declares_login_window_and_probe(self) -> None:
        profile = FC2CMADBCrawler.profile()
        assert profile.login_form is LOGIN_FORM and profile.login_probe is LOGIN_PROBE
        # 表单里有 Turnstile: 不替用户点登录; 成功只认「记住我」cookie (游客也有会话 cookie).
        assert LOGIN_FORM.submit_selector is None
        assert LOGIN_FORM.success_cookie_names == (REMEMBER_COOKIE,)
        assert LOGIN_PROBE.login_cookie_names == (REMEMBER_COOKIE,)

    def test_probe_never_reports_logged_out(self) -> None:
        # 游客首屏判不出「已登录」, 但也不报「未登录」: 登录过期不让刮削熔断.
        assert detect_login_state(_text("1389730.html"), LOGIN_PROBE) == (LoginState.UNKNOWN, None)
        state, marker = detect_login_state(_logged_in(_text("1389730.html")), LOGIN_PROBE)
        assert state is LoginState.LOGGED_IN and marker is not None
