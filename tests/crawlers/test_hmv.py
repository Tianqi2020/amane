"""HMV: 检索 (番号去短横线) → 商品页, カタログNo 核对, 简介 / 标题 / 演员整理, 年龄确认空壳页.

夹具是真实页面 (Shift_JIS 原页转存为 UTF-8), 去掉了脚本 / 样式 / 注释 (商品页的 ``ld+json`` 保留), 不含 cookie 与个人信息.
采集 (2026-12-15, 经本机代理, 带 ``Cookie: CERTIFY=CERTIFY=18&VISIT%5FDATE=``):
``https://www.hmv.co.jp/search/keyword_{MXGS1151,SNOS525,REAL923}/target_ALL/type_sr/``、
``https://www.hmv.co.jp/product/detail/{11106836,17446233}``; 空壳页是同一个检索地址不带 cookie 的响应. 网络一律假通道.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, MediaMetadata, SearchQuery
from amane.crawlers.sites.hmv import HmvCrawler, _performer, _title
from amane.enums import ActorGender
from amane.net.errors import FailureReason, SourceError

FIXTURES = Path(__file__).parent / "fixtures" / "hmv"
BASE = "https://www.hmv.co.jp"
MXGS_SEARCH = f"{BASE}/search/keyword_MXGS1151/target_ALL/type_sr/"
SNOS_SEARCH = f"{BASE}/search/keyword_SNOS525/target_ALL/type_sr/"
NONE_SEARCH = f"{BASE}/search/keyword_REAL923/target_ALL/type_sr/"
MXGS_ITEM = (
    f"{BASE}/artist_%E6%9C%A8%E4%B8%8B%E3%81%B2%E3%81%BE%E3%82%8A_600000000040322/item_"
    "%E8%A6%AA%E3%81%AE%E5%86%8D%E5%A9%9A%E3%81%A7%E7%AA%81%E7%84%B6%E3%81%A7%E3%81%8D%E3%81%9F%E7%BE%A9%E7%90%86"
    "%E3%81%AE%E5%A7%89%E3%81%AB%E6%AC%B2%E6%83%85SEX-%E6%9C%A8%E4%B8%8B%E3%81%B2%E3%81%BE%E3%82%8A_11106836"
)
SNOS_DVD = (
    f"{BASE}/artist_Adult_000000000146573/item_%E6%9C%80%E5%BC%B7%E3%83%88%E3%83%AA%E3%83%97%E3%83%AB%E3%83%92%E3%83%AD"
    "%E3%82%A4%E3%83%B3%E5%85%B1%E6%BC%94%E8%A7%A3%E7%A6%81-%E7%80%AC%E6%88%B8%E7%92%B0%E5%A5%88-%E4%B8%89%E6%BE%84"
    "%E5%AF%A7%E3%80%85-%E7%B4%94%E7%99%BD%E5%BD%A9%E6%B0%B8_17446233"
)


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _crawler(pages: dict[str, str]) -> tuple[HmvCrawler, list[tuple[str, str, object]]]:
    """按 URL 应答的假通道; 返回 (URL, 编码, cookie) 请求记录, 没声明的地址直接失败."""
    web = AsyncMock()
    requested: list[tuple[str, str, object]] = []

    async def get_text(url: str, **kwargs: object) -> str:
        cookies = kwargs.get("cookies")
        requested.append((url, str(kwargs.get("encoding")), cookies() if callable(cookies) else cookies))
        if url in pages:
            return pages[url]
        msg = f"未声明的请求: {url}"
        raise AssertionError(msg)

    web.get_text.side_effect = get_text
    return HmvCrawler(HttpClient(web=web)), requested


def _item(href: str, title: str = "x") -> str:
    return f'<ul class="resultList"><li class="list"><h3 class="title"><a href="{href}">{title}</a></h3></li></ul>'


@pytest.mark.asyncio
async def test_single_performer_title_hit() -> None:
    crawler, requested = _crawler({MXGS_SEARCH: _page("search_mxgs1151.html"), MXGS_ITEM: _page("item_mxgs1151.html")})

    result = await crawler.fetch(SearchQuery(number="MXGS-1151"))

    assert result == MediaMetadata(
        number="MXGS-1151",
        # 站内标题末尾附着的演员名 (brand.name) 已去掉.
        title="親の再婚で突然できた義理の姉に欲情SEX",
        actors=[FilmActor(name="木下ひまり", gender=ActorGender.FEMALE)],
        plot=(
            "親父が再婚したお陰で突然僕に義姉が出来てしまった。彼女は背が高く美脚で超可愛いんだけど、僕を男として見ていない。"
            "いつも無防備でパンチラして来て、彼女に興奮マックスになっていた僕は両親不在の夜、酔って寝てしまった彼女を襲う計画を立てたのだが…。"
        ),
        release="2020-09-16",
        release_physical="2020-09-16",
        poster_urls=["https://img.hmv.co.jp/image/jacket/190/0000111/0/6/836.jpg"],
        source_url=MXGS_ITEM,
    )
    # 检索去掉短横线; 页面按 cp932 解码; 每次请求都带年龄确认 cookie. studio / publisher 不取.
    assert [(url, enc) for url, enc, _ in requested] == [(MXGS_SEARCH, "cp932"), (MXGS_ITEM, "cp932")]
    assert all(cookies == {"CERTIFY": "CERTIFY=18&VISIT%5FDATE="} for _, _, cookies in requested)
    assert result is not None
    assert result.studio is None
    assert result.publisher is None


@pytest.mark.asyncio
async def test_multi_performer_cast_row_and_plot_cleanup() -> None:
    crawler, _ = _crawler(
        {SNOS_SEARCH: _page("search_snos525.html"), SNOS_DVD: _page("item_snos525.html")},
    )

    result = await crawler.fetch(SearchQuery(number="SNOS-525"))

    assert result is not None
    assert result.number == "SNOS-525"
    assert [a.name for a in result.actors] == ["瀬戸環奈", "三澄寧々", "純白彩永"]
    assert all(a.gender is ActorGender.FEMALE for a in result.actors)
    # 多人作品 brand.name 为空, 标题末尾的三个演员名全部去掉.
    assert result.title == "最強トリプルヒロイン共演解禁"
    assert result.plot is not None
    # 出处标注去掉, 站点的全角 ＆lt;br＆gt; 换成换行.
    assert not result.plot.endswith("（販売元資料より）")
    assert result.plot.endswith("あなたは誰を応援する？")
    assert "＆lt;" not in result.plot
    assert result.plot.startswith("【最強トリプルヒロイン、共演解禁】\n\nガチの仲良し")
    assert result.release == "2026-12-22"


@pytest.mark.asyncio
async def test_search_strips_hyphen_for_any_query_form() -> None:
    crawler, requested = _crawler({MXGS_SEARCH: _page("search_none.html")})

    await crawler.fetch(SearchQuery(number="mxgs-1151"))

    assert [url for url, _, _ in requested] == [MXGS_SEARCH]


@pytest.mark.asyncio
async def test_no_result_page_is_miss_without_detail_requests() -> None:
    crawler, requested = _crawler({NONE_SEARCH: _page("search_none.html")})

    assert await crawler.fetch(SearchQuery(number="REAL-923")) is None
    assert [url for url, _, _ in requested] == [NONE_SEARCH]


@pytest.mark.asyncio
async def test_catalog_number_mismatch_is_not_adopted() -> None:
    """检索命中了别的商品 (カタログNo 不同): 不采用, 返回未命中."""
    search = f"{BASE}/search/keyword_MXGS1152/target_ALL/type_sr/"
    crawler, requested = _crawler({search: _page("search_mxgs1151.html"), MXGS_ITEM: _page("item_mxgs1151.html")})

    # 站内检索回了 MXGS1151 的商品, 但要找的是 MXGS-1152.
    assert await crawler.fetch(SearchQuery(number="MXGS-1152")) is None
    assert [url for url, _, _ in requested] == [search, MXGS_ITEM]


@pytest.mark.asyncio
async def test_candidates_are_checked_in_order_and_capped() -> None:
    """前面的候选カタログNo 不同时顺着往后找; 最多核对 3 个."""
    other = _page("item_snos525.html")
    wanted = _page("item_mxgs1151.html")
    hrefs = [f"{BASE}/product/detail/{i}" for i in range(1, 6)]
    search = (
        "<html><head><title>MXGS1151｜検索｜HMV&amp;BOOKS online</title></head><body>"
        + "".join(_item(h) for h in hrefs)
        + "</body></html>"
    )
    crawler, requested = _crawler(
        {MXGS_SEARCH: search, hrefs[0]: other, hrefs[1]: wanted, hrefs[2]: other, hrefs[3]: wanted}
    )

    result = await crawler.fetch(SearchQuery(number="MXGS-1151"))

    assert result is not None
    assert result.number == "MXGS-1151"
    assert [url for url, _, _ in requested] == [MXGS_SEARCH, hrefs[0], hrefs[1]]

    only_other, requested = _crawler(
        {MXGS_SEARCH: search, **dict.fromkeys(hrefs[:3], other)},
    )
    assert await only_other.fetch(SearchQuery(number="MXGS-1151")) is None
    assert [url for url, _, _ in requested] == [MXGS_SEARCH, *hrefs[:3]]


@pytest.mark.asyncio
async def test_age_gate_shell_search_page_is_an_error_not_a_miss() -> None:
    crawler, _ = _crawler({MXGS_SEARCH: _page("search_shell.html")})

    with pytest.raises(SourceError) as info:
        await crawler.fetch(SearchQuery(number="MXGS-1151"))

    assert info.value.reason is FailureReason.AGE_VERIFICATION


@pytest.mark.asyncio
async def test_age_gate_shell_detail_page_is_an_error() -> None:
    crawler, _ = _crawler({MXGS_SEARCH: _page("search_mxgs1151.html"), MXGS_ITEM: _page("search_shell.html")})

    with pytest.raises(SourceError) as info:
        await crawler.fetch(SearchQuery(number="MXGS-1151"))

    assert info.value.reason is FailureReason.AGE_VERIFICATION


@pytest.mark.asyncio
async def test_sold_out_redirect_page_is_not_found_not_an_age_gate() -> None:
    """已下架的商品页 302 到 ``/product/soldout.asp``: 页面带 XML 声明与 xmlns, 按 XML 解析时取不到 ``<title>`` 曾被当成空壳页 (实测
    2026-12-20, 年龄 cookie 有效). 认成「该站没有」(返回 None), 不抛年龄确认失败."""
    crawler, _ = _crawler({MXGS_SEARCH: _page("search_mxgs1151.html"), MXGS_ITEM: _page("soldout.html")})

    assert await crawler.fetch(SearchQuery(number="MXGS-1151")) is None


@pytest.mark.asyncio
async def test_sold_out_candidate_does_not_stop_the_next_candidate() -> None:
    hrefs = [f"{BASE}/product/detail/{i}" for i in range(2)]
    search = (
        "<html><head><title>MXGS1151｜検索｜HMV&amp;BOOKS online</title></head><body>"
        + "".join(_item(h) for h in hrefs)
        + "</body></html>"
    )
    crawler, requested = _crawler(
        {MXGS_SEARCH: search, hrefs[0]: _page("soldout.html"), hrefs[1]: _page("item_mxgs1151.html")}
    )

    result = await crawler.fetch(SearchQuery(number="MXGS-1151"))

    assert result is not None and result.number == "MXGS-1151"
    assert [url for url, _, _ in requested] == [MXGS_SEARCH, *hrefs]


def test_blu_ray_suffix_and_unknown_tail_names() -> None:
    assert _title("最強トリプルヒロイン共演解禁 瀬戸環奈 三澄寧々 (ブルーレイディスク)", ["瀬戸環奈", "三澄寧々"]) == (
        "最強トリプルヒロイン共演解禁"
    )
    # 末尾不是已知演员名的不动.
    assert _title("タイトル 別人", ["木下ひまり"]) == "タイトル 別人"
    # 标题整个就是演员名时不剥空.
    assert _title("木下ひまり", ["木下ひまり"]) == "木下ひまり"


def test_same_name_artist_suffix_is_dropped() -> None:
    """同名艺人 HMV 写作 ``皆瀬あかり (Adult)`` (真站 FOCS-084 的 brand.name), 名字与标题末尾比对都按去掉后缀的写法."""
    name = _performer("皆瀬あかり (Adult)")
    assert name == "皆瀬あかり"
    assert _performer("皆瀬あかり（Adult）") == "皆瀬あかり"
    assert _title("甘サド美少女が優しく搾精！ 皆瀬あかり", [name]) == "甘サド美少女が優しく搾精！"


def test_profile_carries_age_cookie_and_registers_in_censored_tail() -> None:
    from amane.config.manager import _DEFAULT_CONTENT_ROUTES
    from amane.enums import SiteName
    from amane.parsing import ContentType

    assert HmvCrawler.profile().cookies == {"CERTIFY": "CERTIFY=18&VISIT%5FDATE="}
    # (fork) stash-box 来源 JAVStash 排在 HMV 之后.
    assert _DEFAULT_CONTENT_ROUTES[ContentType.CENSORED][-2:] == [SiteName.HMV, SiteName.JAVSTASH]


@pytest.mark.asyncio
async def test_brand_name_is_not_a_performer_unless_the_item_hangs_under_that_artist_page() -> None:
    """没有「キャスト」行时, brand.name 只有在商品地址挂在同名艺人页下才当演员; 挂在通用 Adult 艺人页下时不取演员."""
    artist = "%E6%9C%A8%E4%B8%8B%E3%81%B2%E3%81%BE%E3%82%8A_600000000040322"
    page = _page("item_mxgs1151.html")
    assert artist in page
    generic = page.replace(artist, "Adult_000000000146573")
    crawler, _ = _crawler({MXGS_SEARCH: _page("search_mxgs1151.html"), MXGS_ITEM: generic})
    crawler_same, _ = _crawler({MXGS_SEARCH: _page("search_mxgs1151.html"), MXGS_ITEM: page})

    result = await crawler.fetch(SearchQuery(number="MXGS-1151"))
    same = await crawler_same.fetch(SearchQuery(number="MXGS-1151"))

    assert same is not None and [a.name for a in same.actors] == ["木下ひまり"]
    assert result is not None and result.actors == [] and result.number == "MXGS-1151"


@pytest.mark.asyncio
async def test_runtime_from_the_extra_information_row() -> None:
    """(fork) 简介没写片长时取「追加情報 : 収録時間」."""
    page = _page("item_mxgs1151.html")
    row = (
        '<div class="listShort"><div class="left">追加情報</div><span class="separate">:</span>'
        '<div class="right">収録時間: 110分</div></div>'
    )
    at = page.index('<div class="listShort')
    page = re.sub(r"収録時間\s*[:：]\s*\d+\s*分", "", page)
    page = page[:at] + row + page[at:]
    crawler, _ = _crawler({MXGS_SEARCH: _page("search_mxgs1151.html"), MXGS_ITEM: page})

    result = await crawler.fetch(SearchQuery(number="MXGS-1151"))

    assert result is not None
    assert result.runtime == 110
