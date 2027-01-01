"""javtrailers 来源 (javtrailers.com): 影片兜底来源 (检索页 + 详情页内嵌的 ``__NUXT_DATA__``).

真实应答 (``fixtures/javtrailers/*.html.gz``, 原样 gzip): 2026-12-15 在用户电脑上直连 (不走代理)、不带 cookie, 用 curl 取
(桌面浏览器 UA, 每次请求间隔 5 秒以上). 对应地址: 检索 ``/search/rctd-072`` ``/search/rctd072`` ``/search/ssis-001`` ``/search/midv-023``
``/search/ncac-116`` ``/search/ylwn-247`` ``/search/abp-123`` (站内没有 ABP-123, 命中全是别的番号) ``/search/zzzz-999`` (同样只有模糊命中);
详情 ``/video/1rctd00072`` (``nowPrinting``) ``/video/ssis00001`` ``/video/midv00023`` ``/video/48midv00023`` (2010 年同号旧片)
``/video/h_1275ncac00116`` ``/video/ylwn00247``, 以及 ``/video/rctd00072`` (404, 自拼的 cid 不存在). 网络一律用假的 WebClient, 不联网.

注意: 参照发售日 (``partial_result``) 是测试输入, 不是站点数据.
"""

from __future__ import annotations

import gzip
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.models import AggregatedMetadata
from amane.config.manager import ScrapingConfig
from amane.crawlers import registry
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.site_roles import FILM_METADATA_SITES, MULTI_LANGUAGE_SITES
from amane.crawlers.sites.javtrailers import (
    JavTrailersCrawler,
    _dmm_trailers,
    parse_payload,
    parse_search_hits,
    parse_video,
    pick_candidate,
    search_keyword,
    search_url,
    to_jst_date,
    video_url,
)
from amane.enums import ActorGender, MetadataField, SiteName
from amane.net.errors import FailureKind, RequestError, RequestFailure, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

FIXTURES = Path(__file__).parent / "fixtures" / "javtrailers"
BASE = "https://javtrailers.com"
DMM = "https://pics.dmm.co.jp/digital/video"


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


def _query(number: str, *, release: str | None = None, content_type: ContentType | None = ContentType.CENSORED):
    partial = AggregatedMetadata(number=number, release=release) if release else None
    return SearchQuery(number, content_type=content_type, partial_result=partial)


def _crawler(pages: Mapping[str, str | RequestError]) -> tuple[JavTrailersCrawler, list[str]]:
    web, requested = _web(pages)
    return JavTrailersCrawler(HttpClient(web=web)), requested


def _video(name: str, cid: str):
    entry = parse_payload(_page(name), "video-")
    assert entry is not None
    meta = parse_video(entry, video_url(BASE, cid))
    assert meta is not None
    return meta


class TestProfile:
    def test_registered_as_rescue_source_after_avwiki_perfect(self) -> None:
        assert registry.get(SiteName.JAVTRAILERS) is JavTrailersCrawler
        profile = JavTrailersCrawler.profile()
        assert profile.name == SiteName.JAVTRAILERS == "javtrailers"
        assert profile.base_url == BASE
        assert SourceTrait.RESCUE in profile.traits
        # 英文 / 中文标题是机翻, 兜底来源又不进按语言展开的节点: 不声明多语言, 标题只给日文.
        assert SourceTrait.MULTI_LANGUAGE not in profile.traits
        assert SiteName.JAVTRAILERS not in MULTI_LANGUAGE_SITES
        assert SiteName.JAVTRAILERS in FILM_METADATA_SITES
        assert profile.rescue_fields == {
            MetadataField.TITLE,
            MetadataField.RELEASE,
            MetadataField.RUNTIME,
            MetadataField.DIRECTORS,
            MetadataField.STUDIO,
            MetadataField.SERIES,
            MetadataField.ACTORS,
            MetadataField.POSTER_URLS,
            MetadataField.THUMB_URLS,
            MetadataField.EXTRAFANART,
            MetadataField.TRAILER_URLS,  # (fork) 只给 DMM 服务器的原地址
        }

    def test_default_rescue_route_ends_with_javtrailers_and_main_route_has_none(self) -> None:
        scraping = ScrapingConfig()
        rescue = [str(s) for s in scraping.rescue_routes[ContentType.CENSORED]]
        assert (
            rescue.index("javtrailers") == rescue.index("avwiki_perfect") + 1
        )  # 紧跟 avwiki_perfect (之后还追加了 surugaya)
        assert "javtrailers" not in {str(s) for site_list in scraping.content_routes.values() for s in site_list}
        config = scraping.site_config[SiteName.JAVTRAILERS]
        assert config.use_proxy is False and config.rate_limit == pytest.approx(0.2)

    def test_only_censored_content(self) -> None:
        crawler = JavTrailersCrawler(HttpClient(web=AsyncMock()))
        assert crawler.accepts(_query("RCTD-072"))
        assert crawler.accepts(_query("RCTD-072", content_type=None))
        assert not crawler.accepts(_query("RCTD-072", content_type=ContentType.UNCENSORED))
        assert not crawler.accepts(_query("not a number"))


class TestUrls:
    @pytest.mark.parametrize(
        ("number", "keyword"),
        [
            ("RCTD-072", "rctd-072"),
            ("rctd072", "rctd-072"),
            ("RCTD 072", "rctd-072"),
            ("300MIUM-123", "300mium-123"),
            ("x", None),
        ],
    )
    def test_search_keyword(self, number: str, keyword: str | None) -> None:
        assert search_keyword(number) == keyword

    def test_urls(self) -> None:
        assert search_url(BASE, "RCTD072") == f"{BASE}/search/rctd-072"
        assert search_url(BASE, "nope") is None
        assert video_url(BASE, "h_1275ncac00116") == f"{BASE}/video/h_1275ncac00116"

    @pytest.mark.parametrize(
        ("raw", "date"),
        [
            ("2021-02-17T16:00:00.000Z", "2021-02-18"),  # 日本时间 01:00
            ("2019-07-23T00:00:00.000Z", "2019-07-23"),
            ("2026-12-10T03:00:00Z", "2026-12-10"),
            ("bad", None),
            (None, None),
        ],
    )
    def test_release_is_converted_to_japan_time(self, raw: object, date: str | None) -> None:
        assert to_jst_date(raw) == date


class TestParse:
    def test_ssis_001_full_record(self) -> None:
        meta = _video("video_ssis00001", "ssis00001")
        assert meta.number == "SSIS-001" and meta.external_id == "ssis00001"
        assert meta.title is not None and meta.title.startswith("一ヶ月間の禁欲の果てに")  # 日文标题, 不是英 / 中机翻
        assert meta.release == "2021-02-18" and meta.runtime == 147
        assert [a.name for a in meta.actors] == ["葵つかさ", "乙白さやか"]
        assert all(a.gender == ActorGender.UNKNOWN for a in meta.actors)  # 站点没有性别字段
        assert meta.directors == ["苺原"]
        assert f"{DMM}/ssis00001/ssis00001pl.jpg" in meta.thumb_urls
        # pics 的 ps 是 147x200 预览小图, 只留高清图床的 ps
        assert meta.poster_urls == ["https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/ssis00001/ssis00001ps.jpg"]
        assert len(meta.extrafanart) == 10
        assert meta.extrafanart[0] == f"{DMM}/ssis00001/ssis00001jp-1.jpg"  # 小样图换成高清副本
        assert meta.trailer_urls == []  # (fork) 这一页的原地址在 r18.com, 不在 DMM 服务器上; 转发地址不收
        assert "美乳" in meta.tags

    def test_now_printing_gives_no_cover_and_no_stills(self) -> None:
        # RCTD-072: 站点标 nowPrinting (DMM 的 1rctd00072pl.jpg 是 302 到 now_printing 占位图), gallery 虽列了 20 张也是死图.
        meta = _video("video_1rctd00072", "1rctd00072")
        assert meta.number == "RCTD-072" and meta.external_id == "1rctd00072"
        assert meta.thumb_urls == [] and meta.poster_urls == [] and meta.extrafanart == []
        assert meta.release == "2018-02-08" and meta.runtime == 136
        assert meta.title is not None and meta.title.startswith("スケベな家族")
        assert meta.actors == []  # casts 为空

    def test_placeholder_urls_are_dropped_even_without_the_flag(self) -> None:
        entry = {
            "video": {
                "dvdId": "AAA-001",
                "jpTitle": "t",
                "image": "https://pics.dmm.co.jp/mono/movie/n/now_printing/now_printing.jpg",
                "gallery": ["https://pics.dmm.co.jp/x/now_printing.jpg", f"{DMM}/aaa00001/aaa00001-1.jpg"],
            }
        }
        meta = parse_video(entry, "u")
        assert meta is not None and meta.thumb_urls == [] and meta.poster_urls == []
        assert meta.extrafanart == [f"{DMM}/aaa00001/aaa00001jp-1.jpg"]

    def test_delisted_ncac_116_has_cover_but_no_gallery(self) -> None:
        meta = _video("video_h_1275ncac00116", "h_1275ncac00116")
        assert (meta.number, meta.release, meta.runtime) == ("NCAC-116", "2018-12-14", 302)
        assert f"{DMM}/h_1275ncac00116/h_1275ncac00116pl.jpg" in meta.thumb_urls
        assert meta.extrafanart == [] and meta.actors == []

    def test_delisted_ylwn_247(self) -> None:
        meta = _video("video_ylwn00247", "ylwn00247")
        assert (meta.number, meta.release, meta.runtime) == ("YLWN-247", "2023-02-11", 240)
        assert len(meta.extrafanart) == 20 and meta.thumb_urls and meta.actors == []

    def test_old_same_number_film_alias_suffix_is_dropped(self) -> None:
        meta = _video("video_48midv00023", "48midv00023")
        assert meta.release == "2010-02-18" and meta.external_id == "48midv00023"
        assert [a.name for a in meta.actors] == ["ミュウ", "優美あい", "星空ありす"]  # 括号里的别名不进名字

    def test_payload_errors(self) -> None:
        with pytest.raises(SourceError):
            parse_payload("<html><title>Just a moment...</title></html>", "video-")
        assert parse_video({}, "u") is None
        assert parse_video({"video": {"jpTitle": "x"}}, "u") is None  # 没有 dvdId

    def test_search_hits(self) -> None:
        hits = parse_search_hits(_page("search_midv-023"))
        assert [h["contentId"] for h in hits[:2]] == ["midv00023", "48midv00023"]
        assert len(hits) == 24


class TestPickCandidate:
    def test_same_number_two_films(self) -> None:
        hits = parse_search_hits(_page("search_midv-023"))
        assert pick_candidate(hits, "MIDV-023", []) is None  # 没有参照日期, 分不清
        from datetime import date

        assert (pick_candidate(hits, "MIDV-023", [date(2021, 12, 1)]) or {}).get("contentId") == "midv00023"
        assert (pick_candidate(hits, "MIDV-023", [date(2010, 2, 20)]) or {}).get("contentId") == "48midv00023"
        assert pick_candidate(hits, "MIDV-023", [date(2015, 1, 1)]) is None  # 两部都冲突

    def test_fuzzy_hits_never_match(self) -> None:
        assert pick_candidate(parse_search_hits(_page("search_abp-123")), "ABP-123", []) is None
        assert pick_candidate(parse_search_hits(_page("search_zzzz-999")), "ZZZZ-999", []) is None


class TestFetch:
    @pytest.mark.asyncio
    async def test_hit_via_search(self) -> None:
        crawler, requested = _crawler(
            {
                f"{BASE}/search/ssis-001": _page("search_ssis-001"),
                f"{BASE}/video/ssis00001": _page("video_ssis00001"),
            }
        )
        meta = await crawler.fetch(_query("SSIS-001", release="2021-02-18"))
        assert meta is not None and meta.number == "SSIS-001" and meta.source_url == f"{BASE}/video/ssis00001"
        assert requested == [f"{BASE}/search/ssis-001", f"{BASE}/video/ssis00001"]

    @pytest.mark.asyncio
    async def test_number_without_dash(self) -> None:
        crawler, requested = _crawler(
            {
                f"{BASE}/search/rctd-072": _page("search_rctd-072"),
                f"{BASE}/video/1rctd00072": _page("video_1rctd00072"),
            }
        )
        meta = await crawler.fetch(_query("rctd072"))
        assert meta is not None and meta.number == "RCTD-072" and meta.thumb_urls == []
        assert requested[0] == f"{BASE}/search/rctd-072"

    @pytest.mark.asyncio
    async def test_search_page_of_a_no_dash_keyword_also_parses(self) -> None:
        # 站内用 /search/rctd072 也命中 (一条), 解析口径相同.
        hits = parse_search_hits(_page("search_rctd072"))
        assert [h["dvdId"] for h in hits] == ["RCTD-072"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("number", "fixture"), [("ZZZZ-999", "search_zzzz-999"), ("ABP-123", "search_abp-123")])
    async def test_not_on_site_is_none(self, number: str, fixture: str) -> None:
        keyword = search_keyword(number)
        crawler, requested = _crawler({f"{BASE}/search/{keyword}": _page(fixture)})
        assert await crawler.fetch(_query(number)) is None
        assert requested == [f"{BASE}/search/{keyword}"]  # 没有命中就不请求详情页

    @pytest.mark.asyncio
    async def test_detail_404_is_none(self) -> None:
        crawler, _ = _crawler(
            {
                f"{BASE}/search/rctd-072": _page("search_rctd-072"),
                f"{BASE}/video/1rctd00072": _error(f"{BASE}/video/1rctd00072", 404),
            }
        )
        assert await crawler.fetch(_query("RCTD-072")) is None

    @pytest.mark.asyncio
    async def test_unreachable_is_a_source_failure_not_a_miss(self) -> None:
        crawler, _ = _crawler({f"{BASE}/search/rctd-072": _error(f"{BASE}/search/rctd-072", 403)})
        with pytest.raises((SourceError, RequestError)):
            await crawler.fetch(_query("RCTD-072"))

    @pytest.mark.asyncio
    async def test_block_page_is_a_source_failure(self) -> None:
        crawler, _ = _crawler({f"{BASE}/search/rctd-072": "<html><title>Just a moment...</title></html>"})
        with pytest.raises(SourceError):
            await crawler.fetch(_query("RCTD-072"))

    @pytest.mark.asyncio
    async def test_page_number_must_match_the_query(self) -> None:
        # 检索命中了 RCTD-072 的 cid, 但详情页给的是别的片 (拿 SSIS-001 的真实页面冒充): 页面自报番号不等就拒收.
        crawler, _ = _crawler(
            {
                f"{BASE}/search/rctd-072": _page("search_rctd-072"),
                f"{BASE}/video/1rctd00072": _page("video_ssis00001"),
            }
        )
        assert await crawler.fetch(_query("RCTD-072")) is None


class TestMissingCid:
    """之前想当然的 ``/video/rctd00072`` 是 404: 详情页地址是 DMM cid, 不是番号."""

    @pytest.mark.asyncio
    async def test_scrape_404_is_none(self) -> None:
        url = f"{BASE}/video/rctd00072"
        crawler, _ = _crawler({url: _error(url, 404)})
        assert await crawler._scrape(url) is None

    def test_site_error_page_has_no_entry(self) -> None:
        assert parse_payload(_page("video_rctd00072"), "video-") is None


class TestMidv023SameNumber:
    """MIDV-023 站内有两部: 2021 年现行版 (midv00023) 与 2010 年 Graffiti Japan 同号旧片 (48midv00023)."""

    PAGES = {  # noqa: RUF012
        f"{BASE}/search/midv-023": _page("search_midv-023"),
        f"{BASE}/video/midv00023": _page("video_midv00023"),
        f"{BASE}/video/48midv00023": _page("video_48midv00023"),
    }

    @pytest.mark.asyncio
    async def test_reference_date_picks_the_current_one(self) -> None:
        crawler, requested = _crawler(self.PAGES)
        meta = await crawler.fetch(_query("MIDV-023", release="2022-01-01"))
        assert meta is not None and meta.external_id == "midv00023" and meta.release == "2021-12-31"
        assert requested[-1] == f"{BASE}/video/midv00023"

    @pytest.mark.asyncio
    async def test_reference_date_picks_the_old_one(self) -> None:
        crawler, _ = _crawler(self.PAGES)
        meta = await crawler.fetch(_query("MIDV-023", release="2010-02-20"))
        assert meta is not None and meta.external_id == "48midv00023"

    @pytest.mark.asyncio
    async def test_without_reference_it_is_ambiguous(self) -> None:
        crawler, requested = _crawler(self.PAGES)
        assert await crawler.fetch(_query("MIDV-023")) is None
        assert requested == [f"{BASE}/search/midv-023"]


def test_revive_terminates_on_self_referencing_reactive_wrapper() -> None:
    """Reactive 包装自指 (``["Reactive", 0]`` 指回自己) 也算一层深度, 靠深度上限终止, 不无限递归."""
    from amane.crawlers.sites.javtrailers import _revive

    assert _revive([["Reactive", 0]], 0) is None
    assert _revive([["Reactive", 1], ["Ref", 0]], 0) is None  # 两个包装互指
    assert _revive([["Reactive", 1], {"a": 2}, "x"], 0) == {"a": "x"}  # 正常包装照常还原


def test_only_dmm_server_trailers_are_taken() -> None:
    """(fork) 预告只收 DMM 服务器的原地址, HLS 清单换成直链各档."""
    plain = "https://cc3001.dmm.co.jp/litevideo/freepv/a/abc/abc00001/abc00001_dmb_w.mp4"
    assert _dmm_trailers(plain) == [plain]
    derived = _dmm_trailers("https://cc3001.dmm.co.jp/hlsvideo/freepv/a/abc/abc00001/playlist.m3u8")
    assert derived and all(url.endswith(".mp4") and "/litevideo/" in url for url in derived)
    assert _dmm_trailers("https://media.javtrailers.com/litevideo/freepv/a/abc/abc00001/x.mp4") == []
    assert _dmm_trailers("") == []
