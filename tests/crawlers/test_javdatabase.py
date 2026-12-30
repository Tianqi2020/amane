"""javdatabase 来源 (javdatabase.com): 影片兜底来源 (作品页) 与演员资料来源 (演员页).

真实应答 (``fixtures/javdatabase/*.html.gz``, 原样 gzip): 2026-12-15 在用户电脑上直连 (不走代理)、不带 cookie, 用 curl 取
(桌面浏览器 UA, 每次请求间隔 5 秒以上). 对应地址: ``/movies/rctd-072/`` ``/movies/midv-023/`` ``/movies/ncac-116/``
``/movies/ylwn-247/`` ``/movies/zzzz-999/`` (404) ``/idols/yua-mikami/`` ``/idols/ai-yumi/`` ``/idols/zzzq-xxxw/`` (404)
``/?s=Yua+Mikami`` ``/?s=Zzzq+Xxxw`` (无结果, 200). 网络一律用假的 WebClient, 不联网.

注意: 参照发售日 (``partial_result``) 是测试输入, 不是站点数据; MIDV-023 现行版的真实发售日这里用一个与 2010 年差很多的占位日期.
"""

from __future__ import annotations

import gzip
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.crawlers import registry
from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.sites.javdatabase import (
    JavDatabaseActorCrawler,
    idol_cards,
    name_tokens,
    parse_idol_page,
    slug_candidates,
)
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.site_roles import ACTOR_ONLY_SITES, FILM_METADATA_SITES
from amane.crawlers.sites.javdatabase import (
    JavDatabaseCrawler,
    date_conflicts,
    page_url,
    parse_movie_page,
    reference_dates,
)
from amane.enums import ActorGender, MetadataField, SiteName
from amane.net.errors import FailureKind, RequestError, RequestFailure, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceCapability, SourceTrait

FIXTURES = Path(__file__).parent / "fixtures" / "javdatabase"
BASE = "https://www.javdatabase.com"


def _page(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("utf-8")


def _error(url: str, status: int) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status))


def _web(pages: Mapping[str, str | RequestError]) -> tuple[AsyncMock, list[str]]:
    requested: list[str] = []

    async def get_text(url: str, **_: object) -> str:
        requested.append(url)
        answer = pages[url]
        if isinstance(answer, RequestError):
            raise answer
        return answer

    web = AsyncMock()
    web.get_text.side_effect = get_text
    return web, requested


def _query(
    number: str, *, release: str | None = None, content_type: ContentType | None = ContentType.CENSORED
) -> SearchQuery:
    partial = AggregatedMetadata(number=number, release=release) if release else None
    return SearchQuery(number, content_type=content_type, partial_result=partial)


# ---------------------------------------------------------------------------------------------------------------------
# 影片兜底来源
# ---------------------------------------------------------------------------------------------------------------------


class TestFilmProfile:
    def test_registered_as_rescue_source(self) -> None:
        assert registry.get(SiteName.JAVDATABASE) is JavDatabaseCrawler
        profile = JavDatabaseCrawler.profile()
        assert profile.name == SiteName.JAVDATABASE == "javdatabase"
        assert profile.base_url == BASE
        assert SourceTrait.RESCUE in profile.traits
        # 站内文字全是英文 (机翻标题 / 罗马字人名 / 英文片商): 不补日文库的这些字段.
        assert profile.rescue_fields == {
            MetadataField.RELEASE,
            MetadataField.RUNTIME,
            MetadataField.POSTER_URLS,
            MetadataField.THUMB_URLS,
        }

    def test_only_censored_content(self) -> None:
        crawler = JavDatabaseCrawler(HttpClient(web=AsyncMock()))
        assert crawler.accepts(_query("RCTD-072"))
        assert crawler.accepts(_query("RCTD-072", content_type=None))
        assert not crawler.accepts(_query("RCTD-072", content_type=ContentType.UNCENSORED))
        assert not crawler.accepts(_query("not a number"))

    @pytest.mark.asyncio
    async def test_connectivity_probes_the_movie_listing_not_the_home_page(self) -> None:
        client = AsyncMock(spec=HttpClient)
        await JavDatabaseCrawler(client).check_connectivity()
        assert client.check.await_args is not None
        assert client.check.await_args.args == (f"{BASE}/movies/",)


class TestPageUrl:
    @pytest.mark.parametrize(
        ("number", "url"),
        [
            ("RCTD-072", f"{BASE}/movies/rctd-072/"),
            ("rctd072", f"{BASE}/movies/rctd-072/"),  # 无短横线: 站内检索 /?s=rctd072 查不到, 必须自己拼出带横线的地址
            ("RCTD 072", f"{BASE}/movies/rctd-072/"),
            ("300MIUM-123", f"{BASE}/movies/300mium-123/"),
            ("not a number", None),
        ],
    )
    def test_page_url(self, number: str, url: str | None) -> None:
        assert page_url(BASE, number) == url


class TestParseMoviePage:
    def test_hit_rctd_072(self) -> None:
        meta = parse_movie_page(_page("movie_rctd-072"), f"{BASE}/movies/rctd-072/")
        assert meta is not None
        assert meta.number == "RCTD-072"
        assert meta.release == "2018-02-08"
        assert meta.runtime == 136  # 「136  (HD: 136) min.」
        assert meta.external_id == "1rctd00072"
        assert meta.studio == "ROCKET" and meta.series == "Family Sex Game Turns Into Fakecest"
        assert meta.directors == ["Taro Kanbe"]
        assert meta.title is not None and meta.title.startswith("This Horny Family")
        assert meta.thumb_urls == [f"{BASE}/covers/full/1r/1rctd00072pl.webp"]
        assert meta.poster_urls == [f"{BASE}/covers/thumb/1r/1rctd00072ps.webp"]
        assert meta.actors == []

    def test_actors_are_never_emitted(self) -> None:
        # MIDV-023 页面有 5 位演员 (罗马字, 括号还被站点拆坏), 产出里不带: 罗马字名单与日文参照完全不相交, 会被身份核对当成冲突.
        meta = parse_movie_page(_page("movie_midv-023"), f"{BASE}/movies/midv-023/")
        assert meta is not None and meta.actors == []

    def test_delisted_sample_ncac_116(self) -> None:
        meta = parse_movie_page(_page("movie_ncac-116"), f"{BASE}/movies/ncac-116/")
        assert meta is not None
        assert (meta.number, meta.release, meta.runtime, meta.external_id) == (
            "NCAC-116",
            "2018-12-14",
            302,
            "h_1275ncac00116",
        )
        assert meta.thumb_urls == [f"{BASE}/covers/full/h_/h_1275ncac00116pl.webp"]

    def test_delisted_sample_ylwn_247(self) -> None:
        meta = parse_movie_page(_page("movie_ylwn-247"), f"{BASE}/movies/ylwn-247/")
        assert meta is not None
        assert (meta.number, meta.release, meta.runtime) == ("YLWN-247", "2023-02-11", 240)
        assert meta.thumb_urls == [f"{BASE}/covers/full/yl/ylwn00247pl.webp"]

    def test_not_found_page_is_none(self) -> None:
        assert parse_movie_page(_page("movie_not_found_404"), f"{BASE}/movies/zzzz-999/") is None


class TestFetch:
    @pytest.mark.asyncio
    async def test_hit(self) -> None:
        url = f"{BASE}/movies/rctd-072/"
        web, requested = _web({url: _page("movie_rctd-072")})
        meta = await JavDatabaseCrawler(HttpClient(web=web)).fetch(_query("RCTD-072", release="2018-02-08"))
        assert meta is not None and meta.number == "RCTD-072" and meta.source_url == url
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_number_without_dash(self) -> None:
        url = f"{BASE}/movies/rctd-072/"
        web, requested = _web({url: _page("movie_rctd-072")})
        meta = await JavDatabaseCrawler(HttpClient(web=web)).fetch(_query("rctd072"))
        assert meta is not None and meta.number == "RCTD-072"
        assert requested == [url]

    @pytest.mark.asyncio
    async def test_unknown_number_is_none(self) -> None:
        url = f"{BASE}/movies/zzzz-999/"
        web, _ = _web({url: _error(url, 404)})
        assert await JavDatabaseCrawler(HttpClient(web=web)).fetch(_query("ZZZZ-999")) is None

    @pytest.mark.asyncio
    async def test_unreachable_is_a_source_failure_not_a_miss(self) -> None:
        url = f"{BASE}/movies/rctd-072/"
        web, _ = _web({url: _error(url, 403)})
        with pytest.raises((SourceError, RequestError)):
            await JavDatabaseCrawler(HttpClient(web=web)).fetch(_query("RCTD-072"))

    @pytest.mark.asyncio
    async def test_page_number_must_match_the_query(self) -> None:
        # 站点把 /movies/rctd-072/ 的地址给了另一个番号的页面时 (这里拿 MIDV-023 的真实页面冒充), 页面自报番号不等就拒收.
        url = f"{BASE}/movies/rctd-072/"
        web, _ = _web({url: _page("movie_midv-023")})
        assert await JavDatabaseCrawler(HttpClient(web=web)).fetch(_query("RCTD-072")) is None


class TestMidv023SameNumberOldFilm:
    """MIDV-023 在该站是 2010 年 Graffiti Japan 的同号旧片 (cid 48midv00023), 不是现行 MIDV-023."""

    URL = f"{BASE}/movies/midv-023/"

    @pytest.mark.asyncio
    async def test_rejected_when_reference_release_is_far(self) -> None:
        web, requested = _web({self.URL: _page("movie_midv-023")})
        crawler = JavDatabaseCrawler(HttpClient(web=web))
        assert await crawler.fetch(_query("MIDV-023", release="2020-12-01")) is None
        assert requested == [self.URL]

    @pytest.mark.asyncio
    async def test_any_reference_date_close_enough_accepts(self) -> None:
        # 参照里实体版 / 配信日任一与页面发售日接近即可 (这里造一份 2010 年的参照).
        web, _ = _web({self.URL: _page("movie_midv-023")})
        partial = AggregatedMetadata(number="MIDV-023", release="2020-12-01", release_physical="2010-02-20")
        meta = await JavDatabaseCrawler(HttpClient(web=web)).fetch(SearchQuery("MIDV-023", partial_result=partial))
        assert meta is not None and meta.release == "2010-02-18"

    @pytest.mark.asyncio
    async def test_without_reference_date_the_page_is_returned_for_the_engine_to_judge(self) -> None:
        # 没有参照发售日时页面无从自证; 引擎的兜底身份核对 (至少两个维度与参照一致) 才是最后一道防线, 见 aggregate/rescue.py.
        web, _ = _web({self.URL: _page("movie_midv-023")})
        meta = await JavDatabaseCrawler(HttpClient(web=web)).fetch(_query("MIDV-023"))
        assert meta is not None and meta.release == "2010-02-18"

    def test_date_rule(self) -> None:
        refs = [date(2020, 12, 1)]
        assert date_conflicts("2010-02-18", refs)
        assert not date_conflicts("2020-11-20", refs)  # 配信 / 实体版相差几周
        assert not date_conflicts("2019-12-20", refs)  # 366 天以内
        assert date_conflicts("2019-11-01", refs)
        assert not date_conflicts("2010-02-18", [])  # 没有参照不判冲突
        assert not date_conflicts(None, refs)

    def test_reference_dates_collects_all_three(self) -> None:
        partial = AggregatedMetadata(
            number="X-1", release="2020-01-01", release_physical="2020-01-20", release_digital="bad"
        )
        assert [d.isoformat() for d in reference_dates(partial)] == ["2020-01-01", "2020-01-20"]
        assert reference_dates(None) == []


# ---------------------------------------------------------------------------------------------------------------------
# 演员资料来源
# ---------------------------------------------------------------------------------------------------------------------


class TestActorProfile:
    def test_registered_after_the_existing_sources(self) -> None:
        names = [cls.profile().name for cls in actor_registry.classes()]
        # (fork) 之后又追加了 avwiki_perfect、stash-box 两站, 最后是 wikidata (xslist 在它之前).
        assert names[-8:-4] == [SiteName.JAVDATABASE, SiteName.AVWIKI_PERFECT, SiteName.JAVSTASH, SiteName.STASHDB]
        assert actor_registry.get(SiteName.JAVDATABASE) is JavDatabaseActorCrawler

    def test_capabilities(self) -> None:
        profile = JavDatabaseActorCrawler.profile()
        assert profile.name == SiteName.JAVDATABASE
        # 头像地址对没有头像的人会 302 到通用占位图, 不声明 ACTOR_IMAGE.
        assert profile.capabilities == {SourceCapability.ACTOR_PROFILE}
        assert profile.genders == {ActorGender.FEMALE}

    def test_dual_role_site(self) -> None:
        assert SiteName.JAVDATABASE in FILM_METADATA_SITES
        assert SiteName.JAVDATABASE not in ACTOR_ONLY_SITES

    @pytest.mark.asyncio
    async def test_connectivity_probes_the_idol_listing(self) -> None:
        client = AsyncMock(spec=HttpClient)
        await JavDatabaseActorCrawler(client).check_connectivity()
        assert client.check.await_args is not None
        assert client.check.await_args.args == (f"{BASE}/idols/",)


class TestParseIdolPage:
    def test_full_profile(self) -> None:
        meta = parse_idol_page(_page("idol_yua-mikami"), f"{BASE}/idols/yua-mikami/", "yua-mikami")
        assert meta is not None
        assert meta.name == "三上悠亜" and meta.aliases == ["Yua Mikami"]
        assert meta.gender is ActorGender.FEMALE
        assert meta.birthday == "1993-08-16"
        assert (meta.height, meta.bust, meta.waist, meta.hip, meta.cup) == (159, 85, 57, 88, "G")
        assert meta.provider_ids == {"javdatabase": "yua-mikami"}
        assert meta.image_urls == []
        # 只取第一页 (18 张作品卡片, 广告卡片不算); 总数 368 > 18 且有「下一页」, 所以没列全.
        assert len(meta.film_numbers) == 18 and meta.film_numbers[0] == "OFJE-687"
        assert all(n == n.upper() and "-" in n for n in meta.film_numbers)
        assert meta.films_complete is False
        assert meta.films_oldest is not None

    def test_sparse_profile_without_jp_name(self) -> None:
        meta = parse_idol_page(_page("idol_ai-yumi"), f"{BASE}/idols/ai-yumi/", "ai-yumi")
        assert meta is not None
        assert meta.name == "Ai Yumi" and meta.aliases == []
        assert meta.birthday is None and meta.height is None and meta.cup is None
        # 一页列全 (没有下一页, 8 部 = 标题里的 8): films_complete 为真.
        assert "MIDV-023" in meta.film_numbers and len(meta.film_numbers) == 8
        assert meta.films_complete is True and meta.films_oldest == "2007-10-21"

    @pytest.mark.parametrize(
        ("heading", "name"),
        [
            pytest.param("Ayame Sakura - JAV Profile", "Ayame Sakura", id="usual-suffix"),
            pytest.param("Ayame Sakura -", "Ayame Sakura", id="dangling-dash"),
            pytest.param("Ayame Sakura – Biography", "Ayame Sakura", id="other-suffix-en-dash"),
            pytest.param("Ayame Sakura-", "Ayame Sakura", id="dash-glued-to-the-name"),
            pytest.param("Mary-Jane Sakura - JAV Profile", "Mary-Jane Sakura", id="inner-hyphen-kept"),
            pytest.param(" - JAV Profile", None, id="no-name-left"),
        ],
    )
    def test_heading_suffix_is_not_part_of_the_name(self, heading: str, name: str | None) -> None:
        page = f'<div><h1 class="idol-name">{heading}</h1><b>JP:</b> 桜あやめ<br></div>'
        meta = parse_idol_page(page, f"{BASE}/idols/x/", "x")
        assert (meta.aliases if meta else None) == ([name] if name else None)

    def test_not_found_page_is_none(self) -> None:
        assert parse_idol_page(_page("idol_not_found_404"), f"{BASE}/idols/zzzq-xxxw/", "zzzq-xxxw") is None

    def test_search_cards(self) -> None:
        assert idol_cards(_page("search_yua_mikami"), BASE) == [("Yua Mikami", "yua-mikami")]
        assert idol_cards(_page("search_no_result"), BASE) == []


class TestNames:
    def test_name_tokens_ignore_order_and_case(self) -> None:
        assert name_tokens("Yua Mikami") == name_tokens("mikami  YUA") == ("mikami", "yua")

    def test_slug_candidates(self) -> None:
        assert slug_candidates("Yua Mikami") == ["yua-mikami", "mikami-yua"]
        assert slug_candidates("Madonna") == ["madonna"]


class TestActorFetch:
    @pytest.mark.asyncio
    async def test_hit_by_direct_slug(self) -> None:
        url, search = f"{BASE}/idols/yua-mikami/", f"{BASE}/?s=Yua%20Mikami"
        web, requested = _web({url: _page("idol_yua-mikami"), search: _page("search_yua_mikami")})
        meta = await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("Yua Mikami")
        assert meta is not None and meta.name == "三上悠亜" and meta.birthday == "1993-08-16"
        assert requested == [url, search]  # 直取命中后再查一次检索核同名

    @pytest.mark.asyncio
    async def test_family_name_first_order(self) -> None:
        first, second = f"{BASE}/idols/mikami-yua/", f"{BASE}/idols/yua-mikami/"
        search = f"{BASE}/?s=Mikami%20Yua"
        web, requested = _web(
            {first: _error(first, 404), second: _page("idol_yua-mikami"), search: _page("search_yua_mikami")}
        )
        meta = await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("Mikami Yua")
        assert meta is not None and meta.provider_ids == {"javdatabase": "yua-mikami"}
        assert requested == [first, second, search]

    @pytest.mark.asyncio
    async def test_japanese_name_sends_no_request(self) -> None:
        # 站内检索实测查不到日文名 (``/?s=三上悠亜`` 无任何结果): 不发请求.
        web, requested = _web({})
        assert await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("三上悠亜") is None
        assert requested == []

    @pytest.mark.asyncio
    async def test_unknown_name_is_none(self) -> None:
        a, b = f"{BASE}/idols/zzzq-xxxw/", f"{BASE}/idols/xxxw-zzzq/"
        search = f"{BASE}/?s=Zzzq%20Xxxw"
        web, requested = _web({a: _error(a, 404), b: _error(b, 404), search: _page("search_no_result")})
        assert await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("Zzzq Xxxw") is None
        assert requested == [a, b, search]

    @pytest.mark.asyncio
    async def test_search_fallback_uses_the_only_card_with_the_same_name(self) -> None:
        # 直取 (原序 / 反序) 都 404 时回退检索: 卡片名字词集相等且唯一才取它的页面. 站内 slug 与名字对不上 (如同名者带后缀) 的情形没有
        # 真实样本, 这里把真实检索页里的卡片地址改成带 ``-2`` 后缀来走这条分支 (页面内容仍是真实的 yua-mikami 演员页).
        direct, reversed_ = f"{BASE}/idols/yua-mikami/", f"{BASE}/idols/mikami-yua/"
        card = f"{BASE}/idols/yua-mikami-2/"
        search = f"{BASE}/?s=Yua%20Mikami"
        web, requested = _web(
            {
                direct: _error(direct, 404),
                reversed_: _error(reversed_, 404),
                search: _page("search_yua_mikami").replace(direct, card),
                card: _page("idol_yua-mikami"),
            }
        )
        meta = await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("Yua Mikami")
        assert meta is not None and meta.name == "三上悠亜"
        assert requested == [direct, reversed_, search, card]

    @pytest.mark.asyncio
    async def test_search_fallback_with_two_same_name_cards_is_none(self) -> None:
        direct, reversed_ = f"{BASE}/idols/yua-mikami/", f"{BASE}/idols/mikami-yua/"
        search = f"{BASE}/?s=Yua%20Mikami"
        text = _page("search_yua_mikami")
        doubled = text.replace(direct, f"{BASE}/idols/yua-mikami-2/") + text.replace(
            direct, f"{BASE}/idols/yua-mikami-3/"
        )
        web, requested = _web({direct: _error(direct, 404), reversed_: _error(reversed_, 404), search: doubled})
        assert await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("Yua Mikami") is None
        assert requested == [direct, reversed_, search]  # 同名多人查不准, 不取其中任何一个

    @pytest.mark.asyncio
    async def test_page_name_must_match_the_lookup_name(self) -> None:
        # slug 对上了但页面是另一个人 (这里拿 Ai Yumi 的真实页面冒充 yua-mikami 的地址): 名字对不上不采用.
        url, reversed_ = f"{BASE}/idols/yua-mikami/", f"{BASE}/idols/mikami-yua/"
        search = f"{BASE}/?s=Yua%20Mikami"
        web, _ = _web(
            {url: _page("idol_ai-yumi"), reversed_: _error(reversed_, 404), search: _page("search_no_result")}
        )
        assert await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("Yua Mikami") is None

    def test_request_key_folds_name_order_and_case(self) -> None:
        crawler = JavDatabaseActorCrawler(HttpClient(web=AsyncMock()))
        assert crawler.request_key("Yua Mikami") == crawler.request_key("mikami yua")
        assert crawler.request_key("三上悠亜") == "三上悠亜"
