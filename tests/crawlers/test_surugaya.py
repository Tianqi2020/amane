"""surugaya 来源 (駿河屋 suruga-ya.jp): 影片兜底来源 (检索页 + 商品详情页).

真实应答 (``fixtures/surugaya/*.gz``, 原样 gzip): 2026-12-15 经日本出口 (HTTP 代理), 带 cookie ``safe_search_option=3``、Chrome UA, 用 curl 取
(每次请求间隔 5 秒以上). 检索 ``/search?category=307&search_word=<无短横线番号>&adult_s=1&ck=true&inStock=On``
(RCTD-072 / SSIS-001 / ONED-001 / MIDV-023 / STARS-100 / NCAC-116 / YLWN-247 / SOE-001 / IPTD-001 / ZZZZ-999; ABP-001 是不带 inStock 的早期取法),
商品详情 ``/product/detail/<商品ID>`` (文件名里写明是哪类商品: 普通 / 9 前缀 / K9 前缀 / R- 前缀 / 同号别的片商 / 前缀撞号 / フォト CD).
``DIRECT_cloudflare_challenge_403.gz`` 是不走日本出口直连时的 Cloudflare 质询页 (HTTP 403). ``RCTD-072_search_NO_COOKIE_hidden_19.gz`` 是不带年龄 cookie 且没有 ``ck`` / ``inStock``
参数的检索 (成人商品被隐藏, 0 件). 网络一律用假的 WebClient, 不联网. 查不到的商品页由假客户端回一个 404 的空壳页 (不是站点应答).

注意: 参照发售日与参照片商 (``partial_result``) 是测试输入, 不是站点数据.
"""

from __future__ import annotations

import gzip
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from parsel import Selector

from amane.aggregate.models import AggregatedMetadata
from amane.config.manager import ScrapingConfig
from amane.crawlers import registry
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.site_roles import FILM_METADATA_SITES, MULTI_LANGUAGE_SITES
from amane.crawlers.sites.surugaya import (
    MAX_DETAILS,
    SurugayaCrawler,
    cast_from_title,
    clean_title,
    cover_available,
    cover_urls,
    is_reissue,
    merge_work,
    model_rank,
    parse_product,
    parse_search,
    plot_from_note,
    product_url,
    search_order,
    search_url,
    search_word,
)
from amane.enums import ActorGender, MetadataField, SiteName
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from amane.parsing.file_info import ContentType
from amane.plugins.models import SourceTrait

FIXTURES = Path(__file__).parent / "fixtures" / "surugaya"
BASE = "https://www.suruga-ya.jp"
COVER = "https://cdn.suruga-ya.jp/database"


def _page(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.gz").read_bytes()).decode("utf-8")


@dataclass
class _Resp:
    status_code: int
    content: bytes


_ABSENT = _Resp(404, b"<html><body>suruga-ya 404</body></html>")


def _ok(name: str, status: int = 200) -> _Resp:
    return _Resp(status, _page(name).encode("utf-8"))


def _crawler(pages: Mapping[str, _Resp | RequestError]) -> tuple[SurugayaCrawler, list[str], list[dict[str, Any]]]:
    requested: list[str] = []
    calls: list[dict[str, Any]] = []

    async def request(method: str, url: str, **kwargs: object) -> _Resp:
        requested.append(url)
        calls.append({"method": method, **kwargs})
        answer = pages.get(url, _ABSENT)
        if isinstance(answer, RequestError):
            raise answer
        return answer

    web = AsyncMock()
    web.request.side_effect = request
    return SurugayaCrawler(HttpClient(web=web)), requested, calls


def _query(number: str, *, release: str | None = None, studio: str | None = None):
    partial = AggregatedMetadata(number=number, release=release, studio=studio) if release or studio else None
    return SearchQuery(number, content_type=ContentType.CENSORED, partial_result=partial)


def _search(number: str) -> str:
    return search_url(BASE, number) or ""


def _detail(pid: str) -> str:
    return product_url(BASE, pid)


def _product(name: str, pid: str):
    product = parse_product(_page(name), _detail(pid))
    assert product is not None
    return product


class TestProfile:
    def test_registered_as_rescue_source_after_javtrailers(self) -> None:
        assert registry.get(SiteName.SURUGAYA) is SurugayaCrawler
        profile = SurugayaCrawler.profile()
        assert profile.name == SiteName.SURUGAYA == "surugaya"
        assert profile.base_url == BASE
        assert SourceTrait.RESCUE in profile.traits and SourceTrait.MULTI_LANGUAGE not in profile.traits
        assert SiteName.SURUGAYA in FILM_METADATA_SITES and SiteName.SURUGAYA not in MULTI_LANGUAGE_SITES
        assert profile.cookies == {"safe_search_option": "3"}
        assert profile.rescue_fields == {
            MetadataField.TITLE,
            MetadataField.STUDIO,
            MetadataField.RELEASE,
            MetadataField.ACTORS,
            MetadataField.PLOT,
            MetadataField.POSTER_URLS,
        }

    def test_default_route_site_config_and_no_hard_coded_proxy(self) -> None:
        scraping = ScrapingConfig()
        rescue = [str(s) for s in scraping.rescue_routes[ContentType.CENSORED]]
        assert rescue[rescue.index("surugaya") - 1] == "javtrailers"
        assert "surugaya" not in {str(s) for site_list in scraping.content_routes.values() for s in site_list}
        config = scraping.site_config[SiteName.SURUGAYA]
        # 需要日本出口, 与 dmm / mgstage 一样走全局代理 (默认值里不写死代理地址, 也不强制直连), 用户在站点设置里填日本代理.
        assert config.use_proxy is True and not config.proxy
        assert config.rate_limit == pytest.approx(1 / 6)

    def test_only_censored_content(self) -> None:
        crawler = SurugayaCrawler(HttpClient(web=AsyncMock()))
        assert crawler.accepts(_query("RCTD-072"))
        assert not crawler.accepts(SearchQuery("RCTD-072", content_type=ContentType.UNCENSORED, partial_result=None))
        assert not crawler.accepts(_query("not a number"))

    @pytest.mark.asyncio
    async def test_connectivity_probes_the_search_entry_not_the_home_page(self) -> None:
        client = AsyncMock(spec=HttpClient)
        await SurugayaCrawler(client).check_connectivity()
        assert client.check.await_args is not None
        url = client.check.await_args.args[0]
        assert url.startswith(f"{BASE}/search?category=307&search_word=")
        assert client.check.await_args.kwargs["cookies"] == {"safe_search_option": "3"}
        assert client.check.await_args.kwargs["direct"] is True


class TestUrls:
    @pytest.mark.parametrize("number", ["RCTD-072", "rctd072", "RCTD 072", "Rctd-072"])
    def test_search_word_has_no_dash(self, number: str) -> None:
        assert search_word(number) == "RCTD072"
        assert search_url(BASE, number) == (
            f"{BASE}/search?category=307&search_word=RCTD072&adult_s=1&ck=true&inStock=On"
        )

    def test_unparseable_numbers(self) -> None:
        assert search_word("x") is None and search_word("123") is None
        assert search_url(BASE, "nope") is None


class TestParseSearch:
    def test_ssis_001_items(self) -> None:
        items = parse_search(_page("SSIS-001_search_inStock_cat307"))
        assert items is not None
        assert [i.product_id for i in items] == ["431004387", "131964186", "831002140", "431009838", "731321958"]
        assert items[1].brand == "S1" and items[1].video and not items[1].rental and not items[1].annotated
        assert items[3].annotated and items[3].brand.startswith("S1(")
        assert items[2].rental and items[4].rental

    def test_zero_hits_is_an_empty_list(self) -> None:
        assert parse_search(_page("ZZZZ-999_search_inStock_cat307")) == []

    def test_hidden_adult_items_are_a_failure_not_zero_hits(self) -> None:
        with pytest.raises(SourceError) as caught:  # (fork) 年龄 cookie 没生效
            parse_search(_page("RCTD-072_search_NO_COOKIE_hidden_19"))
        assert caught.value.reason is FailureReason.AGE_VERIFICATION

    def test_not_a_search_page_is_none(self) -> None:
        assert parse_search("<html><body>hello</body></html>") is None

    def test_open_order_groups_same_work_and_puts_plain_first(self) -> None:
        items = parse_search(_page("SSIS-001_search_inStock_cat307")) or []
        groups = search_order(items)
        assert [[i.product_id for i in g] for g in groups] == [
            ["131964186", "431004387", "731321958", "831002140"],
            ["431009838"],
        ]
        photo = search_order(parse_search(_page("STARS-100_search_inStock_cat307")) or [])
        # フォト CD (品种不是 DVD / BD) 排在最后.
        assert photo[0][0].product_id == "131926824" and photo[-1][0].product_id == "146003738"


class TestModelRank:
    @pytest.mark.parametrize(
        ("model", "number", "rank"),
        [
            ("SSIS-001", "SSIS-001", 0),
            ("ssis001", "SSIS-001", 0),
            ("9SSIS-001", "SSIS-001", 1),
            ("7SOE-001", "SOE-001", 1),
            ("4CAWD-001", "CAWD-001", 1),
            ("R-RCTD-072", "RCTD-072", 2),
            ("R-9SSIS-001", "SSIS-001", 3),
            ("K9SSIS-001", "SSIS-001", None),
            ("TKMIDV-023", "MIDV-023", None),
            ("SDABP-001", "ABP-001", None),
            ("GONED-001", "ONED-001", None),
            ("TS-00901", "STARS-100", None),
            ("DSSIS-001", "SSIS-001", None),
        ],
    )
    def test_rank(self, model: str, number: str, rank: int | None) -> None:
        assert model_rank(model, number) == rank

    def test_genuine_digit_leading_number_is_kept(self) -> None:
        assert model_rank("300MIUM-123", "300MIUM-123") == 0


class TestParseProduct:
    def test_ssis_001_full_record(self) -> None:
        product = _product("SSIS-001_detail_131964186", "131964186")
        assert product.model == "SSIS-001" and product.maker == "S1" and product.release == "2021-02-19"
        assert product.title is not None and product.title.startswith("一ヶ月間の禁欲の果てに")
        assert "/ 葵つかさ" not in product.title  # 末尾「 / 出演者」与出演栏一致, 去掉
        assert product.actors == ["葵つかさ", "乙白さやか"]
        assert product.plot is not None and product.plot.startswith("S1スリム美女優の豪華共演")
        assert product.has_cover

    def test_product_annotations_are_stripped_from_the_title(self) -> None:
        tk = _product("MIDV-023_detail_TK_prefix_332096386", "332096386")
        assert tk.title is not None and not tk.title.startswith("【") and tk.title.startswith("媚薬漬け監禁拘束")
        outlet = _product("SOE-001_detail_7prefix_131739917", "131739917")
        assert outlet.title == "ハイパー×ギリモザ ディープスロート"  # 【アウトレット】と / 麻美ゆま を除く
        rank_b = _product("SOE-001_detail_331007499", "331007499")
        assert rank_b.title == "ハイパー×ギリモザ ディープスロート"  # ランクB) を除く

    def test_cast_comes_from_the_title_tail_without_a_cast_row(self) -> None:
        # ABP-001 の商品ページは出演欄がない: タイトル末尾「 / 水咲ローラ」を出演者として取り, タイトルからは除く.
        product = _product("ABP-001_detail_131764093", "131764093")
        assert product.actors == ["水咲ローラ"]
        assert product.title == "水咲ローラがご奉仕しちゃう超最新やみつきエステ"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("制服美少女と性交 / 大島美緒（ＡＶ）", ["大島美緒"]),
            ("【アウトレット】タイトル / 葵つかさ・乙白さやか（ＡＶ）", ["葵つかさ", "乙白さやか"]),
            ("タイトル / 小倉ありす 小倉ありす（ＡＶ）", ["小倉ありす"]),
            ("ランクB)タイトル / みひろ（ＡＶ）", ["みひろ"]),
            # 「 / 」がない・前半が空・人名らしくない末尾は取らない
            ("令嬢市場 女体に群がる獣たち…（ＡＶ）", []),
            (" / 水咲ローラ（ＡＶ）", []),
            ("タイトル / 総集編（ＡＶ）", []),
            ("タイトル / 水咲ローラ・総集編（ＡＶ）", []),
            ("タイトル / VOL.2（ＡＶ）", []),
            ("タイトル / 4時間（ＡＶ）", []),
            ("タイトル / 嬢（ＡＶ）", []),
            ("タイトル / あいうえおかきくけこさ（ＡＶ）", []),
            ("タイトル / あい・いう・うえ・えお・おか・かき・きく（ＡＶ）", []),
            ("タイトル / !?（ＡＶ）", []),
        ],
    )
    def test_cast_from_title(self, raw: str, expected: list[str]) -> None:
        assert cast_from_title(raw) == expected

    def test_title_suffix_not_stripped_when_it_does_not_look_like_names(self) -> None:
        assert (
            clean_title("タイトル / 総集編（ＡＶ）", cast_from_title("タイトル / 総集編（ＡＶ）"))
            == "タイトル / 総集編"
        )

    def test_missing_release_and_cast_stay_empty(self) -> None:
        rental = _product("RCTD-072_detail_rental_R-prefix_731387366", "731387366")
        assert rental.model == "R-RCTD-072" and rental.release is None and rental.actors == []

    def test_not_a_product_page_is_none(self) -> None:
        assert parse_product("<html><body>x</body></html>", _detail("1")) is None

    def test_cover_candidates(self) -> None:
        assert cover_urls("131964186") == [
            f"{COVER}/pics/game/131964186.jpg",
            f"{COVER}/pics_light/game/131964186.jpg",
        ]

    def test_site_background_image_is_not_a_cover(self) -> None:
        # R-STARS-100 の商品ページは og:image がサイト背景画像 (bgLogo) だった (実測). 構造だけ同じ最小ページで判定関数を確かめる.
        html = '<html><head><meta property="og:image" content="https://www.suruga-ya.jp/pics_webp/bgLogo.jpg.webp"/></head></html>'
        assert cover_available(Selector(html), "731303511") is False
        ok = '<meta property="og:image" content="https://cdn.suruga-ya.jp/database/pics_light/game/731303511.jpg"/>'
        assert cover_available(Selector(ok), "731303511") is True
        assert cover_available(Selector(ok), "999") is False


class TestPlotRecognition:
    """備考が作品簡介か商品説明か: 13 商品 (うち備考あり 13) の実測で正反例を確かめる."""

    @pytest.mark.parametrize(
        ("name", "pid"),
        [
            ("ABP-001_detail_131764093", "131764093"),
            ("ABP-001_detail_SDABP_prefix_COLLISION_131860706", "131860706"),
            ("MIDV-023_detail_131985256", "131985256"),
            ("NCAC-116_detail_132369521", "132369521"),
            ("RCTD-072_detail_131891719", "131891719"),
            ("RCTD-072_detail_rental_R-prefix_731387366", "731387366"),
            ("SOE-001_detail_7prefix_131739917", "131739917"),
            ("SSIS-001_detail_131964186", "131964186"),
            ("SSIS-001_detail_9prefix_431004387", "431004387"),
            ("STARS-100_detail_131926824", "131926824"),
            ("YLWN-247_detail_332011731", "332011731"),
        ],
    )
    def test_synopsis_notes_are_kept(self, name: str, pid: str) -> None:
        assert _product(name, pid).plot

    @pytest.mark.parametrize(
        ("name", "pid"),
        [
            (
                "SOE-001_detail_331007499",
                "331007499",
            ),  # 備考は「※パッケージ・ディスク・冊子・付属品等に、動作に支障がない傷・汚れ…」(中古の状態説明)
            ("ONED-001_detail_GONED_prefix_131607259", "131607259"),  # 備考は「インディーズアダルトDVD」(品種の注記)
            ("IPTD-001_detail_131070180", "131070180"),  # 備考なし
            ("ONED-001_detail_131534800", "131534800"),  # 備考なし
        ],
    )
    def test_product_notes_and_missing_notes_give_no_plot(self, name: str, pid: str) -> None:
        assert _product(name, pid).plot is None

    @pytest.mark.parametrize(
        "note",
        [
            "※パッケージ・ディスク・冊子・付属品等に、動作に支障がない傷・汚れ等が見られる場合がございます。",
            "インディーズアダルトDVD",
            "特典なし",
            "ジャケット傷みあり。ディスクに傷あり。",
            "レンタル落ち商品のため、ケースに管理シールが貼られています。ご了承の上お買い求めください。",
            "",
        ],
    )
    def test_condition_style_notes_are_rejected(self, note: str) -> None:
        assert plot_from_note(note) is None


class TestReissue:
    """再版 / アウトレット / 廉価版 商品的発売日是再版日期, 不产出; 其它字段照常."""

    def test_outlet_product_gives_no_release_but_other_fields(self) -> None:
        product = _product("SOE-001_detail_7prefix_131739917", "131739917")  # 页面写 2012-09-20, 标题【アウトレット】
        assert product.reissue and product.release is None
        assert product.model == "7SOE-001" and product.maker == "S1" and product.actors == ["麻美ゆま"]
        assert product.plot

    @pytest.mark.parametrize(
        ("name", "pid"),
        [
            ("SOE-001_detail_331007499", "331007499"),  # ランクB) は再版ではない (2008-06-19 は原版の日付)
            ("SSIS-001_detail_9prefix_431004387", "431004387"),
            ("MIDV-023_detail_131985256", "131985256"),
            ("RCTD-072_detail_131891719", "131891719"),
        ],
    )
    def test_normal_products_keep_their_release(self, name: str, pid: str) -> None:
        product = _product(name, pid)
        assert not product.reissue and product.release is not None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("【アウトレット】作品", True),
            ("【廉価版】作品", True),
            ("【再販】 作品", True),
            ("【再版】作品", True),
            ("【数量限定】【アウトレット】作品", True),
            ("【数量限定】作品", False),
            ("【プレコレ】作品", False),
            ("ランクB)作品", False),
            ("作品【再販】というタイトル", False),  # 开头标注才算, 作品标题里的字样不算
        ],
    )
    def test_reissue_marks(self, raw: str, expected: bool) -> None:
        assert is_reissue(raw) is expected

    def test_merge_uses_the_release_of_the_non_reissue_product(self) -> None:
        outlet = _product("SOE-001_detail_7prefix_131739917", "131739917")
        ranked = _product("SOE-001_detail_331007499", "331007499")
        outlet.rank, ranked.rank = 1, 0
        assert merge_work([outlet, ranked]).release == "2008-06-19"
        assert merge_work([outlet]).release is None

    @pytest.mark.asyncio
    async def test_fetch_of_an_outlet_only_work_has_no_release(self) -> None:
        crawler, _, _ = _crawler(
            {
                _search("SOE-001"): _ok("SOE-001_search_inStock_cat307"),
                _detail("131739917"): _ok("SOE-001_detail_7prefix_131739917"),
            }
        )
        meta = await crawler.fetch(_query("SOE-001"))
        assert meta is not None and meta.release is None and meta.release_physical is None
        assert meta.release_digital is None and meta.studio == "S1" and meta.plot


class TestMerge:
    def test_rental_product_merges_into_the_plain_one(self) -> None:
        plain = _product("RCTD-072_detail_131891719", "131891719")
        rental = _product("RCTD-072_detail_rental_R-prefix_731387366", "731387366")
        plain.rank, rental.rank = 0, 2
        meta = merge_work([rental, plain])
        assert meta.number == "RCTD-072" and meta.studio == "ロケット" and meta.release == "2018-02-08"
        assert meta.external_id == "131891719" and meta.source_url == _detail("131891719")
        assert meta.title is not None and meta.title.startswith("スケベな家族")
        assert meta.plot and meta.actors == []
        assert meta.poster_urls == cover_urls("131891719")

    def test_missing_fields_are_filled_from_the_other_products(self) -> None:
        a = _product("SSIS-001_detail_131964186", "131964186")
        b = _product("SSIS-001_detail_9prefix_431004387", "431004387")
        a.rank, b.rank = 0, 1
        a.actors = []
        meta = merge_work([a, b])
        assert [x.name for x in meta.actors] == ["葵つかさ", "乙白さやか"]
        assert all(x.gender == ActorGender.UNKNOWN for x in meta.actors)


class TestFetch:
    @pytest.mark.asyncio
    async def test_rctd_072(self) -> None:
        crawler, requested, calls = _crawler(
            {
                _search("RCTD-072"): _ok("RCTD-072_search_inStock_cat307"),
                _detail("131891719"): _ok("RCTD-072_detail_131891719"),
                _detail("731387366"): _ok("RCTD-072_detail_rental_R-prefix_731387366"),
            }
        )
        meta = await crawler.fetch(_query("RCTD-072"))
        assert meta is not None and meta.number == "RCTD-072" and meta.studio == "ロケット"
        assert meta.release == "2018-02-08" and meta.plot and meta.poster_urls == cover_urls("131891719")
        assert requested == [_search("RCTD-072"), _detail("131891719")]  # 同标题同片商的商品只开一个
        assert all(c["method"] == "GET" for c in calls)

    @pytest.mark.asyncio
    async def test_age_cookie_is_sent_with_every_request(self) -> None:
        crawler, _, calls = _crawler(
            {
                _search("RCTD-072"): _ok("RCTD-072_search_inStock_cat307"),
                _detail("131891719"): _ok("RCTD-072_detail_131891719"),
            }
        )
        await crawler.fetch(_query("RCTD-072"))
        assert len(calls) == 2
        for call in calls:
            source: Any = call["cookies"]
            cookies: Any = source() if callable(source) else source
            assert cookies is not None and cookies["safe_search_option"] == "3"
            assert call["ok_statuses"] == frozenset({404})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("number", ["SSIS-001", "SSIS001", "ssis-001"])
    async def test_dashed_and_undashed_numbers_search_the_same_dashless_url(self, number: str) -> None:
        crawler, requested, _ = _crawler(
            {
                f"{BASE}/search?category=307&search_word=SSIS001&adult_s=1&ck=true&inStock=On": _ok(
                    "SSIS-001_search_inStock_cat307"
                ),
                _detail("131964186"): _ok("SSIS-001_detail_131964186"),
                _detail("431009838"): _ok("SSIS-001_detail_K9prefix_431009838"),
            }
        )
        meta = await crawler.fetch(_query(number, release="2021-02-18"))
        assert meta is not None and meta.number == "SSIS-001"
        assert requested[0] == f"{BASE}/search?category=307&search_word=SSIS001&adult_s=1&ck=true&inStock=On"
        assert "-" not in requested[0].split("search_word=")[1].split("&")[0]
        assert meta.external_id == "131964186" and [a.name for a in meta.actors] == ["葵つかさ", "乙白さやか"]
        assert _detail("431009838") in requested  # K9 前缀的数量限定版也被打开核对过, 但被拒收
        assert meta.release == "2021-02-19"

    @pytest.mark.asyncio
    async def test_9_prefix_is_accepted_when_the_plain_product_is_gone(self) -> None:
        crawler, _, _ = _crawler(
            {
                _search("SSIS-001"): _ok("SSIS-001_search_inStock_cat307"),
                _detail("431004387"): _ok("SSIS-001_detail_9prefix_431004387"),
                _detail("431009838"): _ok("SSIS-001_detail_K9prefix_431009838"),
            }
        )
        meta = await crawler.fetch(_query("SSIS-001"))
        assert meta is not None and meta.external_id == "431004387" and meta.studio == "S1"

    @pytest.mark.asyncio
    async def test_k9_only_is_rejected(self) -> None:
        crawler, _, _ = _crawler(
            {
                _search("SSIS-001"): _ok("SSIS-001_search_inStock_cat307"),
                _detail("431009838"): _ok("SSIS-001_detail_K9prefix_431009838"),
            }
        )
        assert await crawler.fetch(_query("SSIS-001")) is None

    @pytest.mark.asyncio
    async def test_oned_001_two_works_without_reference_is_none(self) -> None:
        pages = {
            _search("ONED-001"): _ok("ONED-001_search_inStock_cat307"),
            _detail("131534800"): _ok("ONED-001_detail_131534800"),
            _detail("131671677"): _ok("ONED-001_detail_COLLISION_other_maker_131671677"),
            _detail("131607259"): _ok("ONED-001_detail_GONED_prefix_131607259"),  # GONED-001 は拒収
        }
        crawler, requested, _ = _crawler(pages)
        assert await crawler.fetch(_query("ONED-001")) is None
        assert len(requested) == 1 + 3 and len(requested) - 1 <= MAX_DETAILS

    @pytest.mark.asyncio
    async def test_oned_001_with_reference_studio_picks_that_work(self) -> None:
        pages = {
            _search("ONED-001"): _ok("ONED-001_search_inStock_cat307"),
            _detail("131534800"): _ok("ONED-001_detail_131534800"),
            _detail("131671677"): _ok("ONED-001_detail_COLLISION_other_maker_131671677"),
            _detail("131607259"): _ok("ONED-001_detail_GONED_prefix_131607259"),
        }
        crawler, _, _ = _crawler(pages)
        meta = await crawler.fetch(_query("ONED-001", studio="S1"))
        assert meta is not None and meta.studio == "S1" and meta.external_id == "131534800"
        assert meta.release == "2004-11-11" and [a.name for a in meta.actors] == ["小倉ありす"]
        crawler, _, _ = _crawler(pages)
        other = await crawler.fetch(_query("ONED-001", studio="モンスター"))
        assert other is not None and other.studio == "モンスター" and other.external_id == "131671677"
        crawler, _, _ = _crawler(pages)
        assert await crawler.fetch(_query("ONED-001", studio="まったく別の片商")) is None

    @pytest.mark.asyncio
    async def test_reference_release_removes_a_far_dated_work_first(self) -> None:
        # S1 版は 2004 年, モンスター版は発売日なし. 参照発売日が 2004 年なら S1 版は残り、2021 年なら S1 版が剔除されて モンスター 版だけが残る.
        pages = {
            _search("ONED-001"): _ok("ONED-001_search_inStock_cat307"),
            _detail("131534800"): _ok("ONED-001_detail_131534800"),
            _detail("131671677"): _ok("ONED-001_detail_COLLISION_other_maker_131671677"),
            _detail("131607259"): _ok("ONED-001_detail_GONED_prefix_131607259"),
        }
        crawler, _, _ = _crawler(pages)
        meta = await crawler.fetch(_query("ONED-001", release="2021-02-18"))
        assert meta is not None and meta.studio == "モンスター"
        crawler, _, _ = _crawler(pages)
        assert (
            await crawler.fetch(_query("ONED-001", release="2004-11-12")) is None
        )  # 両方残る (モンスター 版は日付なし) → 分けられない

    @pytest.mark.asyncio
    async def test_abp_001_sdabp_is_rejected(self) -> None:
        crawler, requested, _ = _crawler(
            {
                _search("ABP-001"): _ok("ABP-001_search_cat307"),
                _detail("131764093"): _ok("ABP-001_detail_131764093"),
                _detail("131860706"): _ok("ABP-001_detail_SDABP_prefix_COLLISION_131860706"),
            }
        )
        meta = await crawler.fetch(_query("ABP-001"))
        assert meta is not None and meta.studio == "プレステージ" and meta.release == "2013-06-01"
        assert meta.external_id == "131764093"
        assert len(requested) - 1 <= MAX_DETAILS

    @pytest.mark.asyncio
    async def test_stars_100_photo_cd_is_rejected(self) -> None:
        crawler, requested, _ = _crawler(
            {
                _search("STARS-100"): _ok("STARS-100_search_inStock_cat307"),
                _detail("131926824"): _ok("STARS-100_detail_131926824"),
                _detail("146003738"): _ok("STARS-100_detail_NONAV_photocd_146003738"),
            }
        )
        meta = await crawler.fetch(_query("STARS-100"))
        assert meta is not None and meta.studio == "ソフトオンデマンド" and meta.external_id == "131926824"
        assert _detail("146003738") in requested  # フォト CD は開いて型番 (TS-00901) で拒収

    @pytest.mark.asyncio
    async def test_zzzz_999_empty_result_is_none(self) -> None:
        crawler, requested, _ = _crawler({_search("ZZZZ-999"): _ok("ZZZZ-999_search_inStock_cat307")})
        assert await crawler.fetch(_query("ZZZZ-999")) is None
        assert requested == [_search("ZZZZ-999")]

    @pytest.mark.asyncio
    async def test_pages_with_http_404_but_normal_content_still_parse(self) -> None:
        crawler, _, _ = _crawler(
            {
                _search("RCTD-072"): _ok("RCTD-072_search_inStock_cat307", status=404),
                _detail("131891719"): _ok("RCTD-072_detail_131891719", status=404),
            }
        )
        meta = await crawler.fetch(_query("RCTD-072"))
        assert meta is not None and meta.number == "RCTD-072" and meta.release == "2018-02-08"

    @pytest.mark.asyncio
    async def test_real_404_without_site_content_is_a_miss(self) -> None:
        crawler, _, _ = _crawler({_search("RCTD-072"): _Resp(404, b"")})
        assert await crawler.fetch(_query("RCTD-072")) is None

    @pytest.mark.asyncio
    async def test_cloudflare_challenge_bubbles_up(self) -> None:
        body = gzip.decompress((FIXTURES / "DIRECT_cloudflare_challenge_403.gz").read_bytes())
        failure = RequestFailure(kind=FailureKind.HTTP_STATUS, message="HTTP 403", status=403, body=body)
        url = _search("RCTD-072")
        crawler, _, _ = _crawler({url: RequestError(url, failure)})
        with pytest.raises(SourceError) as info:
            await crawler.fetch(_query("RCTD-072"))
        assert info.value.reason is FailureReason.CLOUDFLARE_CHALLENGE

    @pytest.mark.asyncio
    async def test_challenge_page_returned_with_404_status_also_bubbles_up(self) -> None:
        body = gzip.decompress((FIXTURES / "DIRECT_cloudflare_challenge_403.gz").read_bytes())
        crawler, _, _ = _crawler({_search("RCTD-072"): _Resp(404, body)})
        with pytest.raises(SourceError):
            await crawler.fetch(_query("RCTD-072"))

    @pytest.mark.asyncio
    async def test_detail_opens_are_capped(self) -> None:
        # MIDV-023: 検索 7 件 (BD / レンタル / 数量限定 / プレコレ を含む).
        search = _ok("MIDV-023_search_inStock_cat307")
        crawler, requested, _ = _crawler({_search("MIDV-023"): search})
        assert await crawler.fetch(_query("MIDV-023")) is None  # 詳細ページが全部取れない → 該当なし
        assert len(requested) - 1 <= MAX_DETAILS

    @pytest.mark.asyncio
    async def test_midv_023_skips_the_limited_edition(self) -> None:
        crawler, requested, _ = _crawler(
            {
                _search("MIDV-023"): _ok("MIDV-023_search_inStock_cat307"),
                _detail("131985256"): _ok("MIDV-023_detail_131985256"),
                _detail("332096386"): _ok("MIDV-023_detail_TK_prefix_332096386"),
            }
        )
        meta = await crawler.fetch(_query("MIDV-023"))
        assert meta is not None and meta.external_id == "131985256" and meta.studio == "MOODYZ"
        assert meta.title is not None and meta.title.startswith("愛する妹のために")
        assert requested[1] == _detail("131985256")  # 普通品が先


class TestTitlePrefixRequired:
    """LOW8: ``<title>`` 没有「駿河屋 - 」前缀就分不清哪段是商品名, 不给标题 (其余字段照常). 用真实详情页, 测试里只改 ``<title>``."""

    def test_title_without_site_prefix_gives_no_title(self) -> None:
        html = _page("ABP-001_detail_131764093")
        assert "駿河屋 -" in html
        assert _product("ABP-001_detail_131764093", "131764093").title  # 有前缀: 有标题
        stripped = re.sub(r"(<title>)\s*駿河屋\s*-\s*", r"\1", html, count=1)
        assert stripped != html
        product = parse_product(stripped, _detail("131764093"))
        assert product is not None and product.title is None
        assert product.model and product.maker  # 其余字段不受影响


class TestChallengedDetailPage:
    """详情页有 Cloudflare 质询: 浏览器后端可用时经 ``get_html`` 取, 检索仍直连."""

    @staticmethod
    def _crawler(rendered: list[str]) -> tuple[SurugayaCrawler, AsyncMock]:
        client = AsyncMock(spec=HttpClient)
        client.web_client = AsyncMock(offline_replay=True)  # 不在主机门排队
        client.renders = lambda url: True
        client.get_html.side_effect = rendered
        client.request.return_value = _ok("SSIS-001_search_inStock_cat307")
        return SurugayaCrawler(client), client

    def test_profile_declares_browser(self) -> None:
        profile = SurugayaCrawler.profile()
        assert profile.needs_browser and profile.persist_clearance and profile.solver_skips_loopback_proxy

    @pytest.mark.asyncio
    async def test_detail_goes_through_get_html(self) -> None:
        crawler, client = self._crawler([_page("SSIS-001_detail_131964186")])
        product = await crawler._product(_detail("131964186"))
        assert product is not None and product.model
        client.get_html.assert_awaited_once()
        client.request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_page_without_product_table_is_fetched_again(self) -> None:
        crawler, client = self._crawler(["<html>年齢確認</html>", _page("SSIS-001_detail_131964186")])
        assert await crawler._product(_detail("131964186")) is not None
        assert client.get_html.await_count == 2

    @pytest.mark.asyncio
    async def test_twice_without_product_table_is_a_failure_not_a_miss(self) -> None:
        crawler, _ = self._crawler(["<html>a</html>", "<html>b</html>"])
        with pytest.raises(SourceError) as caught:
            await crawler._product(_detail("131964186"))
        assert caught.value.reason is FailureReason.PARSE_ERROR

    @pytest.mark.asyncio
    async def test_search_stays_direct_with_the_age_cookie(self) -> None:
        """盾服务不转发请求 cookie, 检索不带年龄 cookie 会返回 0 件 (被当成「站内没有」): 检索页只走直连, 带着 cookie."""
        crawler, client = self._crawler([])
        client.get_html.side_effect = lambda url, **kwargs: _page("SSIS-001_detail_131964186")
        await crawler.fetch(_query("SSIS-001"))
        searched = client.request.await_args_list
        assert [call.args[1] for call in searched] == [_search("SSIS-001")]
        assert searched[0].kwargs["cookies"] == {"safe_search_option": "3"}
        rendered = [call.args[0] for call in client.get_html.await_args_list]
        assert rendered and all("/product/detail/" in url for url in rendered)

    def test_a_later_product_lends_only_its_cast(self) -> None:
        """(fork) 发售日差得远的后出商品只借出演, 不借日期."""
        plain = _product("RCTD-072_detail_131891719", "131891719")
        later = _product("RCTD-072_detail_131891719", "131891719")
        plain.actors, later.actors, later.release = [], ["架空花子"], "2030-01-01"
        meta = merge_work([plain], [later])
        assert [actor.name for actor in meta.actors] == ["架空花子"]
        assert meta.release == "2018-02-08"
