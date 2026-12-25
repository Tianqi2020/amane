"""第三段的三个 wiki 类兜底来源: AV-wiki / 素人系総合 wiki (按作品) / みんなのAV (作品页).

夹具是手作的最小页面, 标题等换成中性占位文字; 结构依据下列样本 (只读参考, 不在仓库里):
- AV-wiki: ``<临时目录>\\q64probe\\avw_huntc024.html`` / ``avw_real923.html``
- 素人系総合 wiki: ``<临时目录>\\mk-stats\\fallback\\sougou2\\{s1,s1_21}.html`` (厂牌页与号段子页)、``mk-stats\\retest\\wiki\\12.html`` (出演順)
- みんなのAV: ``<临时目录>\\mk-stats\\retest\\mn\\actress25624.html`` / ``work_av323498.html``
网络一律用假的 WebClient, 不联网.
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Mapping
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.config import SiteConfig
from amane.crawlers import host_gate
from amane.crawlers.actor.sites.sougouwiki import SougouWikiActorCrawler, page_url
from amane.crawlers.factory import CrawlerFactory
from amane.crawlers.http import HttpClient, collect_details, record_source_page
from amane.crawlers.models import FilmActor, SearchQuery
from amane.crawlers.sites import avwiki, sougouwiki_film
from amane.crawlers.sites.avwiki import AvWikiCrawler, parse_work_page
from amane.crawlers.sites.minnano_film import (
    MinnanoFilmCrawler,
    find_listed,
    parse_actress_page,
)
from amane.crawlers.sites.minnano_film import parse_work_page as parse_minnano_work
from amane.crawlers.sites.sougouwiki_film import (
    SougouWikiFilmCrawler,
    parse_table_page,
    pick_range,
)
from amane.enums import ActorGender, MetadataField, SiteName
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

NUMBER = "TSTA-123"
BASE_SOUGOU = "https://seesaawiki.jp"


def _web(pages: Mapping[str, str | RequestError]) -> tuple[AsyncMock, list[tuple[str, dict]]]:
    """假 WebClient: 按地址给页面或抛错, 记下实际请求的 (地址, 参数)."""
    requested: list[tuple[str, dict]] = []

    async def get_text(url: str, **kwargs: object) -> str:
        requested.append((url, kwargs))
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    web = AsyncMock()
    web.get_text.side_effect = get_text
    return web, requested


def _not_found(url: str) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message="404", status=404))


def _query(
    number: str = NUMBER,
    *,
    actors: list[FilmActor] | None = None,
    publisher: str | None = None,
    studio: str | None = None,
    series: str | None = None,
    content_type: ContentType | None = ContentType.CENSORED,
) -> SearchQuery:
    partial = AggregatedMetadata(number=number, actors=actors or [], publisher=publisher, studio=studio, series=series)
    return SearchQuery(number, content_type=content_type, partial_result=partial)


def _female(name: str) -> FilmActor:
    return FilmActor(name=name, gender=ActorGender.FEMALE)


@pytest.fixture(autouse=True)
def _clear_sougou_cache() -> None:
    sougouwiki_film.clear_cache()


# ---------------------------------------------------------------------------------------------------------------------
# AV-wiki
# ---------------------------------------------------------------------------------------------------------------------


def _avwiki_page(number: str = "TSTA-123", *, actors: tuple[str, ...] = ("試験花子", "試験二郎子")) -> str:
    links = "".join(f'<a href="https://av-wiki.net/av-actress/x{i}/" rel="tag">{n}</a>' for i, n in enumerate(actors))
    return (
        '<html><body><article><header><div class="article-thumbnail text-center"><a href="x">'
        '<img src="https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/tsta00123/tsta00123pl.jpg?f=webp" alt="t"/></a></div></header>'
        f'<section class="article-body"><div class="blockquote-like"><p>【{number}】テスト作品の標題</p></div>'
        '<h2>作品の概要</h2><dl class="dltable"><dt>メーカー</dt><dd>テストメーカー</dd><dt>レーベル</dt><dd>テストレーベル</dd>'
        f"<dt>AV女優名</dt><dd>{links}</dd><dt>メーカー品番</dt><dd>{number}</dd>"
        "<dt>FANZA品番</dt><dd>tsta00123</dd><dt>配信開始日</dt><dd>2024-01-19</dd></dl></section></article></body></html>"
    )


class TestAvWiki:
    def test_traits_and_defaults(self) -> None:
        profile = AvWikiCrawler.profile()
        assert profile.name == SiteName.AVWIKI == "avwiki"
        assert SourceTrait.RESCUE in profile.traits
        assert MetadataField.ACTORS in (profile.rescue_fields or ())  # 按解析得出的字段声明
        assert MetadataField.PLOT not in (profile.rescue_fields or ())

    def test_unlinked_cast_keeps_bracket_alias_list_together(self) -> None:
        page = _avwiki_page().replace(
            '<a href="https://av-wiki.net/av-actress/x0/" rel="tag">試験花子</a>'
            '<a href="https://av-wiki.net/av-actress/x1/" rel="tag">試験二郎子</a>',
            "晶エリー（新井エリー、大沢佑香）、永井マリア/甲子",
        )
        meta = parse_work_page(page, "https://av-wiki.net/tsta-123/")
        assert meta is not None
        assert [a.name for a in meta.actors] == ["晶エリー（新井エリー、大沢佑香）", "永井マリア", "甲子"]

    def test_parse_fields(self) -> None:
        meta = parse_work_page(_avwiki_page(), "https://av-wiki.net/tsta-123/")
        assert meta is not None
        assert meta.number == "TSTA-123"
        assert meta.title == "テスト作品の標題"  # 「【番号】」前缀去掉
        assert meta.studio == "テストメーカー" and meta.publisher == "テストレーベル"
        assert [(a.name, a.gender) for a in meta.actors] == [
            ("試験花子", ActorGender.FEMALE),
            ("試験二郎子", ActorGender.FEMALE),
        ]
        assert meta.release == "2024-01-19" and meta.release_digital == "2024-01-19"
        assert meta.external_id == "tsta00123"
        assert meta.source_url == "https://av-wiki.net/tsta-123/"
        assert meta.plot is None and meta.runtime is None
        # 封面去掉 ?f=webp, 经 DMM 图床规则给候选.
        assert meta.thumb_urls[-1] == "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/tsta00123/tsta00123pl.jpg"
        assert meta.poster_urls and meta.poster_urls[0].endswith("tsta00123ps.jpg")

    def test_page_without_summary_table_is_none(self) -> None:
        assert parse_work_page("<html><body>nope</body></html>", "u") is None

    @pytest.mark.parametrize(
        ("number", "url"),
        [
            ("TSTA-123", "https://av-wiki.net/tsta-123/"),
            ("tsta123", "https://av-wiki.net/tsta-123/"),
            ("300MIUM-123", "https://av-wiki.net/300mium-123/"),
            ("not a number", None),
        ],
    )
    def test_page_url(self, number: str, url: str | None) -> None:
        assert avwiki.page_url("https://av-wiki.net", number) == url

    @pytest.mark.asyncio
    async def test_fetch_hits(self) -> None:
        web, requested = _web({"https://av-wiki.net/tsta-123/": _avwiki_page()})
        meta = await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert meta is not None and meta.title == "テスト作品の標題"
        assert [url for url, _ in requested] == ["https://av-wiki.net/tsta-123/"]

    @pytest.mark.asyncio
    async def test_404_is_not_found(self) -> None:
        url = "https://av-wiki.net/tsta-123/"
        alt = "https://av-wiki.net/tsta00123/"
        web, requested = _web({url: _not_found(url), alt: _not_found(alt)})
        with pytest.raises(SourceError) as info:
            await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert info.value.reason is FailureReason.NOT_FOUND
        assert [u for u, _ in requested] == [url, alt]  # 两种写法都没有才判站内没有, 不用站内搜索

    @pytest.mark.parametrize(
        ("number", "urls"),
        [
            ("IPX-193", ["https://av-wiki.net/ipx-193/", "https://av-wiki.net/ipx00193/"]),
            ("OYC-228", ["https://av-wiki.net/oyc-228/", "https://av-wiki.net/oyc00228/"]),
            ("300MIUM-123", ["https://av-wiki.net/300mium-123/", "https://av-wiki.net/300mium00123/"]),
            ("ABC-123456", ["https://av-wiki.net/abc-123456/", "https://av-wiki.net/abc123456/"]),
            ("not a number", []),
        ],
    )
    def test_page_urls_two_spellings(self, number: str, urls: list[str]) -> None:
        assert avwiki.page_urls("https://av-wiki.net", number) == urls
        assert avwiki.page_urls("https://av-wiki.net", number, alt=False) == urls[:1]

    @pytest.mark.asyncio
    async def test_falls_back_to_the_fanza_spelling_when_the_first_is_404(self) -> None:
        first, second = "https://av-wiki.net/tsta-123/", "https://av-wiki.net/tsta00123/"
        web, requested = _web({first: _not_found(first), second: _avwiki_page()})
        meta = await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert meta is not None and meta.number == "TSTA-123" and meta.source_url == second
        assert [u for u, _ in requested] == [first, second]

    @pytest.mark.asyncio
    async def test_first_spelling_hit_makes_no_second_request(self) -> None:
        web, requested = _web({"https://av-wiki.net/tsta-123/": _avwiki_page()})
        assert await AvWikiCrawler(HttpClient(web=web)).fetch(_query()) is not None
        assert len(requested) == 1

    @pytest.mark.asyncio
    async def test_page_that_does_not_exist_also_tries_the_second_spelling(self) -> None:
        """200 但没有概要表 (站内「页面不存在」) 与 404 同样处理."""
        first, second = "https://av-wiki.net/tsta-123/", "https://av-wiki.net/tsta00123/"
        web, requested = _web({first: "<html><body>not found</body></html>", second: _avwiki_page()})
        meta = await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert meta is not None and [u for u, _ in requested] == [first, second]

    @pytest.mark.asyncio
    async def test_second_spelling_still_needs_the_page_number_to_match(self) -> None:
        first, second = "https://av-wiki.net/tsta-123/", "https://av-wiki.net/tsta00123/"
        web, _ = _web({first: _not_found(first), second: _avwiki_page(number="TSTA-124")})
        with pytest.raises(SourceError) as info:
            await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert info.value.reason is FailureReason.NOT_FOUND

    @pytest.mark.asyncio
    async def test_switch_off_tries_only_the_first_spelling(self) -> None:
        first = "https://av-wiki.net/tsta-123/"
        web, requested = _web({first: _not_found(first)})
        with avwiki.alt_slug(False), pytest.raises(SourceError):
            await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert [u for u, _ in requested] == [first]

    @pytest.mark.asyncio
    async def test_other_errors_do_not_try_the_second_spelling(self) -> None:
        first = "https://av-wiki.net/tsta-123/"
        boom = RequestError(first, RequestFailure(kind=FailureKind.HTTP_STATUS, message="503", status=503))
        web, requested = _web({first: boom})
        with pytest.raises((SourceError, RequestError)):
            await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert [u for u, _ in requested] == [first]

    @pytest.mark.asyncio
    async def test_page_number_must_match_the_query(self) -> None:
        alt = "https://av-wiki.net/tsta00123/"
        web, _ = _web({"https://av-wiki.net/tsta-123/": _avwiki_page(number="TSTA-124"), alt: _not_found(alt)})
        with pytest.raises(SourceError) as info:
            await AvWikiCrawler(HttpClient(web=web)).fetch(_query())
        assert info.value.reason is FailureReason.NOT_FOUND

    def test_only_censored_content(self) -> None:
        crawler = AvWikiCrawler(HttpClient(web=AsyncMock()))
        assert crawler.accepts(_query())
        assert not crawler.accepts(_query(content_type=ContentType.UNCENSORED))


# ---------------------------------------------------------------------------------------------------------------------
# 素人系総合 wiki (按作品)
# ---------------------------------------------------------------------------------------------------------------------

LABEL = "テストレーベル"
SUB_URL = f"{BASE_SOUGOU}/w/sougouwiki/d/%a5%b5%a5%d6%201"  # 号段子页 (任意地址, 只要是 /d/ 页)
INDEX_URL = f"{BASE_SOUGOU}/w/sougouwiki/d/%a5%c8%a5%c3%a5%d7"


def _label_page(*, with_ranges: bool = True, index: bool = False) -> str:
    """厂牌页: 号段表 (前缀格 rowspan 只写在第一行)."""
    ranges = (
        "<table><tr><th>前缀</th><th>号段</th><th>页面</th><th>期间</th></tr>"
        f'<tr><td rowspan="2">TSTA</td><td>001〜200</td><td><a href="{SUB_URL}">テスト 1</a></td><td>2021/02〜2021/10</td></tr>'
        f'<tr><td>201〜400</td><td><a href="{SUB_URL}2">テスト 2</a></td><td>2021/10〜2022/05</td></tr>'
        f'<tr><td rowspan="1">TSTB</td><td>001〜200</td><td><a href="{SUB_URL}3">テスト 3</a></td><td>2022/05〜</td></tr></table>'
        if with_ranges
        else ""
    )
    link = f'<a href="{INDEX_URL}#MAIN">テスト 作品一覧</a>' if index else ""
    return f'<html><body><div class="user-area">{link}{ranges}</div></body></html>'


def _sub_page(*, cast_cell: str = "<a>試験花子</a>／<a>試験二郎子</a>", number_cell: str = "TSTA-123") -> str:
    return (
        '<html><body><table class="edit"><thead><tr><th>NO</th><th>PHOTO</th><th>TITLE</th><th>ACTRESS</th><th>RELEASE</th>'
        "<th>NOTE</th></tr></thead><tbody>"
        f"<tr><td><a>{number_cell}</a></td><td></td><td>テスト作品の標題 試験花子 試験二郎子</td><td>{cast_cell}</td>"
        "<td>2021/02/19</td><td></td></tr>"
        "<tr><td><a>TSTA-124</a></td><td></td><td>別の作品</td><td><a>別人</a></td><td>2021/03/07</td><td></td></tr>"
        "</tbody></table></body></html>"
    )


def _series_page(
    *, subtitle: str = "II セカンド<br>宣伝の文句！", release: str = "2020-11-20", number: str = "TSTA-123"
) -> str:
    """系列页: 系列名是页名, 表里只有副标题."""
    return (
        "<html><head><title>試験(秘)クラブ - 素人系総合 wiki</title></head><body><table><tr><th>NO</th><th>PHOTO</th><th>SUBTITLE</th>"
        "<th>ACTRESS</th><th>RELEASE</th></tr>"
        f"<tr><td><a>{number}</a></td><td></td><td>{subtitle}</td><td><a>試験花子</a>／<a>試験二郎子</a>ほか</td><td>{release}</td></tr>"
        "</table></body></html>"
    )


def _actor_page(
    *,
    names: str = "試験花子（てすとはなこ）",
    entries: str = "2021/02/19 TSTA-123<br />テスト作品の標題<br />出演者：試験花子／試験二郎子<br />",
) -> str:
    return (
        '<html><body><div class="user-area"><h3>' + names + "</h3>"
        f'<div class="wiki-section-body-1">{entries}2020/01/01 TSTA-001<br />古い作品<br /></div></div></body></html>'
    )


def _redirect_page(target: str) -> str:
    return f'<html><body><div class="user-area">リダイレクト：<a href="x">{target}</a></div></body></html>'


def _search_url(number: str = NUMBER) -> str:
    return f"{BASE_SOUGOU}/w/sougouwiki/search?keywords={number}"


def _hits(*found: tuple[str, str]) -> str:
    """站内搜索结果页: (页面地址, 摘要)."""
    boxes = "".join(
        f'<div class="body"><h3 class="keyword"><a href="{url}">頁</a></h3><p class="text">{summary}</p></div>'
        for url, summary in found
    )
    return f'<html><body><div class="result-box">{boxes}</div></body></html>'


def _sougou(pages: Mapping[str, str | RequestError]) -> tuple[SougouWikiFilmCrawler, list[tuple[str, dict]]]:
    """没给搜索页时, 站内搜索一律没有结果."""
    web, requested = _web({_search_url(): _hits(), **pages})
    return SougouWikiFilmCrawler(HttpClient(web=web)), requested


def _label_url(label: str = LABEL) -> str:
    url = page_url(BASE_SOUGOU, label)
    assert url is not None
    return url


class TestSougouWikiFilmParsing:
    def test_traits_and_name_are_separate_from_the_actor_source(self) -> None:
        profile = SougouWikiFilmCrawler.profile()
        assert profile.name == SiteName.SOUGOUWIKI_FILM != SiteName.SOUGOUWIKI
        assert SourceTrait.RESCUE in profile.traits

    def test_table_rows(self) -> None:
        page = parse_table_page(_sub_page())
        row = page.rows[0]
        assert row.number == "TSTA-123"
        assert row.title == "テスト作品の標題"  # 末尾附着的演员名去掉
        assert row.cast == ("試験花子", "試験二郎子")
        assert row.release == "2021-02-19"
        assert not row.ordered

    @pytest.mark.parametrize("mark", ["?", "？", ""])
    def test_question_mark_cast_means_no_actors(self, mark: str) -> None:
        assert parse_table_page(_sub_page(cast_cell=mark)).rows[0].cast == ()

    def test_actor_without_a_page_comes_from_the_add_link(self) -> None:
        # wiki 上还没有页面的演员: 名字是普通文字, 后跟「?」新建链接, 名字在 pagename (EUC-JP) 里; 「?」本身不是名字.
        pagename = quote("和葉のぞみ".encode("euc_jp"))
        add = f'<small><a rel="nofollow" href="https://seesaawiki.jp/w/sougouwiki/e/add?pagename={pagename}">?</a></small>'
        alone = f'<span style="color:gray;background-color:yellow">和葉のぞみ</span>{add}'
        assert parse_table_page(_sub_page(cast_cell=alone)).rows[0].cast == ("和葉のぞみ",)
        mixed = f"<a>試験花子</a>／{alone}／<a>試験二郎子</a>"
        assert parse_table_page(_sub_page(cast_cell=mixed)).rows[0].cast == ("試験花子", "和葉のぞみ", "試験二郎子")

    def test_add_link_shown_name_wins_over_pagename(self) -> None:
        # wiki 的 [[显示名>页名]]: 页面上显示「植村まさ子」, 新建链接的 pagename 是另一个名字; 与普通链接一样取显示的写法.
        pagename = quote("桧山えつ子".encode("euc_jp"))
        add = f'<small><a rel="nofollow" href="https://seesaawiki.jp/w/sougouwiki/e/add?pagename={pagename}">?</a></small>'
        cell = f'<span style="color:gray;background-color:yellow">植村まさ子</span>{add}'
        assert parse_table_page(_sub_page(cast_cell=cell)).rows[0].cast == ("植村まさ子",)
        bare = f'<a>試験花子</a>／<small><a href="https://seesaawiki.jp/w/sougouwiki/e/add?pagename={pagename}">?</a></small>'
        assert parse_table_page(_sub_page(cast_cell=bare)).rows[0].cast == (
            "試験花子",
            "桧山えつ子",
        )  # 没有显示名: 退回 pagename
        broken = (
            '<a>試験花子</a>／<small><a href="https://seesaawiki.jp/w/sougouwiki/e/add?pagename=%ff%fe">?</a></small>'
        )
        assert parse_table_page(_sub_page(cast_cell=broken)).rows[0].cast == ("試験花子",)  # 解码不了: 不要

    def test_text_outside_links_is_still_not_a_name(self) -> None:
        # 有链接时, 链接外的「2人目」「ほか計4名」之类注记照旧不当名字.
        cell = "<a>試験花子</a>／2人目／<a>試験二郎子</a>　ほか計4名"
        assert parse_table_page(_sub_page(cast_cell=cell)).rows[0].cast == ("試験花子", "試験二郎子")

    @pytest.mark.parametrize(
        "cell", ["[[]]", "?(杏さん)", "？ 計3名", "----", "－－", "&lt;別ページ&gt;", "＜別ページ＞"]
    )
    def test_unknown_cast_marks_are_not_names(self, cell: str) -> None:
        # 空的 wiki 链接写法、以「?」开头的「真名不明 (化名 / 人数)」、横线占位、「<別ページ>」指引都不是名字.
        assert parse_table_page(_sub_page(cast_cell=cell)).rows[0].cast == ()

    def test_ordered_mark(self) -> None:
        page = parse_table_page(_sub_page(number_cell="TSTA-123 ※出演順"))
        assert page.rows[0].number == "TSTA-123" and page.rows[0].ordered

    def test_range_links_follow_the_rowspan_prefix(self) -> None:
        page = parse_table_page(_label_page(index=True))
        assert [(r.prefix, r.low, r.high) for r in page.ranges] == [
            ("TSTA", 1, 200),
            ("TSTA", 201, 400),
            ("TSTB", 1, 200),
        ]
        assert page.index_url == INDEX_URL  # 去掉锚点
        assert pick_range(page.ranges, "TSTA-123").url == SUB_URL  # type: ignore[union-attr]
        assert pick_range(page.ranges, "TSTA-250").url == f"{SUB_URL}2"  # type: ignore[union-attr]
        assert pick_range(page.ranges, "TSTB-050").url == f"{SUB_URL}3"  # type: ignore[union-attr]
        assert pick_range(page.ranges, "TSTA-999") is None
        assert pick_range(page.ranges, "TSTC-001") is None


class TestSougouWikiFilmByLabel:
    @pytest.mark.asyncio
    async def test_label_page_then_range_page(self) -> None:
        crawler, requested = _sougou({_label_url(): _label_page(), SUB_URL: _sub_page()})
        meta = await crawler.fetch(_query(publisher=LABEL))
        assert meta is not None
        assert meta.number == "TSTA-123" and meta.title == "テスト作品の標題"
        assert meta.release == "2021-02-19"
        assert [(a.name, a.gender) for a in meta.actors] == [
            ("試験花子", ActorGender.UNKNOWN),
            ("試験二郎子", ActorGender.UNKNOWN),
        ]
        assert meta.source_url == SUB_URL
        # 页名按 EUC-JP 编码取页, 并告诉客户端按 EUC-JP 解码.
        assert [url for url, _ in requested] == [_label_url(), SUB_URL]
        assert all(kwargs["encoding"] == "euc_jis_2004" for _, kwargs in requested)
        assert "%a4" in _label_url().lower() or "%b" in _label_url().lower()

    @pytest.mark.asyncio
    async def test_question_mark_cast_gives_no_actors(self) -> None:
        crawler, _ = _sougou({_label_url(): _label_page(), SUB_URL: _sub_page(cast_cell="?")})
        meta = await crawler.fetch(_query(publisher=LABEL))
        assert meta is not None and meta.actors == []

    @pytest.mark.asyncio
    async def test_studio_is_the_fallback_page_name(self) -> None:
        studio = "テストメーカー"
        crawler, requested = _sougou(
            {_label_url(LABEL): _not_found(_label_url(LABEL)), _label_url(studio): _label_page(), SUB_URL: _sub_page()}
        )
        meta = await crawler.fetch(_query(publisher=LABEL, studio=studio))
        assert meta is not None
        assert [url for url, _ in requested] == [_label_url(LABEL), _label_url(studio), SUB_URL]

    @pytest.mark.asyncio
    async def test_at_most_three_requests(self) -> None:
        # 厂牌页没有号段表、只有总览页链接 -> 总览页 -> 号段子页 -> 第 4 次不会发.
        deeper = f"{SUB_URL}9"
        index = _label_page().replace("</div>", f'<a href="{deeper}">x</a></div>')
        pages = {
            _label_url(): _label_page(with_ranges=False, index=True),
            INDEX_URL: index,
            SUB_URL: _sub_page(number_cell="TSTA-999"),
        }
        crawler, requested = _sougou(pages)
        with pytest.raises(SourceError) as info:
            await crawler.fetch(_query(publisher=LABEL))
        assert info.value.reason is FailureReason.NOT_FOUND
        assert [u for u, _ in requested] == [_label_url(), INDEX_URL, SUB_URL, _search_url()]

    @pytest.mark.asyncio
    async def test_no_range_table_gives_up_without_guessing_page_names(self) -> None:
        crawler, requested = _sougou({_label_url(): _label_page(with_ranges=False)})
        with pytest.raises(SourceError):
            await crawler.fetch(_query(publisher=LABEL))
        assert [u for u, _ in requested] == [_label_url(), _search_url()]

    @pytest.mark.asyncio
    async def test_unencodable_label_is_skipped_without_a_request(self) -> None:
        crawler, requested = _sougou({})
        with pytest.raises(SourceError):
            await crawler.fetch(_query(publisher="😀"))
        assert [u for u, _ in requested] == [_search_url()]  # 厂牌页不请求, 只剩站内搜索

    @pytest.mark.asyncio
    async def test_label_and_range_pages_are_cached(self) -> None:
        crawler, requested = _sougou({_label_url(): _label_page(), SUB_URL: _sub_page()})
        await crawler.fetch(_query(publisher=LABEL))
        again = await crawler.fetch(_query("TSTA-124", publisher=LABEL))
        assert again is not None and again.title == "別の作品"
        assert len(requested) == 2  # 第二部全走缓存

    @pytest.mark.asyncio
    async def test_page_row_number_must_match(self) -> None:
        crawler, _ = _sougou({_label_url(): _label_page(), SUB_URL: _sub_page(number_cell="TSTA-122")})
        with pytest.raises(SourceError):
            await crawler.fetch(_query(publisher=LABEL))


class TestSougouWikiFilmByActor:
    @pytest.mark.asyncio
    async def test_actor_page_listing_the_number_is_a_hit(self) -> None:
        url = _label_url("試験花子")
        crawler, requested = _sougou({url: _actor_page()})
        meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert meta is not None
        assert meta.title == "テスト作品の標題" and meta.release == "2021-02-19"
        assert [a.name for a in meta.actors] == ["試験花子", "試験二郎子"]
        assert meta.source_url == url
        assert len(requested) == 1

    @pytest.mark.asyncio
    async def test_entry_without_a_cast_line_is_not_a_cast_list(self) -> None:
        """条目没写「出演者」: 只说明她的页面列了这部片, 页面主人不能当整份名单."""
        url = _label_url("試験花子")
        crawler, _ = _sougou({url: _actor_page(entries="2021/02/19 TSTA-123<br />テスト作品の標題<br />")})
        meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert meta is not None and meta.title == "テスト作品の標題"
        assert meta.actors == []

    @pytest.mark.asyncio
    async def test_actor_page_without_a_cast_line_goes_on_to_the_label_page(self) -> None:
        url = _label_url("試験花子")
        page = _actor_page(entries="2021/02/19 TSTA-123<br />テスト作品の標題<br />")
        crawler, requested = _sougou({url: page, _label_url(): _label_page(), SUB_URL: _sub_page()})
        meta = await crawler.fetch(_query(actors=[_female("試験花子")], publisher=LABEL))
        assert meta is not None and meta.source_url == SUB_URL
        assert [a.name for a in meta.actors] == ["試験花子", "試験二郎子"]
        assert [u for u, _ in requested] == [url, _label_url(), SUB_URL]

    @pytest.mark.asyncio
    async def test_series_page_is_tried_after_the_label_pages(self) -> None:
        url, series = _label_url("試験花子"), "テストシリーズ"
        page = _actor_page(entries="2019/05/05 TSTA-050<br />別<br />")
        pages = {url: page, _label_url(): _not_found(_label_url()), _label_url(series): _sub_page()}
        crawler, requested = _sougou(pages)
        meta = await crawler.fetch(_query(actors=[_female("試験花子")], publisher=LABEL, series=series))
        assert meta is not None and meta.source_url == _label_url(series)
        assert [a.name for a in meta.actors] == ["試験花子", "試験二郎子"]
        assert [u for u, _ in requested] == [url, _label_url(), _label_url(series)]

    @pytest.mark.asyncio
    async def test_actor_page_hit_is_kept_when_no_table_lists_the_film(self) -> None:
        url = _label_url("試験花子")
        page = _actor_page(entries="2021/02/19 TSTA-123<br />テスト作品の標題<br />")
        crawler, _ = _sougou({url: page, _label_url(): _not_found(_label_url())})
        meta = await crawler.fetch(_query(actors=[_female("試験花子")], publisher=LABEL))
        assert meta is not None and meta.source_url == url and meta.actors == []

    @pytest.mark.asyncio
    async def test_redirect_page_is_followed_once(self) -> None:
        old, new = _label_url("旧名"), _label_url("試験花子")
        crawler, requested = _sougou({old: _redirect_page("試験花子"), new: _actor_page(names="試験花子／旧名")})
        meta = await crawler.fetch(_query(actors=[_female("旧名")]))
        assert meta is not None and meta.source_url == new
        assert [u for u, _ in requested] == [old, new]

    @pytest.mark.asyncio
    async def test_double_redirect_is_not_followed(self) -> None:
        a, b = _label_url("旧名"), _label_url("中間名")
        crawler, requested = _sougou({a: _redirect_page("中間名"), b: _redirect_page("試験花子")})
        with pytest.raises(SourceError):
            await crawler.fetch(_query(actors=[_female("旧名")]))
        assert len(requested) == 2

    @pytest.mark.asyncio
    async def test_same_name_page_without_the_number_is_not_used(self) -> None:
        # 同名的另一个人: 演员页存在、名字一致, 但作品列表里没有本次番号 -> 不采用页上任何信息.
        url = _label_url("試験花子")
        crawler, _ = _sougou({url: _actor_page(entries="2019/05/05 TSTA-050<br />別人の作品<br />")})
        with pytest.raises(SourceError) as info:
            await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert info.value.reason is FailureReason.NOT_FOUND

    @pytest.mark.asyncio
    async def test_page_title_must_carry_the_actor_name(self) -> None:
        url = _label_url("試験花子")
        crawler, _ = _sougou({url: _actor_page(names="全然違う人")})
        with pytest.raises(SourceError):
            await crawler.fetch(_query(actors=[_female("試験花子")]))

    @pytest.mark.asyncio
    async def test_second_actor_is_tried_when_the_first_page_does_not_list_the_number(self) -> None:
        first, second = _label_url("甲子"), _label_url("試験花子")
        crawler, requested = _sougou(
            {first: _actor_page(names="甲子", entries="2019/05/05 TSTA-050<br />別<br />"), second: _actor_page()}
        )
        meta = await crawler.fetch(_query(actors=[_female("甲子"), _female("試験花子")]))
        assert meta is not None and meta.source_url == second
        assert len(requested) == 2

    @pytest.mark.asyncio
    async def test_male_only_reference_uses_the_label_path(self) -> None:
        crawler, requested = _sougou({_label_url(): _label_page(), SUB_URL: _sub_page()})
        male = FilmActor(name="男優甲", gender=ActorGender.MALE)
        meta = await crawler.fetch(_query(actors=[male], publisher=LABEL))
        assert meta is not None
        assert _label_url("男優甲") not in [u for u, _ in requested]

    def test_actor_source_and_film_source_share_the_host_gate(self) -> None:
        client = HttpClient(web=AsyncMock())
        film = host_gate.gate_for(client, host_gate.SEESAAWIKI_HOST)
        assert host_gate.gate_for(client, sougouwiki_film.HOST) is film
        assert SougouWikiActorCrawler(client) is not None  # 演员来源与作品来源取的是同一个主机键


PAGE = f"{BASE_SOUGOU}/w/sougouwiki/d/%a5%da%a1%bc%a5%b8"


class TestSougouWikiFilmBySearch:
    """不知道演员时的站内搜索 (用户 2026-12-24 定)."""

    @pytest.mark.asyncio
    async def test_searches_when_no_actor_is_known(self) -> None:
        crawler, requested = _sougou({_search_url(): _hits((PAGE, "2021/02/19 TSTA-123 テスト")), PAGE: _sub_page()})
        meta = await crawler.fetch(_query())
        assert meta is not None and meta.source_url == PAGE
        assert [a.name for a in meta.actors] == ["試験花子", "試験二郎子"]
        assert [u for u, _ in requested] == [_search_url(), PAGE]

    @pytest.mark.asyncio
    async def test_known_actor_never_searches(self) -> None:
        url = _label_url("試験花子")
        crawler, requested = _sougou({url: _not_found(url)})
        with pytest.raises(SourceError):
            await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert [u for u, _ in requested] == [url]

    @pytest.mark.asyncio
    async def test_label_page_with_cast_never_searches(self) -> None:
        crawler, requested = _sougou({_label_url(): _label_page(), SUB_URL: _sub_page()})
        assert await crawler.fetch(_query(publisher=LABEL)) is not None
        assert _search_url() not in [u for u, _ in requested]

    @pytest.mark.asyncio
    async def test_text_match_of_another_number_is_not_a_hit(self) -> None:
        # 站内搜索按文字匹配 (搜 JAN-005 会带出 bejan005): 摘要里直接写着本番号的页面先开, 页面条目的番号相同才算命中.
        longer, wider = f"{PAGE}1", f"{PAGE}2"
        crawler, requested = _sougou(
            {
                _search_url(): _hits((longer, "雑誌 betsta123 掲載"), (wider, "TSTA-1234"), (PAGE, "tsta00123")),
                PAGE: _sub_page(number_cell="TSTA-125"),
                longer: _sub_page(number_cell="BETSTA-123"),
                wider: _sub_page(number_cell="TSTA-1234"),
            }
        )
        with pytest.raises(SourceError) as info:
            await crawler.fetch(_query())
        assert info.value.reason is FailureReason.NOT_FOUND
        assert [u for u, _ in requested] == [_search_url(), PAGE, longer, wider]

    @pytest.mark.asyncio
    async def test_page_without_cast_is_passed_over_for_one_that_has_it(self) -> None:
        first = f"{PAGE}1"
        crawler, _ = _sougou(
            {
                _search_url(): _hits((first, "TSTA-123"), (PAGE, "TSTA-123")),
                first: _sub_page(cast_cell="----"),
                PAGE: _sub_page(),
            }
        )
        meta = await crawler.fetch(_query())
        assert meta is not None and meta.source_url == PAGE and len(meta.actors) == 2

    @pytest.mark.asyncio
    async def test_row_without_cast_still_gives_title_and_date(self) -> None:
        crawler, _ = _sougou({_search_url(): _hits((PAGE, "TSTA-123")), PAGE: _sub_page(cast_cell="?")})
        meta = await crawler.fetch(_query())
        assert meta is not None and meta.actors == [] and meta.release == "2021-02-19" and meta.source_url == PAGE

    @pytest.mark.asyncio
    async def test_label_row_is_kept_when_the_search_adds_no_cast(self) -> None:
        crawler, _ = _sougou(
            {
                _label_url(): _label_page(),
                SUB_URL: _sub_page(cast_cell="?"),
                _search_url(): _hits((PAGE, "TSTA-123")),
                PAGE: _sub_page(cast_cell="?"),
            }
        )
        meta = await crawler.fetch(_query(publisher=LABEL))
        assert meta is not None and meta.source_url == SUB_URL

    @pytest.mark.parametrize(
        ("subtitle", "title"),
        [
            ("II セカンド<br>宣伝の文句！", "試験(秘)クラブ II セカンド"),
            ("<a>番外編</a> 競馬場<br/>宣伝", "試験(秘)クラブ 番外編 競馬場"),
            ("試験（秘）クラブ 3", "試験（秘）クラブ 3"),
            ("", "試験(秘)クラブ"),
        ],
    )
    def test_series_page_title_is_page_name_and_first_line(self, subtitle: str, title: str) -> None:
        (row,) = parse_table_page(_series_page(subtitle=subtitle)).rows
        assert row.title == title and row.series == "試験(秘)クラブ" and row.cast == ("試験花子", "試験二郎子")

    def test_title_column_wins_over_the_page_name(self) -> None:
        page = _sub_page().replace("<html>", "<html><head><title>試験 1 - 素人系総合 wiki</title></head>")
        assert next((r.title, r.series) for r in parse_table_page(page).rows) == ("テスト作品の標題", "")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via_label", [True, False])
    async def test_cast_on_a_series_page_takes_title_and_date_from_the_label_table(self, via_label: bool) -> None:
        # 作品表那一行的出演栏写「<別ページ>」; 系列页把发售日抄成了前一部的 (SDMS-723).
        listed = _sub_page(cast_cell="&lt;別ページ&gt;").replace(
            "テスト作品の標題 試験花子 試験二郎子", "試験(秘)クラブⅡ セカンド"
        )
        pages = {SUB_URL: listed, PAGE: _series_page()}
        if via_label:
            pages |= {_label_url(): _label_page(), _search_url(): _hits((PAGE, "TSTA-123"))}
        else:
            pages |= {_search_url(): _hits((SUB_URL, "TSTA-123"), (PAGE, "TSTA-123"))}
        crawler, _ = _sougou(pages)
        meta = await crawler.fetch(_query(publisher=LABEL) if via_label else _query())
        assert meta is not None and meta.source_url == PAGE and len(meta.actors) == 2
        assert (meta.title, meta.release, meta.release_physical) == (
            "試験(秘)クラブⅡ セカンド",
            "2021-02-19",
            "2021-02-19",
        )

    @pytest.mark.asyncio
    async def test_series_from_the_reference_takes_title_and_date_from_the_label_table(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 参照里有系列名时直接查系列页 (不走站内搜索), 同样要套作品表那一行, 两页原文都留 (SDMS-723).
        series = "試験(秘)クラブ"
        listed = _sub_page(cast_cell="&lt;別ページ&gt;").replace(
            "テスト作品の標題 試験花子 試験二郎子", "試験(秘)クラブⅡ セカンド"
        )
        url = _label_url(series)
        crawler, _ = _sougou({_label_url(): _label_page(), SUB_URL: listed, url: _series_page()})
        fetch_html = crawler.client.get_html

        async def recording(target: str, **kwargs: Any) -> str:  # 假网络不记原文, 这里代记
            text = await fetch_html(target, **kwargs)
            record_source_page(
                method="GET", url=target, body=text.encode(), content_type="text/html", origin_kind="reuse"
            )
            return text

        monkeypatch.setattr(crawler.client, "get_html", recording)
        with collect_details() as collector:
            meta = await crawler.fetch(_query(publisher=LABEL, series=series))
        assert meta is not None and meta.source_url == url and len(meta.actors) == 2
        assert (meta.title, meta.release) == ("試験(秘)クラブⅡ セカンド", "2021-02-19")
        assert sorted(p.url for p in collector.pages) == sorted([SUB_URL, url])

    @pytest.mark.asyncio
    async def test_series_page_keeps_its_own_values_when_the_listed_title_differs(self) -> None:
        listed = _sub_page(cast_cell="?")  # 标题是「テスト作品の標題」, 不含系列名
        crawler, _ = _sougou(
            {_search_url(): _hits((SUB_URL, "TSTA-123"), (PAGE, "")), SUB_URL: listed, PAGE: _series_page()}
        )
        meta = await crawler.fetch(_query())
        assert meta is not None and (meta.title, meta.release) == ("試験(秘)クラブ II セカンド", "2020-11-20")

    @pytest.mark.asyncio
    async def test_page_owner_is_not_taken_when_the_entry_names_nobody(self) -> None:
        # 演员页的条目没写「出演者」: 不拿页面主人充数.
        page = _actor_page(entries="2021/02/19 TSTA-123<br />テスト作品の標題<br />")
        crawler, _ = _sougou({_search_url(): _hits((PAGE, "TSTA-123")), PAGE: page})
        with pytest.raises(SourceError):
            await crawler.fetch(_query())

    @pytest.mark.asyncio
    async def test_actor_page_entry_with_cast_is_a_hit(self) -> None:
        crawler, _ = _sougou({_search_url(): _hits((PAGE, "TSTA-123")), PAGE: _actor_page()})
        meta = await crawler.fetch(_query())
        assert meta is not None and [a.name for a in meta.actors] == ["試験花子", "試験二郎子"]

    @pytest.mark.asyncio
    async def test_at_most_five_result_pages(self) -> None:
        found = [(f"{PAGE}{n}", "TSTA-123") for n in range(8)]
        pages = {url: _sub_page(number_cell="TSTA-999") for url, _ in found}
        crawler, requested = _sougou({_search_url(): _hits(*found), **pages})
        with pytest.raises(SourceError):
            await crawler.fetch(_query())
        assert len(requested) == sougouwiki_film.SEARCH_REQUESTS == 6


# ---------------------------------------------------------------------------------------------------------------------
# みんなのAV (作品页)
# ---------------------------------------------------------------------------------------------------------------------

MN = "https://www.minnano-av.com"
SEARCH = f"{MN}/search_result.php?search_scope=actress&search_word=%E8%A9%A6%E9%A8%93%E8%8A%B1%E5%AD%90&search=Go"


def _cid_card(href: str, cid: str, title: str) -> str:
    link = f"https://al.dmm.co.jp/?lurl=https%3A%2F%2Fwww.dmm.co.jp%2Fdigital%2Fvideoa%2F-%2Fdetail%2F%3D%2Fcid%3D{cid}%2F&af_id=x"
    return (
        f'<div class="video-item"><div class="video-jacket"><a href="{href}"><img src="x.jpg"/></a>'
        f'<a href="{link}" class="single-affiliate-link">FANZAで見る</a></div>'
        f'<div class="video-info"><h4 class="video-title"><a href="{href}">{title}</a></h4></div></div>'
    )


def _actress_page(
    *, listed: tuple[tuple[str, str, str], ...] = (("av100.html", "tsta00123", "テスト作品の標題"),)
) -> str:
    cards = "".join(_cid_card(*item) for item in listed)
    rows = "".join(
        f'<tr><td class="jacket"><a href="{href}"></a></td><td><h3 class="ttl"><a href="{href}">{title}</a></h3>'
        '<p class="cast"><a href="actress1.html">試験花子</a> , <a href="actress2.html">試験二郎子</a></p>'
        '<p class="cast">テストメーカー / テストレーベル</p></td><td align="center">2021/02/19</td><td>30歳</td></tr>'
        for href, _, title in listed
    )
    return (
        '<html><body><div class="act-profile"><h2>試験花子</h2></div>'
        f'<div class="recommended-videos"><section>{cards}</section></div>'
        f'<table class="tbllist av"><tr><th></th><th>作品タイトル</th><th>発売日</th><th>年齢</th></tr>{rows}</table></body></html>'
    )


def _search_page(*hrefs: tuple[str, str]) -> str:
    rows = "".join(f'<tr><td><h2 class="ttl"><a href="{href}">{name}</a></h2></td></tr>' for href, name in hrefs)
    return f'<html><body><table class="tbllist actress">{rows}</table></body></html>'


def _work_page(number: str = "TSTA-123") -> str:
    return (
        '<html><body><p class="wiki">テスト作品の紹介文。品番TSTA-123で楽しむ。</p>'
        '<table class="prof-table"><tr><td>作品名</td><td><h2>テスト作品の標題</h2></td></tr>'
        f'<tr><td>品番</td><td><span class="product-code-copy"> {number} <span>📋</span></span> '
        '<span class="copy-feedback">Copied!</span></td></tr>'
        "<tr><td>発売日</td><td>2021年02月 19日</td></tr>"
        '<tr><td>メーカー/レーベル</td><td><a href="/av_list.php?maker=x">テストメーカー</a> / '
        '<a href="/av_list.php?label=y">テストレーベル</a></td></tr>'
        "<tr><td>収録時間</td><td>150分</td></tr>"
        '<tr><td>監督</td><td><a href="d.html">監督太郎</a></td></tr>'
        "<tr><td>出演者</td><td><a href=../actress1.html>試験花子</a> , <a href=../actress2.html>試験二郎子</a> , "
        "<a href=../actor9.html>男優甲</a></td></tr></table></body></html>"
    )


def _minnano(pages: Mapping[str, str | RequestError]) -> tuple[MinnanoFilmCrawler, list[tuple[str, dict]]]:
    web, requested = _web(pages)
    return MinnanoFilmCrawler(HttpClient(web=web)), requested


def _urls(requested: list[tuple[str, dict]]) -> list[str]:
    return [url for url, _ in requested]


class TestMinnanoFilm:
    def test_profile_uses_the_standard_client_policy(self) -> None:
        profile = MinnanoFilmCrawler.profile()
        assert profile.name == SiteName.MINNANO_FILM == "minnano_film"
        assert SourceTrait.RESCUE in profile.traits
        assert profile.needs_browser is False

    @pytest.mark.asyncio
    async def test_factory_builds_it_with_the_standard_client(self) -> None:
        # 不另写熔断: 工厂照常给 auto 抓取方式的客户端 (遇盾升级到已有浏览器后端), 不预置「必须过盾」.
        factory = CrawlerFactory(HttpClient(web=AsyncMock()))
        crawler = await factory.get(SiteName.MINNANO_FILM)
        assert isinstance(crawler, MinnanoFilmCrawler)
        assert crawler.client._needs_browser is False
        assert crawler.client._policy.mode.value == "auto"

    def test_parse_actress_page_lists_cids(self) -> None:
        works = parse_actress_page(
            _actress_page(listed=(("av100.html", "tsta00123", "甲"), ("av101.html", "tsta00124", "乙")))
        )
        assert [w.href for w in works] == ["av100.html", "av101.html"]
        assert works[0].numbers == frozenset({"TSTA-123"})
        assert (
            works[0].release == "2021-02-19"
            and works[0].maker == "テストメーカー"
            and works[0].label == "テストレーベル"
        )
        assert works[0].cast == ("試験花子", "試験二郎子")
        assert find_listed(works, "TSTA-124") is works[1]
        assert find_listed(works, "TSTA-125") is None

    def test_parse_work_page(self) -> None:
        meta = parse_minnano_work(_work_page(), f"{MN}/av100.html")
        assert meta is not None
        assert meta.number == "TSTA-123" and meta.title == "テスト作品の標題"
        assert meta.release == "2021-02-19"
        assert meta.studio == "テストメーカー" and meta.publisher == "テストレーベル"
        assert meta.runtime == 150 and meta.directors == ["監督太郎"]
        assert [(a.name, a.gender) for a in meta.actors] == [
            ("試験花子", ActorGender.UNKNOWN),
            ("試験二郎子", ActorGender.UNKNOWN),
        ]  # 男優页 (actor<数字>.html) 的链接丢掉, 只留 actress<数字>.html
        assert meta.plot == "テスト作品の紹介文。"  # 站点自动生成的结尾句去掉

    @pytest.mark.asyncio
    async def test_search_actress_page_work_page(self) -> None:
        pages = {
            SEARCH: _search_page(("actress1.html", "試験花子")),
            f"{MN}/actress1.html": _actress_page(),
            f"{MN}/av100.html": _work_page(),
        }
        crawler, requested = _minnano(pages)
        meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert meta is not None and meta.runtime == 150
        assert meta.source_url == f"{MN}/av100.html"
        assert _urls(requested) == [SEARCH, f"{MN}/actress1.html", f"{MN}/av100.html"]

    @pytest.mark.asyncio
    async def test_same_name_page_that_does_not_list_the_number_is_not_used(self) -> None:
        pages = {
            SEARCH: _search_page(("actress1.html", "試験花子")),
            f"{MN}/actress1.html": _actress_page(listed=(("av101.html", "tsta00999", "別の作品"),)),
        }
        crawler, requested = _minnano(pages)
        with pytest.raises(SourceError) as info:
            await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert info.value.reason is FailureReason.NOT_FOUND
        assert f"{MN}/av101.html" not in _urls(requested)

    @pytest.mark.asyncio
    async def test_two_same_name_candidates_only_the_one_listing_the_number_counts(self) -> None:
        pages = {
            SEARCH: _search_page(("actress1.html", "試験花子"), ("actress2.html", "試験花子")),
            f"{MN}/actress1.html": _actress_page(listed=(("av101.html", "tsta00999", "別人の作品"),)),
            f"{MN}/actress2.html": _actress_page(),
            f"{MN}/av100.html": _work_page(),
        }
        crawler, requested = _minnano(pages)
        meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert meta is not None and meta.source_url == f"{MN}/av100.html"
        assert f"{MN}/av101.html" not in _urls(requested)

    @pytest.mark.asyncio
    async def test_budget_exhausted_uses_the_listing_row(self) -> None:
        # 搜索 + 两个同名候选页 = 3 次请求: 第二页列出了番号, 但没有额度取作品页, 用女优页上的列表信息 (已由外链品番核对).
        pages = {
            SEARCH: _search_page(("actress1.html", "試験花子"), ("actress2.html", "試験花子")),
            f"{MN}/actress1.html": _actress_page(listed=(("av101.html", "tsta00999", "別人の作品"),)),
            f"{MN}/actress2.html": _actress_page(),
        }
        crawler, requested = _minnano(pages)
        meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert meta is not None and meta.title == "テスト作品の標題" and meta.release == "2021-02-19"
        assert len(requested) == 3

    @pytest.mark.asyncio
    async def test_work_page_number_is_checked_again(self) -> None:
        pages = {
            SEARCH: _search_page(("actress1.html", "試験花子")),
            f"{MN}/actress1.html": _actress_page(),
            f"{MN}/av100.html": _work_page(number="TSTA-999"),
        }
        crawler, _ = _minnano(pages)
        with pytest.raises(SourceError):
            await crawler.fetch(_query(actors=[_female("試験花子")]))

    @pytest.mark.asyncio
    async def test_exact_hit_search_that_redirects_to_the_actress_page(self) -> None:
        direct = _actress_page().replace(
            "<body>", f'<head><link rel="canonical" href="{MN}/actress1.html"/></head><body>'
        )
        pages = {SEARCH: direct, f"{MN}/av100.html": _work_page()}
        crawler, requested = _minnano(pages)
        meta = await crawler.fetch(_query(actors=[_female("試験花子")]))
        assert meta is not None
        assert _urls(requested) == [SEARCH, f"{MN}/av100.html"]

    def test_only_requested_with_actor_names(self) -> None:
        crawler = MinnanoFilmCrawler(HttpClient(web=AsyncMock()))
        assert crawler.accepts(_query(actors=[_female("試験花子")]))
        assert not crawler.accepts(_query())
        assert not crawler.accepts(SearchQuery(NUMBER))  # 没有参照
        assert not crawler.accepts(_query(actors=[_female("試験花子")], content_type=ContentType.UNCENSORED))

    @pytest.mark.asyncio
    async def test_challenge_failures_are_not_swallowed(self) -> None:
        # 遇盾 / 限流等「没问成」的失败照原样抛给引擎 (记成失败站), 不当作「查无此片」.
        boom = RequestError(SEARCH, RequestFailure(kind=FailureKind.HTTP_STATUS, message="403", status=403))
        crawler, _ = _minnano({SEARCH: boom})
        with pytest.raises(RequestError):
            await crawler.fetch(_query(actors=[_female("試験花子")]))


# ---------------------------------------------------------------------------------------------------------------------
# 主机门
# ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_host_gate_spaces_requests_of_one_host_across_users(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    client = HttpClient(web=AsyncMock())
    stamps: list[float] = []

    async def call() -> None:
        stamps.append(time.monotonic())

    await host_gate.paced(client, "h.example", 0.05, call)
    await host_gate.paced(client, "h.example", 0.05, call)
    await host_gate.paced(client, "other.example", 0.05, call)
    assert stamps[1] - stamps[0] >= 0.045
    assert stamps[2] - stamps[1] < 0.045  # 另一个主机不排队


def test_site_defaults() -> None:
    config = SiteConfig()
    assert config.use_proxy is True or config.use_proxy is False  # 默认值存在即可; 下面看站点默认覆盖
    from amane.config.manager import _SITE_CONFIG_DEFAULTS

    assert _SITE_CONFIG_DEFAULTS[SiteName.AVWIKI] == {"use_proxy": False, "rate_limit": 0.2}
    assert _SITE_CONFIG_DEFAULTS[SiteName.SOUGOUWIKI_FILM] == {"use_proxy": False, "rate_limit": 0.2}
    assert _SITE_CONFIG_DEFAULTS[SiteName.MINNANO_FILM]["rate_limit"] == pytest.approx(1 / 6)


def test_minnano_searches_only_with_non_male_names() -> None:
    male = FilmActor(name="男優甲", gender=ActorGender.MALE)
    crawler = MinnanoFilmCrawler(HttpClient(web=AsyncMock()))
    assert crawler._names(_query(actors=[male, _female("試験花子")])) == ["試験花子"]
    assert not crawler.accepts(_query(actors=[male]))


@pytest.mark.asyncio
async def test_slot_paced_host_spaces_starts_overlaps_responses_and_caps_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按发出时刻限速的主机: 发出相隔 interval、不等上一个响应、同时在途不超过上限; 其它主机仍串行."""
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    monkeypatch.setattr(host_gate, "SLOT_PACED_HOSTS", {"slot.example": 0.05})
    monkeypatch.setattr(host_gate, "SLOT_MAX_IN_FLIGHT", 2)
    client = HttpClient(web=AsyncMock())
    begun: dict[str, list[float]] = {"slot.example": [], "serial.example": []}
    running = 0
    peak = 0

    def slow(host: str):
        async def call() -> None:
            nonlocal running, peak
            begun[host].append(time.monotonic())
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.3)
            running -= 1

        return call

    await asyncio.gather(*(host_gate.paced(client, "slot.example", 3.0, slow("slot.example")) for _ in range(4)))
    await asyncio.gather(*(host_gate.paced(client, "serial.example", 0.05, slow("serial.example")) for _ in range(2)))
    starts = begun["slot.example"]
    assert all(b - a >= 0.045 for a, b in itertools.pairwise(starts))  # 用的是主机表里的间隔, 不是调用方传的 3 秒
    assert starts[1] - starts[0] < 0.2  # 不等上一个响应 (0.3 秒)
    assert peak == 2  # 在途上限: 4 个请求最多同时 2 个
    assert starts[2] - starts[0] >= 0.29  # 第 3 个要等前面有一个结束
    assert begun["serial.example"][1] - begun["serial.example"][0] >= 0.3  # 串行: 等上一个结束再加间隔


def test_seesaawiki_is_slot_paced_with_one_in_flight() -> None:
    assert host_gate.SLOT_PACED_HOSTS == {host_gate.SEESAAWIKI_HOST: 5.0}
    assert host_gate.SLOT_MAX_IN_FLIGHT == 1


@pytest.mark.asyncio
async def test_slot_paced_host_cools_down_after_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """429: 门记冷却, 之后的请求不再发出, 直接以 rate_limited (cooldown) 失败; 其它主机不受影响."""
    from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError

    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
    monkeypatch.setattr(host_gate, "SLOT_PACED_HOSTS", {"slot.example": 0.0})
    client = HttpClient(web=AsyncMock())

    async def limited() -> None:
        raise RequestError(
            "https://slot.example/x", RequestFailure(FailureKind.HTTP_STATUS, "429", status=429, retry_after=30)
        )

    with pytest.raises(RequestError):
        await host_gate.paced(client, "slot.example", 3.0, limited)
    assert host_gate.gate_for(client, "slot.example").cooldown_remaining() > 25
    sent = AsyncMock(return_value="ok")
    with pytest.raises(SourceError) as exc_info:
        await host_gate.paced(client, "slot.example", 3.0, sent)
    assert exc_info.value.reason is FailureReason.RATE_LIMITED
    sent.assert_not_awaited()
    assert await host_gate.paced(client, "other.example", 0.0, AsyncMock(return_value="ok")) == "ok"
