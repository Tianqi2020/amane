"""sougouwiki 演员来源: 名字编码、标题切分、跳转、最新艺名判定与命中确认.

真实页面 (``fixtures/sougouwiki/*.html.gz``, EUC-JP 原样) 覆盖解析; 网络一律用假客户端.
"""

from __future__ import annotations

import gzip
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from parsel import Selector

from amane.config import ScrapingConfig
from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.film_numbers import expand_listed_numbers, listed_numbers
from amane.crawlers.actor.models import ActorMetadata
from amane.crawlers.actor.sites.sougouwiki import (
    SougouWikiActorCrawler,
    SougouWork,
    _parse_works,
    film_costars_of,
    film_numbers_of,
    film_window_of,
    page_url,
    parse_page,
    split_title_names,
)
from amane.crawlers.http import HttpClient
from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from amane.plugins.models import SourceCapability

FIXTURES = Path(__file__).parent / "fixtures" / "sougouwiki"
BASE = "https://seesaawiki.jp"


def _page(name: str) -> str:
    # 站点字节是 eucJP-ms (含 NEC 选定扩展), 严格按 euc_jis_2004 解码不报错.
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("euc_jis_2004")


def _url(name: str) -> str:
    url = page_url(BASE, name)
    assert url is not None
    return url


def _crawler(pages: dict[str, str | RequestError]) -> tuple[SougouWikiActorCrawler, list[str]]:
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
    return SougouWikiActorCrawler(client=client), requested


def _http_error(name: str, status: int) -> RequestError:
    failure = RequestFailure(kind=FailureKind.HTTP_STATUS, message=str(status), status=status)
    return RequestError(_url(name), failure)


# (id, 名字, 期望地址尾部)
_URL_CASES: list[tuple[str, str, str | None]] = [
    ("汉字", "河北彩花", "%B2%CF%CB%CC%BA%CC%B2%D6"),
    ("假名", "つぼみ", "%A4%C4%A4%DC%A4%DF"),
    ("拉丁字母与空格", "Aika Aoi", "Aika%20Aoi"),
    ("首尾空白被去掉", "  つぼみ ", "%A4%C4%A4%DC%A4%DF"),
    ("空名", "", None),
    ("只有空白", "   ", None),
    ("EUC-JP 编码不了的字符", "Aika😀", None),
    ("简体字不在 EUC-JP 里", "关晓彤", None),
    ("异体字换成常用字再编码", "髙橋ひとみ", "%B9%E2%B6%B6%A4%D2%A4%C8%A4%DF"),
    ("异体字换不了的仍是空", "髙😀", None),
]


@pytest.mark.parametrize(("name", "tail"), [case[1:] for case in _URL_CASES], ids=[case[0] for case in _URL_CASES])
def test_page_url(name: str, tail: str | None) -> None:
    expected = None if tail is None else f"{BASE}/w/sougouwiki/d/{tail}"
    assert page_url(BASE, name) == expected


# (id, 标题原文, 期望艺名)
_TITLE_CASES: list[tuple[str, str, list[str]]] = [
    ("两个名字加读音", "河北彩伽／河北彩花（かわきたさいか）", ["河北彩伽", "河北彩花"]),
    ("分隔符前后有空白", "つぼみ ／のぞみ", ["つぼみ", "のぞみ"]),
    ("半角斜杠与半角括号", "A / B(よみ)", ["A", "B"]),
    ("单个名字", "つぼみ", ["つぼみ"]),
    ("读音里有斜杠", "つぼみ／のぞみ（つぼみ／のぞみ）", ["つぼみ", "のぞみ"]),
    ("多个尾部括号", "A／B（旧名）（よみ）", ["A", "B"]),
    ("括号在中间不动", "A（元）B", ["A（元）B"]),
    (
        "每个名字各带读音",
        "神楽あまね（かぐらあまね）／音あずさ（おとあずさ）／なつみ",
        ["神楽あまね", "音あずさ", "なつみ"],
    ),
    ("只剩括号的分段", "A／（よみ）", ["A"]),
    ("重复名字去重", "A／A／B", ["A", "B"]),
    ("空分段", "A／／B／", ["A", "B"]),
    ("空标题", "  ", []),
]


@pytest.mark.parametrize(
    ("title", "expected"), [case[1:] for case in _TITLE_CASES], ids=[case[0] for case in _TITLE_CASES]
)
def test_split_title_names(title: str, expected: list[str]) -> None:
    assert split_title_names(title) == expected


def _work(date: str, title: str = "", cast: tuple[str, ...] = ()) -> SougouWork:
    return SougouWork(date=date, number="X-1", title=title, cast=list(cast))


class TestRealPages:
    def test_redirect_target_wrapped_in_span(self) -> None:
        html = (
            '<div class="user-area"><h3>天野弥生 (旧)</h3>'
            'リダイレクト：<a href="https://seesaawiki.jp/w/sougouwiki/d/x"><span class="fsize">天野弥生</span></a><br /></div>'
        )
        assert parse_page(html).redirect == "天野弥生"

    def test_redirect_page(self) -> None:
        page = parse_page(_page("kawakita_ga_redirect"))
        assert page.redirect == "河北彩花"
        assert page.names == []
        assert page.works == []

    def test_actor_page_with_renamed_titles(self) -> None:
        page = parse_page(_page("kawakita_ka"))
        assert page.redirect is None
        assert page.names == ["河北彩伽", "河北彩花"]
        assert len(page.works) == 115
        first = page.works[0]
        assert (first.date, first.number) == ("2026/12/22", "SNOS-535")
        assert "エスワン ナンバーワンスタイル" in first.title
        assert first.cast == []
        with_cast = next(work for work in page.works if work.cast)
        assert "河北彩伽" in with_cast.cast
        # 标题不带行尾的站内导航链接文字.
        assert all("一覧)" not in work.title for work in page.works)

    def test_actor_page_with_slash_title(self) -> None:
        page = parse_page(_page("tsubomi"))
        assert page.names == ["つぼみ", "のぞみ"]
        # 有一段的条目是「日期 番号」后直接接列表 (没有 <br>), 列表也要断行, 否则两条会粘成一行而丢掉.
        assert len(page.works) == 719
        assert {work.number for work in page.works} >= {"PB-162", "TRP-040"}
        assert {work.number for work in page.works} >= {"MIDV-201", "T28-305", "20ID-033"}

    def test_fc2_entries_in_br_layout(self) -> None:
        page = parse_page(_page("fc2_br_layout"))
        fc2 = [work for work in page.works if work.number.startswith("FC2-")]
        # FC2 作品行写「FC2 PPV 商品 ID」, 按库里的写法 FC2-<id> 记.
        assert [(work.date, work.number) for work in fc2] == [
            ("2021/09/17", "FC2-2209959"),
            ("2021/06/24", "FC2-1886004"),
            ("2020/05/31", "FC2-1389730"),
            ("2020/06/27", "FC2-1417790"),
        ]
        assert all(work.title.startswith("FC2 ") for work in fc2)
        # 备注里提到的 FC2 番号 (「※FC2-1389730＋FC2-2209959」) 不是条目.
        assert len(page.works) == 26

    def test_fc2_entries_in_list_layout(self) -> None:
        page = parse_page(_page("fc2_list_layout"))
        fc2 = [work for work in page.works if work.number.startswith("FC2-")]
        assert [work.number for work in fc2] == [
            "FC2-1625020",
            "FC2-1314418",
            "FC2-1135604",
            "FC2-1110408",
            "FC2-1100033",
            "FC2-1083921",
            "FC2-1066192",
            "FC2-1062588",
        ]
        assert fc2[0].date == "2020/12/30"
        assert "個撮171" in fc2[0].title
        # 只有日期、没有番号的条目 (Hey動画) 不算作品.
        assert all(work.number for work in page.works)

    def test_missing_page_has_no_title(self) -> None:
        page = parse_page(_page("missing_404"))
        assert (page.names, page.redirect, page.works) == ([], None, [])


def _synthetic_page(line: str) -> str:
    return (
        f'<div class="user-area"><h3>テスト</h3></div><div class="wiki-section-body-2">{line}<br />タイトル<br /></div>'
    )


# (id, 条目首行, 期望番号; None = 不是条目)
_ENTRY_CASES: list[tuple[str, str, str | None]] = [
    ("FC2 PPV 空格分隔", "2020/01/01 FC2 PPV 1234567", "FC2-1234567"),
    ("FC2-PPV 连写", "2020/01/01 FC2-PPV-1234567", "FC2-1234567"),
    ("小写无分隔", "2020/01/01 fc2ppv1234567", "FC2-1234567"),
    ("不带 PPV", "2020/01/01 FC2 1234567", "FC2-1234567"),
    ("商品 ID 太短不算 FC2", "2020/01/01 FC2 PPV 1234", None),
    ("行尾多了别的字", "2020/01/01 FC2 PPV 1234567 特典", None),
    ("普通番号照旧", "2020/01/01 ssis-001", "SSIS-001"),
    ("只有日期", "2020/01/01", None),
]


@pytest.mark.parametrize(("line", "number"), [c[1:] for c in _ENTRY_CASES], ids=[c[0] for c in _ENTRY_CASES])
def test_entry_heads(line: str, number: str | None) -> None:
    works = parse_page(_synthetic_page(line)).works
    assert [work.number for work in works] == ([number] if number else [])


class TestFetch:
    @pytest.mark.asyncio
    async def test_direct_hit_fills_names_and_numbers_without_current_name(self) -> None:
        crawler, requested = _crawler({_url("河北彩花"): _page("kawakita_ka")})
        meta = await crawler.fetch("河北彩花")
        assert meta is not None
        assert requested == [_url("河北彩花")]
        assert meta.name == "河北彩花"
        assert meta.aliases == ["河北彩伽", "河北彩花"]
        assert meta.source_url == _url("河北彩花")
        assert meta.current_name is None  # 直接命中不说明改过名
        assert meta.model_dump(mode="json")["film_costars_read"] is True  # 读过共演者, 页面没写也分得清
        assert set(meta.film_entries) == set(meta.film_numbers)  # 每部片记日期与片名开头
        assert all(len(entry.partition(" ")[2]) <= 20 for entry in meta.film_entries.values())
        assert meta.film_numbers[:2] == ["SNOS-535", "SNOS-422"]
        assert len(meta.film_numbers) == len(set(meta.film_numbers)) == 115
        assert meta.fetched_at is not None

    @pytest.mark.asyncio
    async def test_redirect_followed_once_and_alias_confirmed(self) -> None:
        crawler, requested = _crawler(
            {_url("河北彩伽"): _page("kawakita_ga_redirect"), _url("河北彩花"): _page("kawakita_ka")}
        )
        meta = await crawler.fetch("河北彩伽")
        assert meta is not None
        assert requested == [_url("河北彩伽"), _url("河北彩花")]
        assert meta.name == "河北彩花"
        assert meta.source_url == _url("河北彩花")
        assert meta.current_name == "河北彩花"  # 旧名页跳到新名页: 改过名

    @pytest.mark.asyncio
    async def test_film_numbers_newest_first(self) -> None:
        crawler, _ = _crawler({_url("つぼみ"): _page("tsubomi")})
        meta = await crawler.fetch("つぼみ")
        assert meta is not None
        assert len(meta.film_numbers) > 200  # 早年的作品也留着
        # 日期最新的在前, 与页面章节顺序无关 (这里最新的是年份章节之外的精选集).
        assert meta.film_numbers[:2] == ["IBW-991", "AKO-514"]
        assert meta.aliases == ["つぼみ", "のぞみ"]
        assert meta.current_name is None

    @pytest.mark.asyncio
    async def test_fc2_numbers_in_film_numbers(self) -> None:
        crawler, _ = _crawler({_url("音あずさ"): _page("fc2_list_layout")})
        meta = await crawler.fetch("音あずさ")
        assert meta is not None
        assert {"FC2-1625020", "FC2-1062588"} <= set(meta.film_numbers)

    @pytest.mark.asyncio
    async def test_name_matched_after_width_folding(self) -> None:
        crawler, _ = _crawler({_url("つぼみ"): _page("tsubomi")})
        assert await crawler.fetch(" つぼみ ") is not None

    @pytest.mark.asyncio
    async def test_page_not_found_is_miss(self) -> None:
        crawler, requested = _crawler({_url("あいうえおかきくけこ"): _http_error("あいうえおかきくけこ", 404)})
        assert await crawler.fetch("あいうえおかきくけこ") is None
        assert len(requested) == 1

    @pytest.mark.asyncio
    async def test_redirect_target_missing_is_miss(self) -> None:
        crawler, requested = _crawler(
            {_url("河北彩伽"): _page("kawakita_ga_redirect"), _url("河北彩花"): _http_error("河北彩花", 404)}
        )
        assert await crawler.fetch("河北彩伽") is None
        assert len(requested) == 2

    @pytest.mark.asyncio
    async def test_second_redirect_not_followed(self) -> None:
        crawler, requested = _crawler(
            {_url("河北彩伽"): _page("kawakita_ga_redirect"), _url("河北彩花"): _page("kawakita_ga_redirect")}
        )
        assert await crawler.fetch("河北彩伽") is None
        assert len(requested) == 2

    @pytest.mark.asyncio
    async def test_name_not_in_page_title_is_miss(self) -> None:
        # 该页存在但标题里没有查找名: 可能是同名页被借用, 不算命中.
        crawler, _ = _crawler({_url("三上悠亜"): _page("tsubomi")})
        assert await crawler.fetch("三上悠亜") is None

    @pytest.mark.asyncio
    async def test_page_without_actor_title_is_miss(self) -> None:
        crawler, _ = _crawler({_url("あ"): _page("missing_404")})
        assert await crawler.fetch("あ") is None

    @pytest.mark.parametrize("name", ["", "  ", "Aika😀", "关晓彤"], ids=["空", "空白", "表情", "简体字"])
    @pytest.mark.asyncio
    async def test_unencodable_or_empty_name_sends_nothing(self, name: str) -> None:
        crawler, requested = _crawler({})
        assert await crawler.fetch(name) is None
        assert requested == []

    @pytest.mark.asyncio
    async def test_server_error_propagates(self) -> None:
        crawler, _ = _crawler({_url("つぼみ"): _http_error("つぼみ", 503)})
        with pytest.raises(SourceError) as info:
            await crawler.fetch("つぼみ")
        assert info.value.reason is not FailureReason.NOT_FOUND


class TestRegistration:
    def test_profile_declares_female_profile_only(self) -> None:
        profile = SougouWikiActorCrawler.profile()
        assert profile.name == SiteName.SOUGOUWIKI
        assert profile.capabilities == frozenset({SourceCapability.ACTOR_PROFILE})
        assert profile.genders == frozenset({ActorGender.FEMALE})

    def test_registered_last_so_it_never_outranks_profile_sites(self) -> None:
        # (fork) javdatabase / avwiki_perfect 按约定追加在所有现有来源之后; sougouwiki 只提供名字、不给档案字段, 排在它们前面不影响字段取值.
        classes = actor_registry.classes()
        assert classes[-9] is SougouWikiActorCrawler
        assert [cls.profile().name for cls in classes[-8:]] == [
            SiteName.JAVDATABASE,
            SiteName.AVWIKI_PERFECT,
            SiteName.JAVSTASH,  # (fork) stash-box 来源
            SiteName.STASHDB,
            SiteName.AV_LEAGUE,  # (fork) 第二个生日来源
            SiteName.TMDB,  # (fork) 主要补简介, 只填空
            SiteName.XSLIST,  # (fork) 聚合站, 经浏览器后端取页
            SiteName.WIKIDATA,  # (fork) 按编号查人, 低可信只填空
        ]

    def test_default_rate_limit_is_slow(self) -> None:
        config = ScrapingConfig().site_config[str(SiteName.SOUGOUWIKI)]
        assert config.rate_limit is not None
        assert config.rate_limit <= 0.34
        assert ScrapingConfig().site_config[str(SiteName.AVBASE)].rate_limit == 2

    def test_user_rate_limit_overrides_default_and_missing_site_gets_default(self) -> None:
        kept = ScrapingConfig.model_validate({"site_config": {"sougouwiki": {"rate_limit": 1}}})
        assert kept.site_config[str(SiteName.SOUGOUWIKI)].rate_limit == 1
        filled = ScrapingConfig.model_validate({"site_config": {"avbase": {}}})
        assert filled.site_config[str(SiteName.SOUGOUWIKI)].rate_limit == 0.33


@pytest.mark.asyncio
async def test_alias_hitting_its_own_page_gives_no_current_name() -> None:
    """Q152: 演员刮削用别名 (企划单名「あん」) 去查, 直接命中「あん」自己的页面; 这不是改名证据, 不给最新艺名."""
    page = (
        '<div class="user-area"><h3>あん</h3>'
        '<div class="wiki-section-body">'
        "2024/05/01 ABC-001<br>あんちゃん<br>出演者：あん<br></div></div>"
    )
    crawler, _ = _crawler({_url("あん"): page})
    meta = await crawler.fetch("あん")
    assert meta is not None
    assert meta.aliases == ["あん"]
    assert meta.current_name is None


@pytest.mark.asyncio
async def test_most_frequent_short_alias_is_not_taken_as_current_name() -> None:
    """Q152: 标题里列着企划单名 (「あん」), 最新作品也都用它; 不按出现次数挑名, 直接命中不给最新艺名."""
    page = (
        '<div class="user-area"><h3>藤井蘭々／あん</h3>'
        '<div class="wiki-section-body">'
        "2024/05/01 ABC-001<br>あんちゃん あんあん<br>出演者：あん<br>"
        "2024/04/01 ABC-002<br>あんの休日<br>出演者：あん<br></div></div>"
    )
    crawler, _ = _crawler({_url("藤井蘭々"): page})
    meta = await crawler.fetch("藤井蘭々")
    assert meta is not None
    assert meta.aliases == ["藤井蘭々", "あん"]
    assert meta.current_name is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("SBNR-012（SBNS-012）", ["SBNR-012", "SBNS-012"], id="错号（正号）: 两个都当候选"),
        pytest.param("SNBR-020(SBNS-020)", ["SNBR-020", "SBNS-020"], id="半角括号"),
        pytest.param("ABP-123（ABP-123）", ["ABP-123"], id="括号里同号: 去重"),
        pytest.param("ABP-123（DVD版）", ["ABP-123"], id="括号里是备注: 只留番号"),
        pytest.param("ABP-123（）", ["ABP-123"], id="空括号"),
        pytest.param("ABP-123", ["ABP-123"], id="没有括号: 原样"),
        pytest.param("ABP-123（SBNS-012", ["ABP-123（SBNS-012"], id="括号不成对: 原样"),
        pytest.param("（SBNS-012）", ["（SBNS-012）"], id="只有括号没有前面的番号: 原样"),
    ],
)
def test_listed_numbers(text: str, expected: list[str]) -> None:
    assert listed_numbers(text) == expected


def test_actor_metadata_splits_bracketed_numbers_from_stored_snapshots() -> None:
    """库里存着的旧快照 (整串一个番号) 重新校验时也拆开, 作品比对对得上正号."""
    meta = ActorMetadata.model_validate(
        {"name": "テスト", "film_numbers": ["SBNR-012（SBNS-012）", "SBNS-012", "", "X-1"]}
    )
    assert meta.film_numbers == ["SBNR-012", "SBNS-012", "X-1"]
    assert expand_listed_numbers([]) == []


def test_bracketed_entry_on_a_page_yields_both_numbers() -> None:
    page = parse_page(_synthetic_page("2012/01/01 SBNR-012（SBNS-012）"))
    assert film_numbers_of(page.works) == ["SBNR-012（SBNS-012）"]  # 作品表保留原文; 拆分在 ActorMetadata 校验时做
    assert ActorMetadata(name="テスト", film_numbers=film_numbers_of(page.works)).film_numbers == [
        "SBNR-012",
        "SBNS-012",
    ]


_ACTOR = "https://seesaawiki.jp/w/sougouwiki/d/x"


def _shop_entry(url: str, title: str, cover: str = "", cast: str = "") -> str:
    """素人 / 企划演员页的一个条目: 商品链接、封面、可选的出演者行, 以空行结束."""
    image = f'<a href="{cover}" class="outlink"><img src="{cover}" border="0"/></a><br />\n' if cover else ""
    line = f"出演者：{cast}<br />\n" if cast else ""
    return f'<a href="{url}" class="outlink">{title}</a>　<a href="{_ACTOR}">(レーベル一覧)</a><br />\n{image}{line}<br />\n'


def _undated_page(*entries: str) -> str:
    return (
        '<div class="user-area"><div class="wiki-section-1"><div class="title-1"><h3>試験花子（しけんはなこ）</h3></div>'
        f'<div id="b" class="wiki-section-body-1">\n{"".join(entries)}</div></div></div>'
    )


_DMM = "http://www.dmm.co.jp/mono/dvd/-/detail/=/cid="
_COVER = "http://pics.dmm.co.jp/mono/movie/adult"

# (id, 商品链接, 封面, 期望番号)
_SHOP_CASES: list[tuple[str, str, str, list[str]]] = [
    ("DMM 门店码", f"{_DMM}118test109/", "", ["TEST-109"]),
    ("DMM 带下划线前缀", f"{_DMM}h_1605test029/", "", ["TEST-029"]),
    (
        "DMM 联盟跳转",
        "https://al.dmm.co.jp/?lurl=http%3A%2F%2Fwww.dmm.co.jp%2F-%2Fdetail%2F%3D%2Fcid%3Dtest788%2F",
        "",
        ["TEST-788"],
    ),
    ("MGS 商品页", "https://www.mgstage.com/product/product_detail/200TEST-1234/", "", ["200TEST-1234"]),
    ("MGS 月額", "http://www.mgstage.com/monthly/shiroutotv/video/TEST-2483/", "", ["TEST-2483"]),
    ("别的店退到封面地址", "https://shop.example/product/731178284", f"{_COVER}/test045/test045pl.jpg", ["TEST-045"]),
    ("别的店又没有 DMM 封面", "https://shop.example/product/cid=test045", "https://shop.example/1.jpg", []),
    ("DMM 女优页不是商品", "http://www.dmm.co.jp/mono/dvd/-/list/=/article=actress/id=1001/", "", []),
]


@pytest.mark.parametrize(
    ("url", "cover", "expected"), [case[1:] for case in _SHOP_CASES], ids=[case[0] for case in _SHOP_CASES]
)
def test_undated_layout_takes_numbers_from_shop_links(url: str, cover: str, expected: list[str]) -> None:
    works = parse_page(_undated_page(_shop_entry(url, "作品甲", cover))).works
    assert [work.number for work in works] == expected
    assert all(work.date == "" and work.title == "作品甲" for work in works)


def test_undated_layout_keeps_each_entry_with_its_own_cast() -> None:
    no_page = '<span style="color:gray">試験三子</span><small><a href="https://seesaawiki.jp/w/sougouwiki/e/add?pagename=x">?</a></small>'
    page = parse_page(
        _undated_page(
            _shop_entry(
                f"{_DMM}testa001/",
                "作品甲",
                f"{_COVER}/testa001/testa001pl.jpg",
                f'<a href="{_ACTOR}">試験花子</a>／{no_page}',
            ),
            _shop_entry("https://shop.example/1", "番号不明の作品"),
            _shop_entry(f"{_DMM}testb002/", "作品乙", "", "(みく)・(さや)／試験花子(りょうこ)・試験二子(えみり)"),
            _shop_entry(f"{_DMM}testa001/", "作品甲 再掲"),
        )
    )
    assert page.names == ["試験花子"]
    assert [(w.number, w.title, w.cast) for w in page.works] == [
        ("TESTA-001", "作品甲", ["試験花子", "試験三子"]),
        ("TESTB-002", "作品乙", ["試験花子", "試験二子"]),
    ]
    assert film_window_of(page.works) == (False, None)  # 有的条目认不出番号: 不能当作列全


def test_shop_links_are_ignored_when_the_page_lists_dated_numbers() -> None:
    entry = f'2020/01/02 TESTA-001<br />\n<a href="{_DMM}testa001/">作品甲</a><br />\n<br />\n'
    page = parse_page(_undated_page(entry, _shop_entry(f"{_DMM}testb002/", "関連商品")))
    assert [(w.date, w.number) for w in page.works] == [("2020/01/02", "TESTA-001")]


def test_costar_text_is_read_apart_from_the_cast_line() -> None:
    html = (
        '<html><body><div class="user-area"><h3>試験花子</h3><div class="wiki-section-body-1">'
        "2021/02/19 TSTA-123<br />テスト作品の標題<br />共演：山川三奈／海野二葉<br />"
        "2021/01/01 TSTA-122<br />別の標題<br />出演者：試験花子　共演女優：青空一花　計5名<br />"
        "2020/01/01 TSTA-121<br />夢の2人共演！の標題<br /></div></div></body></html>"
    )
    works = {w.number: w for w in parse_page(html).works}
    assert works["TSTA-123"].costars == ["山川三奈", "海野二葉"] and works["TSTA-123"].cast == []
    assert works["TSTA-122"].cast == ["試験花子", "青空一花"] and works["TSTA-122"].costars == []
    assert works["TSTA-121"].costars == []
    # 别人能当线索的: 条目里写的除页面主人以外的人, 出演者行和共演行都算
    clues = film_costars_of(list(works.values()), ["試験花子"])
    assert clues == {"TSTA-123": ["山川三奈", "海野二葉"], "TSTA-122": ["青空一花"]}


def test_q522_names_without_a_page_are_kept_in_work_entries() -> None:
    """(fork, Q522) 条目里还没有页面的人 (灰底 span 加「?」新建链接) 也要列出."""
    missing = (
        '<span style="color:gray">河合あい</span><small><a href="/sougouwiki/e/add?pagename=x">?</a></small>'
    )
    line = f'2019/01/01 ABC-001<br>タイトル<br>出演者：<a href="/sougouwiki/d/a">葵こはる</a>／{missing}<br>'
    (work,) = _parse_works(Selector(_synthetic_page(line)))
    assert work.cast == ["葵こはる", "河合あい"]
