"""avwiki_perfect 来源 (AV女優パーフェクトWiki, seesaawiki.jp/av_video/): 影片兜底来源 (按厂牌页查品番 → 出演者) 与演员资料来源 (演员页).

真实页面 (``fixtures/avwiki_perfect/*.html.gz``, EUC-JP 原样字节 gzip): 2026-12-15 在用户电脑上直连 (不走代理)、不带 cookie, 用 Python urllib 取
(桌面浏览器 UA, 每次请求间隔 5 秒以上, 只读). 对应地址 (``https://seesaawiki.jp/av_video/d/<页名>``, 页名按 EUC-JP 编码):
``シロウトTV`` (maker_siro) ``ナンパTV`` (maker_gana) ``マジ軟派、初撮。`` (series_gana, GANA 系列页) ``ARA`` (maker_ara)
``山田ゆり`` ``胡桃さくら`` (演员页) ``存在しない女優名ＸＹＺ`` (404). 网络一律用假客户端, 不联网.

站内检索 (``/av_video/search?keywords=``) 被该主机 robots.txt (``Disallow: /*search?``) 禁止, 本来源不用, 因此也没有检索结果夹具.
"""

from __future__ import annotations

import gzip
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from parsel import Selector

from amane.aggregate.models import AggregatedMetadata
from amane.crawlers import host_gate, registry
from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.sites import avwiki_perfect as actor_module
from amane.crawlers.actor.sites.avwiki_perfect import (
    AvWikiPerfectActorCrawler,
    film_number,
    parse_actor_page,
    parse_works,
)
from amane.crawlers.actor.sites.sougouwiki import SougouWikiActorCrawler
from amane.crawlers.http import HttpClient
from amane.crawlers.models import FilmActor, SearchQuery
from amane.crawlers.seesaawiki import ENCODING, encode_page_name
from amane.crawlers.site_roles import ACTOR_ONLY_SITES, FILM_METADATA_SITES
from amane.crawlers.sites import avwiki_perfect as film_module
from amane.crawlers.sites.avwiki_perfect import (
    LABEL_PAGES,
    AvWikiPerfectFilmCrawler,
    label_of,
    pick_work,
)
from amane.crawlers.sites.sougouwiki_film import SougouWikiFilmCrawler
from amane.enums import ActorGender, MetadataField, SiteName
from amane.net.errors import FailureKind, RequestError, RequestFailure
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceCapability, SourceTrait

FIXTURES = Path(__file__).parent / "fixtures" / "avwiki_perfect"
BASE = "https://seesaawiki.jp"


def _page(name: str) -> str:
    # 站点字节是 eucJP-ms, 严格按 euc_jis_2004 解码不报错.
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode(ENCODING)


def _url(name: str) -> str:
    encoded = encode_page_name(name)
    assert encoded is not None
    return f"{BASE}/av_video/d/{encoded}"


def _error(url: str, status: int) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status))


def _client(pages: Mapping[str, str | RequestError]) -> tuple[AsyncMock, list[str]]:
    """假客户端: 按地址给页面或抛错, 记下实际请求的地址."""
    requested: list[str] = []

    async def get_html(url: str, **_: object) -> str:
        requested.append(url)
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    client = AsyncMock(spec=HttpClient)
    client.get_html.side_effect = get_html
    return client, requested


def _film(pages: Mapping[str, str | RequestError]) -> tuple[AvWikiPerfectFilmCrawler, list[str]]:
    client, requested = _client(pages)
    return AvWikiPerfectFilmCrawler(client=client), requested


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    film_module.clear_cache()


# ---------------------------------------------------------------------------------------------------------------------
# 作品行解析 (真实页面)
# ---------------------------------------------------------------------------------------------------------------------


class TestParseWorks:
    def test_maker_page_rows_with_certain_cast(self) -> None:
        works = parse_works(Selector(text=_page("maker_siro")))
        assert len(works) == 400
        first = works[0]
        assert first.number == "SIRO-5728"
        assert first.cast == ("白石せいら",)
        assert first.date == "2026-08-22"
        assert first.title.startswith("高飛車そうな美女ほど")
        assert first.uncertain == 0

    def test_all_question_marks_row_has_no_cast(self) -> None:
        """黄底的链接「？？？」(指向页名「？？？」) = 完全不明: 不产出演员, 并计入不确定."""
        works = {w.number: w for w in parse_works(Selector(text=_page("maker_siro")))}
        unknown = works["SIRO-5697"]
        assert unknown.cast == () and unknown.uncertain == 1
        # 整页 44 行是这种写法, 其余 356 行都有确定的演员.
        rows = parse_works(Selector(text=_page("maker_siro")))
        assert sum(1 for w in rows if not w.cast) == 44
        assert sum(1 for w in rows if w.cast) == 356

    def test_tentative_name_with_trailing_question_mark_is_not_certain(self) -> None:
        """黄底灰字的名字后带站点的「页面不存在」标记「?」= 编辑者没有把握的推测名: 不产出."""
        works = {w.number: w for w in parse_works(Selector(text=_page("series_gana")))}
        guess = works["200GANA-3451"]
        assert guess.cast == () and guess.uncertain == 1

    def test_mixed_row_keeps_only_the_certain_names(self) -> None:
        """同一行里有确定也有不确定的名字: 只留确定的 (演员页里的多人作品行实测存在)."""
        works = parse_works(Selector(text=_page("actor_kurumi-sakura")))
        mixed = [w for w in works if w.uncertain and w.cast]
        assert mixed, "夹具里应有混合行"
        assert all("?" not in name and "？" not in name for w in mixed for name in w.cast)
        row = next(w for w in mixed if w.number == "BBSS00108")
        assert row.cast and row.uncertain >= 1

    def test_cast_is_the_set_of_linked_names_in_page_order(self) -> None:
        works = {w.number: w for w in parse_works(Selector(text=_page("actor_kurumi-sakura")))}
        assert works["MDBK00444"].cast == ("西元めいさ", "胡桃さくら", "北岡果林")


class TestUnsureRule:
    @pytest.mark.parametrize("name", ["？？？", "？", "???", "八神七々実?", "八神七々実？"])
    def test_marked_unsure(self, name: str) -> None:
        assert actor_module._is_unsure_text(name)

    @pytest.mark.parametrize("name", ["白石せいら", "都?あやめ", "Ａ"])
    def test_plain_or_inner_question_mark_is_a_name(self, name: str) -> None:
        # 名字中间的「?」是站点对编不出的异体字的替换 (页名 ``都?あやめ`` 实测), 不是不确定标记.
        assert not actor_module._is_unsure_text(name)

    def test_bare_text_without_link_is_not_a_name(self) -> None:
        """编辑者写坏的 ``[[…`` 标记 (整行是裸文字、没有链接) 不当名字."""
        assert actor_module._cast_of("[[那津乃ちなみ") == ([], 0)

    def test_highlighted_span_is_unsure_and_linked_name_is_certain(self) -> None:
        names, unsure = actor_module._cast_of(
            '<span style="color:gray;background-color:yellow">泡白さな</span><small><a href="/e/add?x">?</a></small> '
            '<a href="/d/a">清水優愛</a> <a href="/d/b">永瀬みゆう</a>'
        )
        assert names == ["清水優愛", "永瀬みゆう"] and unsure == 1


class TestNumberForms:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("261ARA-587", "261ARA-587"),
            ("SIRO-5728", "SIRO-5728"),
            ("mdbk00444", "MDBK-444"),
            ("h_1711nmdz00004", "NMDZ-004"),
            ("smgn100", "SMGN-100"),
        ],
    )
    def test_film_number(self, raw: str, expected: str) -> None:
        assert film_number(raw) == expected


# ---------------------------------------------------------------------------------------------------------------------
# 影片兜底来源
# ---------------------------------------------------------------------------------------------------------------------


class TestFilmProfile:
    def test_registered_as_rescue_source_for_actors_only(self) -> None:
        assert registry.get(SiteName.AVWIKI_PERFECT) is AvWikiPerfectFilmCrawler
        profile = AvWikiPerfectFilmCrawler.profile()
        assert profile.name == SiteName.AVWIKI_PERFECT == "avwiki_perfect"
        assert profile.base_url == BASE
        assert SourceTrait.RESCUE in profile.traits
        assert profile.rescue_fields == {MetadataField.ACTORS}

    def test_site_name_is_not_the_av_wiki_net_source(self) -> None:
        assert SiteName.AVWIKI_PERFECT != SiteName.AVWIKI

    def test_dual_role_site(self) -> None:
        assert SiteName.AVWIKI_PERFECT in FILM_METADATA_SITES
        assert SiteName.AVWIKI_PERFECT not in ACTOR_ONLY_SITES

    def test_accepts_only_known_label_pages_and_censored_or_amateur(self) -> None:
        crawler = AvWikiPerfectFilmCrawler(HttpClient(web=AsyncMock()))
        for number in ("SIRO-5728", "200GANA-3463", "GANA-3463", "ARA-423", "259LUXU-1892", "LUXU-1892"):
            assert crawler.accepts(SearchQuery(number)), number
            assert crawler.accepts(SearchQuery(number, content_type=ContentType.AMATEUR)), number
            assert crawler.accepts(SearchQuery(number, content_type=ContentType.CENSORED)), number
        assert not crawler.accepts(SearchQuery("SIRO-5728", content_type=ContentType.UNCENSORED))
        # 对应表里没有的前缀 (有码下架片、在售片) 不发请求.
        for number in ("RCTD-072", "NCAC-116", "YLWN-247", "SSIS-001", "not a number"):
            assert not crawler.accepts(SearchQuery(number)), number

    def test_label_table_is_consistent(self) -> None:
        assert label_of("200GANA-3463") == "GANA" and label_of("SIRO5728") == "SIRO" and label_of("???") is None
        assert all(label == label.upper() and pages for label, pages in LABEL_PAGES.items())
        # 同一前缀在 wiki 里的页面: 厂牌页在前.
        assert LABEL_PAGES["GANA"] == ("ナンパTV", "マジ軟派、初撮。")


class TestFilmFetch:
    @pytest.mark.asyncio
    async def test_hit_on_maker_page_returns_certain_cast_and_identity_fields(self) -> None:
        url = _url("シロウトTV")
        crawler, requested = _film({url: _page("maker_siro")})
        meta = await crawler.fetch(SearchQuery("SIRO-5728"))
        assert meta is not None
        assert meta.number == "SIRO-5728"
        assert [a.name for a in meta.actors] == ["白石せいら"]
        assert all(a.gender is ActorGender.UNKNOWN for a in meta.actors)
        assert meta.release == meta.release_digital == "2026-08-22"
        assert meta.title is not None and meta.title.startswith("高飛車そうな美女ほど")
        assert meta.source_url == url
        assert requested == [url]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", ["SIRO-5728", "SIRO5728", "siro-5728", "siro5728"])
    async def test_number_with_or_without_dash(self, query: str) -> None:
        crawler, _ = _film({_url("シロウトTV"): _page("maker_siro")})
        meta = await crawler.fetch(SearchQuery(query))
        assert meta is not None and meta.number == "SIRO-5728"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("query", ["200GANA-3463", "GANA-3463", "GANA3463", "200gana3463"])
    async def test_number_with_or_without_leading_digits(self, query: str) -> None:
        """MGS 全码 (``200GANA-3463``) 与省略数字段的写法都能命中, 站内写全码."""
        crawler, _ = _film({_url("ナンパTV"): _page("maker_gana")})
        meta = await crawler.fetch(SearchQuery(query))
        assert meta is not None and meta.number == "200GANA-3463"
        assert [a.name for a in meta.actors] == ["松本あすか"]

    @pytest.mark.asyncio
    async def test_different_leading_digits_are_a_different_work(self) -> None:
        crawler, _ = _film({_url("ナンパTV"): _page("maker_gana"), _url("マジ軟派、初撮。"): _page("series_gana")})
        assert await crawler.fetch(SearchQuery("100GANA-3463")) is None

    @pytest.mark.asyncio
    async def test_unsure_cast_is_not_a_hit(self) -> None:
        """「？？？」: 页面上有这部片但演员不明 → 当没有演员 (None), 不当确定值."""
        crawler, requested = _film({_url("シロウトTV"): _page("maker_siro")})
        assert await crawler.fetch(SearchQuery("SIRO-5697")) is None
        assert requested == [_url("シロウトTV")]  # 单页厂牌: 只请求一次

    @pytest.mark.asyncio
    async def test_tentative_name_with_marker_is_not_a_hit(self) -> None:
        pages = {_url("ナンパTV"): _page("maker_gana"), _url("マジ軟派、初撮。"): _page("series_gana")}
        crawler, _ = _film(pages)
        assert await crawler.fetch(SearchQuery("200GANA-3451")) is None

    @pytest.mark.asyncio
    async def test_falls_back_to_the_series_page(self) -> None:
        """厂牌页只列约 400 部; 不在其中的作品要看系列页 (范围不同, 实测 200GANA-3457 只在系列页里)."""
        maker, series = _url("ナンパTV"), _url("マジ軟派、初撮。")
        crawler, requested = _film({maker: _page("maker_gana"), series: _page("series_gana")})
        meta = await crawler.fetch(SearchQuery("GANA-3457"))
        assert meta is not None and meta.number == "200GANA-3457" and meta.source_url == series
        assert [a.name for a in meta.actors] == ["佐々倉ひより"]
        assert requested == [maker, series]

    @pytest.mark.asyncio
    async def test_work_not_on_any_page_is_none(self) -> None:
        maker, series = _url("ナンパTV"), _url("マジ軟派、初撮。")
        crawler, requested = _film({maker: _page("maker_gana"), series: _page("series_gana")})
        assert await crawler.fetch(SearchQuery("GANA-1234")) is None
        assert requested == [maker, series]  # 额度 2 次用完, 不再多发

    @pytest.mark.asyncio
    async def test_unknown_prefix_sends_no_request(self) -> None:
        crawler, requested = _film({})
        assert await crawler.fetch(SearchQuery("RCTD-072")) is None
        assert requested == []

    @pytest.mark.asyncio
    async def test_parsed_pages_are_cached(self) -> None:
        url = _url("シロウトTV")
        crawler, requested = _film({url: _page("maker_siro")})
        await crawler.fetch(SearchQuery("SIRO-5728"))
        await crawler.fetch(SearchQuery("SIRO-5721"))
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_page_404_is_none(self) -> None:
        url = _url("シロウトTV")
        crawler, _ = _film({url: _error(url, 404)})
        assert await crawler.fetch(SearchQuery("SIRO-5728")) is None

    @pytest.mark.asyncio
    async def test_server_error_is_not_swallowed(self) -> None:
        url = _url("シロウトTV")
        crawler, _ = _film({url: _error(url, 503)})
        with pytest.raises(RequestError):
            await crawler.fetch(SearchQuery("SIRO-5728"))

    @pytest.mark.asyncio
    async def test_reference_is_irrelevant_to_lookup(self) -> None:
        """参照 (partial_result) 不改变查找; 身份核对由引擎的兜底判定做."""
        crawler, _ = _film({_url("シロウトTV"): _page("maker_siro")})
        partial = AggregatedMetadata(number="SIRO-5728", release="2026-08-22")
        meta = await crawler.fetch(SearchQuery("SIRO-5728", partial_result=partial))
        assert meta is not None and meta.number == "SIRO-5728"


def _ref(number: str, *names: str, male: tuple[str, ...] = ()) -> SearchQuery:
    actors = [FilmActor(name=n, gender=ActorGender.FEMALE) for n in names]
    actors += [FilmActor(name=n, gender=ActorGender.MALE) for n in male]
    return SearchQuery(number, partial_result=AggregatedMetadata(number=number, actors=actors))


class TestFetchViaActorPage:
    """有参照演员时走演员页 (``/d/<演员名>``, robots 允许): 页内作品表列出本番号才算命中, 产出这一行的全体确定出演者."""

    @pytest.mark.asyncio
    async def test_censored_work_hit_gives_all_certain_cast(self) -> None:
        url = _url("胡桃さくら")
        crawler, requested = _film({url: _page("actor_kurumi-sakura")})
        meta = await crawler.fetch(_ref("MDBK-444", "胡桃さくら"))
        assert meta is not None
        assert [a.name for a in meta.actors] == ["西元めいさ", "胡桃さくら", "北岡果林"]
        assert meta.source_url == url
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_mixed_row_keeps_only_certain_names(self) -> None:
        url = _url("胡桃さくら")
        crawler, _ = _film({url: _page("actor_kurumi-sakura")})
        meta = await crawler.fetch(_ref("BBSS-108", "胡桃さくら"))
        assert meta is not None and "胡桃さくら" in [a.name for a in meta.actors]
        assert all("?" not in a.name and "？" not in a.name for a in meta.actors)

    @pytest.mark.asyncio
    async def test_number_not_listed_on_the_actor_page_is_none(self) -> None:
        url = _url("山田ゆり")
        crawler, requested = _film({url: _page("actor_yamada-yuri")})
        assert await crawler.fetch(_ref("SSIS-001", "山田ゆり")) is None
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_number_without_dash_and_cid_forms_match(self) -> None:
        url = _url("山田ゆり")
        crawler, _ = _film({url: _page("actor_yamada-yuri")})
        for number in ("JUR-920", "JUR920", "jur-920"):
            meta = await crawler.fetch(_ref(number, "山田ゆり"))
            assert meta is not None and [a.name for a in meta.actors] == ["山田ゆり"], number

    @pytest.mark.asyncio
    async def test_without_reference_actor_no_actor_page_is_requested(self) -> None:
        crawler, requested = _film({})
        assert not crawler.accepts(SearchQuery("MDBK-444"))
        assert await crawler.fetch(SearchQuery("MDBK-444")) is None
        # 参照里只有男优也算没有.
        assert not crawler.accepts(_ref("MDBK-444", male=("男優太郎",)))
        assert await crawler.fetch(_ref("MDBK-444", male=("男優太郎",))) is None
        assert requested == []

    def test_accepts_with_reference_actor_for_any_prefix(self) -> None:
        crawler = AvWikiPerfectFilmCrawler(HttpClient(web=AsyncMock()))
        assert crawler.accepts(_ref("RCTD-072", "美浦あや"))
        assert not crawler.accepts(_ref("not a number", "美浦あや"))
        assert not crawler.accepts(
            SearchQuery("RCTD-072", content_type=ContentType.UNCENSORED, partial_result=_ref("x", "a").partial_result)
        )

    @pytest.mark.asyncio
    async def test_page_of_the_wrong_person_or_kind_is_not_used(self) -> None:
        """页是厂牌页 (没有プロフィール表) 或 404 都不算."""
        url = _url("シロウトTV")
        crawler, _ = _film({url: _page("maker_siro")})
        assert await crawler.fetch(_ref("RCTD-072", "シロウトTV")) is None
        missing = _url("存在しない女優名ＸＹＺ")
        crawler, requested = _film({missing: _error(missing, 404)})
        assert await crawler.fetch(_ref("RCTD-072", "存在しない女優名ＸＹＺ")) is None
        assert requested == [missing]

    @pytest.mark.asyncio
    async def test_at_most_two_reference_actors_are_tried(self) -> None:
        a, b = _url("山田ゆり"), _url("胡桃さくら")
        crawler, requested = _film({a: _page("actor_yamada-yuri"), b: _page("actor_kurumi-sakura")})
        # 第三位演员的页面没有提供: 若被请求, 假客户端会 KeyError.
        assert await crawler.fetch(_ref("RCTD-072", "山田ゆり", "胡桃さくら", "三上悠亜")) is None
        assert requested == [a, b]

    @pytest.mark.asyncio
    async def test_label_pages_first_then_actor_page_within_three_requests(self) -> None:
        maker, series, actor = _url("ナンパTV"), _url("マジ軟派、初撮。"), _url("山田ゆり")
        pages = {maker: _page("maker_gana"), series: _page("series_gana"), actor: _page("actor_yamada-yuri")}
        crawler, requested = _film(pages)
        meta = await crawler.fetch(_ref("GANA-1234", "山田ゆり", "胡桃さくら"))
        assert meta is None
        # 厂牌页 + 系列页 + 1 位演员页 = 3 次 (第二位演员不再请求).
        assert requested == [maker, series, actor]

    @pytest.mark.asyncio
    async def test_label_hit_does_not_request_actor_pages(self) -> None:
        url = _url("シロウトTV")
        crawler, requested = _film({url: _page("maker_siro")})
        meta = await crawler.fetch(_ref("SIRO-5728", "山田ゆり"))
        assert meta is not None and requested == [url]

    @pytest.mark.asyncio
    async def test_actor_pages_are_cached(self) -> None:
        url = _url("山田ゆり")
        crawler, requested = _film({url: _page("actor_yamada-yuri")})
        await crawler.fetch(_ref("JUR-920", "山田ゆり"))
        await crawler.fetch(_ref("JUR-875", "山田ゆり"))
        assert requested == [url]


class TestActorCacheBounds:
    """(fork) 演员页缓存: 条数有上限、过期项会清、404 也短期缓存."""

    @pytest.mark.asyncio
    async def test_404_is_cached_for_a_short_while(self) -> None:
        url = _url("山田ゆり")
        crawler, requested = _film({url: _error(url, 404)})
        assert await crawler.fetch(_ref("JUR-920", "山田ゆり")) is None
        assert await crawler.fetch(_ref("JUR-875", "山田ゆり")) is None
        assert requested == [url]  # 第二次不再请求
        _at, ttl, value, _pages = film_module._ACTOR_CACHE[url]
        assert value == (None, []) and ttl == film_module.ACTOR_NOT_FOUND_TTL < film_module.CACHE_TTL

    @pytest.mark.asyncio
    async def test_404_cache_expires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        url = _url("山田ゆり")
        crawler, requested = _film({url: _error(url, 404)})
        await crawler.fetch(_ref("JUR-920", "山田ゆり"))
        at, ttl, value, pages = film_module._ACTOR_CACHE[url]
        film_module._ACTOR_CACHE[url] = (at - ttl - 1, ttl, value, pages)  # 过期
        await crawler.fetch(_ref("JUR-875", "山田ゆり"))
        assert requested == [url, url]

    def test_size_is_bounded_and_oldest_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(film_module, "ACTOR_CACHE_MAX", 3)
        for i in range(5):
            film_module._actor_cache_put(f"u{i}", (None, []), 3600.0, [])
        assert list(film_module._ACTOR_CACHE) == ["u2", "u3", "u4"]

    def test_expired_entries_are_purged_on_write(self) -> None:
        film_module._actor_cache_put("old", (None, []), 1.0, [])
        at, ttl, value, pages = film_module._ACTOR_CACHE["old"]
        film_module._ACTOR_CACHE["old"] = (at - 10, ttl, value, pages)
        film_module._actor_cache_put("new", (None, []), 3600.0, [])
        assert list(film_module._ACTOR_CACHE) == ["new"]


class TestPickWork:
    def test_exact_beats_loose_and_ambiguous_loose_is_none(self) -> None:
        works = parse_works(Selector(text=_page("maker_ara")))
        assert pick_work(works, "ARA-587") is not None and pick_work(works, "261ARA-587") is not None
        assert pick_work(works, "ARA-9999") is None
        # 两侧数字段都写了且不同 = 不同的作品.
        assert pick_work(works, "262ARA-587") is None


# ---------------------------------------------------------------------------------------------------------------------
# 演员资料来源
# ---------------------------------------------------------------------------------------------------------------------


class TestActorProfile:
    def test_registered_after_the_existing_sources(self) -> None:
        names = [cls.profile().name for cls in actor_registry.classes()]
        # (fork) stash-box 两站又追加在它之后, 之后是 av_league / tmdb / xslist, 最后是 wikidata.
        assert names[-8:-4] == [SiteName.JAVDATABASE, SiteName.AVWIKI_PERFECT, SiteName.JAVSTASH, SiteName.STASHDB]
        assert actor_registry.get(SiteName.AVWIKI_PERFECT) is AvWikiPerfectActorCrawler
        assert SougouWikiActorCrawler in actor_registry.classes()

    def test_capabilities(self) -> None:
        profile = AvWikiPerfectActorCrawler.profile()
        assert profile.name == SiteName.AVWIKI_PERFECT
        assert profile.base_url == BASE
        assert profile.capabilities == {SourceCapability.ACTOR_PROFILE}
        assert profile.genders == {ActorGender.FEMALE}

    def test_default_direct_connection_and_rate(self) -> None:
        from amane.config import ScrapingConfig

        config = ScrapingConfig().site_config[str(SiteName.AVWIKI_PERFECT)]
        assert config.use_proxy is False and config.rate_limit == pytest.approx(0.2)

    @pytest.mark.asyncio
    async def test_shares_the_seesaawiki_host_gate_with_sougouwiki(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """演员来源与影片来源取页都经 seesaawiki.jp 主机门 (同一 IP 至少隔 5 秒); sougouwiki 的两个来源走同一个门."""
        calls: list[tuple[str, float]] = []
        real = host_gate.paced

        async def spy(client: HttpClient, host: str, interval: float, call: Callable[[], Awaitable[str]]) -> str:
            calls.append((host, interval))
            return await real(client, host, interval, call)

        monkeypatch.setattr("amane.crawlers.seesaawiki.paced", spy)
        client, _ = _client({_url("山田ゆり"): _page("actor_yamada-yuri"), _url("シロウトTV"): _page("maker_siro")})
        await AvWikiPerfectActorCrawler(client=client).fetch("山田ゆり")
        await AvWikiPerfectFilmCrawler(client=client).fetch(SearchQuery("SIRO-5728"))
        assert calls == [(host_gate.SEESAAWIKI_HOST, host_gate.SEESAAWIKI_INTERVAL)] * 2
        assert host_gate.SEESAAWIKI_INTERVAL == 5.0  # (fork, Q374) 与生效值一致
        assert SougouWikiFilmCrawler.profile().base_url == AvWikiPerfectFilmCrawler.profile().base_url


class TestParseActorPage:
    def test_profile_without_birthday(self) -> None:
        meta = parse_actor_page(_page("actor_yamada-yuri"), _url("山田ゆり"))
        assert meta is not None
        assert meta.name == "山田ゆり" and meta.gender is ActorGender.FEMALE
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (150, 80, 56, 84, "E")
        assert meta.birthday is None
        assert meta.source_url == _url("山田ゆり")
        # FANZA 的 cid (jur00920) 转成库里的番号写法, 新的在前.
        assert meta.film_numbers[:3] == ["JQJ-019", "JUR-920", "JUR-875"]
        assert meta.films_oldest == "2026-08-07"
        assert meta.films_complete is False

    def test_profile_with_birthday_and_many_films(self) -> None:
        meta = parse_actor_page(_page("actor_kurumi-sakura"), _url("胡桃さくら"))
        assert meta is not None
        assert meta.name == "胡桃さくら" and meta.birthday == "2002-10-29"
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (161, 89, 57, 85, "F")
        assert meta.film_numbers[0] == "MDBK-444"
        assert len(meta.film_numbers) == len(set(meta.film_numbers)) == 243  # (fork) 整页都记, 不在 200 部截断
        # MGS 全码原样, FANZA cid 转写; 同一部的两种写法按规范番号去重只留一个.
        assert any(n.endswith("KOJA-072") for n in meta.film_numbers)
        assert meta.films_oldest is not None

    def test_not_an_actor_page_is_none(self) -> None:
        # 404 页与厂牌页 (没有プロフィール表) 都不是演员页.
        assert parse_actor_page(_page("actor_not_found_404"), _url("存在しない女優名ＸＹＺ")) is None
        assert parse_actor_page(_page("maker_siro"), _url("シロウトTV")) is None


class TestActorFetch:
    @pytest.mark.asyncio
    async def test_hit(self) -> None:
        url = _url("山田ゆり")
        client, requested = _client({url: _page("actor_yamada-yuri")})
        meta = await AvWikiPerfectActorCrawler(client=client).fetch("山田ゆり")
        assert meta is not None and meta.name == "山田ゆり"
        assert requested == [url]
        assert url.endswith("%BB%B3%C5%C4%A4%E6%A4%EA")  # EUC-JP

    @pytest.mark.asyncio
    async def test_name_is_compared_after_width_folding(self) -> None:
        url = _url("山田ゆり")
        client, _ = _client({url: _page("actor_yamada-yuri")})
        assert await AvWikiPerfectActorCrawler(client=client).fetch(" 山田ゆり ") is not None

    @pytest.mark.asyncio
    async def test_unknown_actress_is_none(self) -> None:
        url = _url("存在しない女優名ＸＹＺ")
        client, requested = _client({url: _error(url, 404)})
        assert await AvWikiPerfectActorCrawler(client=client).fetch("存在しない女優名ＸＹＺ") is None
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_page_of_another_kind_is_not_an_actor(self) -> None:
        """页名恰好是厂牌 / 系列页 (没有プロフィール表) 不当演员."""
        url = _url("シロウトTV")
        client, _ = _client({url: _page("maker_siro")})
        assert await AvWikiPerfectActorCrawler(client=client).fetch("シロウトTV") is None

    @pytest.mark.asyncio
    async def test_unencodable_name_sends_no_request(self) -> None:
        client, requested = _client({})
        crawler = AvWikiPerfectActorCrawler(client=client)
        assert await crawler.fetch("关晓彤") is None and requested == []
        assert crawler.request_key("关晓彤") == "关晓彤"
        assert crawler.request_key("山田ゆり").endswith("/av_video/d/%BB%B3%C5%C4%A4%E6%A4%EA")

    @pytest.mark.asyncio
    async def test_server_error_is_not_swallowed(self) -> None:
        url = _url("山田ゆり")
        client, _ = _client({url: _error(url, 503)})
        with pytest.raises(RequestError):
            await AvWikiPerfectActorCrawler(client=client).fetch("山田ゆり")


class TestSharedEncoding:
    def test_sougouwiki_page_url_unchanged_after_sharing_the_encoder(self) -> None:
        from amane.crawlers.actor.sites.sougouwiki import page_url

        assert page_url(BASE, "河北彩花") == f"{BASE}/w/sougouwiki/d/%B2%CF%CB%CC%BA%CC%B2%D6"
        assert encode_page_name("河北彩花") == "%B2%CF%CB%CC%BA%CC%B2%D6"
        assert encode_page_name("髙橋ひとみ") == "%B9%E2%B6%B6%A4%D2%A4%C8%A4%DF"
        assert encode_page_name("") is None and encode_page_name("Aika😀") is None


def test_actor_page_only_counts_rows_naming_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) 短别名页多数行写的是别人: 作品、条目与共演者只取写着页面主人的行."""
    rows = [
        actor_module.WikiWork("XQ-001", "自分の作品", "2024-01-01", ("山田ゆり", "甲野花子"), False),
        actor_module.WikiWork("XQ-002", "別の人の作品", "2023-01-01", ("成美山田",), False),
        actor_module.WikiWork("XQ-003", "出演者なし", "2022-01-01", (), False),
    ]
    monkeypatch.setattr(actor_module, "parse_works", lambda _html: rows)
    meta = parse_actor_page(_page("actor_yamada-yuri"), _url("山田ゆり"))
    assert meta is not None
    assert meta.film_numbers == ["XQ-001"] and meta.films_oldest == "2024-01-01"
    assert meta.film_entries == {"XQ-001": "2024-01-01 自分の作品"}
    assert meta.film_costars == {"XQ-001": ["甲野花子"]} and meta.film_costars_read
