"""ながえスタイル官网: 检索页 → 详情页, 详情页品番核对, 日期口径, 封面横竖版, 番号路由.

作品类型 ``works`` 没有开放 WP REST (``/wp-json/wp/v2/types`` 只有 post / page / attachment / wp_block), 所以走站内检索.
夹具是真实页面, 只裁掉页头页脚、侧栏 (新着作品) 与关联作品区 (保留检索主列表与作品详情区, 不改任何字段); 网络一律假通道.
采集: ``curl -x http://127.0.0.1:25970`` 取 ``/?s=NSFS-001`` 与 ``/works/17639/`` (2026-12-09).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.nagae import NagaeCrawler, page_number
from amane.enums import ActorGender

FIXTURES = Path(__file__).parent / "fixtures" / "nagae"
BASE = "https://www.nagae-style.com"
WORK = f"{BASE}/works/17639/"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _crawler(pages: Mapping[str, str]) -> tuple[NagaeCrawler, AsyncMock, list[str]]:
    """按 URL 子串应答的假通道; 返回已请求的 URL 列表, 没声明的地址直接失败."""
    web = AsyncMock()
    requested: list[str] = []

    async def get_text(url: str, **kwargs: object) -> str:
        requested.append(url)
        for needle, body in pages.items():
            if needle in url:
                return body
        msg = f"未声明的请求: {url}"
        raise AssertionError(msg)

    web.get_text.side_effect = get_text
    return NagaeCrawler(HttpClient(web=web)), web, requested


def _hit_pages() -> dict[str, str]:
    return {"?s=NSFS-001": _page("search_nsfs-001.html"), "/works/17639/": _page("work_17639.html")}


@pytest.mark.asyncio
async def test_hit_parses_all_fields() -> None:
    crawler, _, requested = _crawler(_hit_pages())

    result = await crawler.fetch(SearchQuery(number="NSFS-001"))

    assert result == MediaMetadata(
        number="NSFS-001",
        title="泣きぼくろの誘惑 通野未帆 ベスト",
        actors=[FilmActor(name="通野未帆", gender=ActorGender.FEMALE)],
        studio="ながえスタイル",
        release="2021-06-13",
        release_physical="2021-06-13",
        runtime=243,
        tags=["ながえSTYLE", "ドラマ", "主婦", "人妻", "厳選女優", "永久保存版", "熟女"],
        plot="通野未帆のツンデレにハマったら最後！オヤジたちの精子も魂も吸い取られてしまう。",
        # 竖版正面只在检索结果缩略图里出现 (-02), 详情页主图 (-01) 是横版全封.
        poster_urls=[f"{BASE}/wp/wp-content/uploads/2021/05/NSFS-001-02.jpg"],
        thumb_urls=[f"{BASE}/wp/wp-content/uploads/2021/05/NSFS-001-01.jpg"],
        extrafanart=[
            f"{BASE}/wp/wp-content/uploads/2021/05/{name}-640x426.jpg"
            for name in (
                "1-2",
                "2-4",
                "4-4",
                "5-4",
                "6-3",
                "7-3",
                "9-3",
                "10-4",
                "13-2",
                "14-3",
                "15-3",
                "16-4",
                "17-3",
                "18-3",
                "19-3",
                "20-3",
            )
        ],
        source_url=WORK,
    )
    # 检索 + 详情共两次请求; 检索页只读主列表, 不被侧栏链接带偏.
    assert requested == [f"{BASE}/?s=NSFS-001", WORK]


@pytest.mark.asyncio
async def test_no_results_returns_none_after_one_request() -> None:
    crawler, _, requested = _crawler({"?s=NSFS-99999": _page("search_missing.html")})

    assert await crawler.fetch(SearchQuery(number="NSFS-99999")) is None
    assert requested == [f"{BASE}/?s=NSFS-99999"]


@pytest.mark.asyncio
async def test_fuzzy_hit_with_other_number_is_rejected() -> None:
    """检索是模糊的: 命中的详情页品番与查询番号不一致时必须丢弃, 不能当成这部片."""
    pages = {"?s=NSFS-002": _page("search_nsfs-001.html"), "/works/17639/": _page("work_17639.html")}
    crawler, _, requested = _crawler(pages)

    assert await crawler.fetch(SearchQuery(number="NSFS-002")) is None
    assert requested == [f"{BASE}/?s=NSFS-002", WORK]


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["NSFS-001", "nsfs001", "NSFS-1", "NSFS 001"])
async def test_number_spellings_search_the_same_term(number: str) -> None:
    crawler, _, requested = _crawler(_hit_pages())

    result = await crawler.fetch(SearchQuery(number=number))

    assert result is not None
    assert result.number == "NSFS-001"
    assert requested[0] == f"{BASE}/?s=NSFS-001"


@pytest.mark.asyncio
async def test_rental_number_also_matches() -> None:
    """品番栏同时有「品番（レンタル）BNSR-019」: 查询号对上任一个即同一部."""
    crawler, _, _ = _crawler({"?s=BNSR-019": _page("search_nsfs-001.html"), "/works/17639/": _page("work_17639.html")})

    result = await crawler.fetch(SearchQuery(number="BNSR-019"))

    assert result is not None
    assert result.number == "BNSR-019"


@pytest.mark.parametrize(
    ("number", "expected"),
    [("nsfs001", "NSFS-001"), ("NGVR-19", "NGVR-019"), ("BNSPS-1234", "BNSPS-1234"), ("", None), ("NSFS", None)],
)
def test_page_number(number: str, expected: str | None) -> None:
    assert page_number(number) == expected


@pytest.mark.asyncio
async def test_unshaped_number_sends_no_request() -> None:
    crawler, _, requested = _crawler({})

    assert await crawler.fetch(SearchQuery(number="NSFS")) is None
    assert requested == []


@pytest.mark.parametrize(
    ("number", "accepted"),
    [
        ("NSFS-001", True),
        ("nsps036", True),
        ("BNSPS-001", True),
        ("BNSR-019", True),  # 品番（レンタル）的前缀, 只在 ながえ 出现
        ("NGVR-019", True),
        ("SSIS-001", False),
        ("NS-001", False),  # 前缀必须整段相等
        ("", False),
    ],
)
def test_accepts_only_own_prefixes_without_requests(number: str, accepted: bool) -> None:
    crawler, web, _ = _crawler(_hit_pages())

    assert crawler.accepts(SearchQuery(number=number)) is accepted
    web.get_text.assert_not_awaited()


def _search_with(*extra_items: str) -> str:
    """在真实检索页的主列表里追加若干条目 (模糊检索会把无关作品排在前面)."""
    page = _page("search_nsfs-001.html")
    return page.replace("</ul>", "".join(extra_items) + "</ul>", 1)


def _item(work_id: int, stem: str) -> str:
    base = f"{BASE}/wp/wp-content/uploads/2021/05/{stem}-02.jpg"
    return (
        f'<li class="item clearfix"><div class="thumb"><a href="{BASE}/works/{work_id}/"><img src="{base}"></a></div>'
        f'<div class="info"><dl><dt class="title"><a href="{BASE}/works/{work_id}/">其他作品</a></dt></dl></div></li>'
    )


@pytest.mark.asyncio
async def test_matching_candidate_ranked_fourth_is_tried_first() -> None:
    """模糊检索把正确作品排在第 4: 按缩略图文件名先挑前缀与数值一致者, 不被 ``_MAX_CANDIDATES`` 挤掉."""
    others = [_item(100 + i, f"BNSPS-00{i}") for i in range(3)]
    first = _search_with()  # 真实条目 (NSFS-001) 在最前
    # 把真实条目挪到最后: 拆出它再追加到其他条目之后.
    head, tail = first.split('<li class="item clearfix">', 1)
    item = '<li class="item clearfix">' + tail.split("</li>", 1)[0] + "</li>"
    rest = tail.split("</li>", 1)[1]
    page = head + "".join(others) + item + rest
    crawler, _, requested = _crawler({"?s=NSFS-001": page, "/works/17639/": _page("work_17639.html")})

    result = await crawler.fetch(SearchQuery(number="NSFS-001"))

    assert result is not None
    assert result.number == "NSFS-001"
    assert requested == [f"{BASE}/?s=NSFS-001", WORK]


@pytest.mark.asyncio
async def test_candidates_other_than_work_pages_are_ignored() -> None:
    """检索主列表里只有 ``/works/<数字>/`` 算作品; 活动页等链接不取详情."""
    bogus = _item(1, "NSFS-001").replace(f"{BASE}/works/1/", f"{BASE}/news/1/")
    page = _page("search_nsfs-001.html").replace('<li class="item clearfix">', bogus + '<li class="item clearfix">', 1)
    crawler, _, requested = _crawler({"?s=NSFS-001": page, "/works/17639/": _page("work_17639.html")})

    assert await crawler.fetch(SearchQuery(number="NSFS-001")) is not None
    assert requested == [f"{BASE}/?s=NSFS-001", WORK]


@pytest.mark.asyncio
async def test_unverified_first_candidate_is_never_returned() -> None:
    """``_search`` 只返回核对过品番的详情页地址: 首条不一致就是未命中, 不回退首条."""
    crawler, _, _ = _crawler({"?s=NSFS-002": _page("search_nsfs-001.html"), "/works/17639/": _page("work_17639.html")})

    assert await crawler._search(SearchQuery(number="NSFS-002")) is None


@pytest.mark.asyncio
async def test_unparsable_sale_date_falls_back_to_rental_then_digital_date() -> None:
    """日期先各自规范化再回退: 「未定」不能压住有效日期; 缺セル発売日时实体版日期取レンタル開始日."""
    # 夹具里セル発売日 2021年06月13日, レンタル開始日 2021年07月12日; 把前者改成「未定」.
    work = _page("work_17639.html").replace("<td>2021年06月13日</td>", "<td>未定</td>")
    assert "未定" in work
    crawler, _, _ = _crawler({"?s=NSFS-001": _page("search_nsfs-001.html"), "/works/17639/": work})

    result = await crawler.fetch(SearchQuery(number="NSFS-001"))

    assert result is not None
    assert result.release_physical == "2021-07-12"
    assert result.release == "2021-07-12"


@pytest.mark.asyncio
async def test_only_the_detail_page_is_captured_not_the_search_page() -> None:
    """D1 = a: 只存影片详情页. 检索页 (``/?s=``) 的原文不记, 详情页记一份."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from amane.crawlers.http import collect_details
    from amane.enums import BrowserMode
    from amane.net.http import RateLimiters, WebClient

    pages = _hit_pages()

    async def request(method: str, url: str, **kwargs: object) -> SimpleNamespace:
        body = next(b for needle, b in pages.items() if needle in url).encode()
        return SimpleNamespace(
            content=body,
            text=body.decode(),
            status_code=200,
            url=url,
            encoding="utf-8",
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

    web = WebClient(limiters=RateLimiters(default_rate=100))
    web.request = AsyncMock(side_effect=request)  # type: ignore[method-assign]
    crawler = NagaeCrawler(HttpClient(web=web, browser_mode=BrowserMode.OFF))
    with collect_details() as collector:
        assert await crawler.fetch(SearchQuery(number="NSFS-001")) is not None
    assert [page.url for page in collector.pages] == [WORK]
