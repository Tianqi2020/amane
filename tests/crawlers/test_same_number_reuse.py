"""(fork) 同一个番号被不同片商 / 不同年代复用 (SKSK-001 / SKSK-003 / BUG-004 / BUG-023 / ABF-076 / ABF-083).

用户原话: 「这几个都是取了同番号的另外一部视频（的信息）了，为什么没有去看别的同名番号的影片长度呢？」
各站要收集这个番号的全部条目, 用文件实测片长 + 文件名 / 目录名里对得上的片商 / 厂牌 / 系列名挑那一部; 挑不出不写入.
夹具里的片长 / 片商 / 年份 / 目录名都取自开发库与各站的真实页面 (2026-12-17).
"""

from __future__ import annotations

import datetime
import gzip
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest

from amane.crawlers.base import Crawler, CrawlerProfile
from amane.crawlers.editions import strip_edition_markers
from amane.crawlers.http import HttpClient, RequestError
from amane.crawlers.models import FetchOptions, FileDuration, MediaMetadata, SearchHint, SearchQuery
from amane.crawlers.r18dev.repository import select_row_film, several_films
from amane.crawlers.same_number import Candidate, norm_text, path_years, select_by_evidence, undecided_scope
from amane.crawlers.sites.dmm import DmmCrawler
from amane.crawlers.sites.javbus import JavBusCrawler
from amane.enums import SiteName
from amane.net.errors import FailureKind, RequestFailure

_FIXTURES = Path(__file__).parent / "fixtures"
_LIB = "\\\\192.168.1.20\\Emby\\100_示例系列\\"


def _file(minutes: float) -> FileDuration:
    """开发版的片长核对容差: 10% 与 5 分取大."""
    return FileDuration(minutes * 60, tolerance_percent=10.0, tolerance_minutes=5.0)


def _not_found(url: str) -> RequestError:
    return RequestError(url, RequestFailure(kind=FailureKind.HTTP_STATUS, status=404, message="HTTP 404"))


def _client() -> MagicMock:
    """总闸放行的假客户端 (没有账号停用 / 预算 / 登录熔断)."""
    client = MagicMock(spec=HttpClient)
    client.access_gate = None
    client.login_circuit_open.return_value = False
    return client


def _gz(*parts: str) -> str:
    return gzip.decompress((_FIXTURES.joinpath(*parts)).read_bytes()).decode("utf-8")


# ---------------------------------------------------------------- 挑片规则 (select_by_evidence)


def _c(key: str, runtime: int, maker: str, year: int, *, clue: bool = False, hint: bool = False) -> Candidate:
    return Candidate(key=key, runtime=runtime, maker=maker, year=year, path_clue=clue, hint_match=hint)


def test_sksk003_dmm_families_pick_the_sukesuke_2019_film() -> None:
    """文件 141.98 分, 目录 SUKESUKE#: AVS 2013 (114 分) / AVS 再版 2015 (115 分) / SUKESUKE 2019 (140 分). 片长分得开, 选 118sksk003."""
    cands = [
        _c("33sksk00003", 114, "avscollectors", 2013),
        _c("337sksk003", 115, "avscollectors", 2015),
        _c("118sksk003", 140, "sukesuke", 2019, clue=True),
    ]
    assert select_by_evidence(cands, _file(141.98113333333333)).key == "118sksk003"


def test_sksk001_picks_the_130_minute_film_for_a_126_minute_file() -> None:
    cands = [
        _c("33sksk00001", 104, "avs", 2013),
        _c("337sksk001", 105, "avs", 2016),
        _c("118sksk001", 130, "sukesuke", 2019),
    ]
    assert select_by_evidence(cands, _file(126.58553333333333)).key == "118sksk001"


@pytest.mark.parametrize(
    ("minutes", "old", "new"),
    [
        (130.15481666666668, ("bug023", 120, "奉行", 2008), ("h_918bug023", 131, "バミューダ", 2018)),
        (130.5066, ("bug004", 120, "奉行", 2007), ("h_859bug004", 130, "バミューダ", 2014)),
    ],
    ids=["BUG-023", "BUG-004"],
)
def test_bug_numbers_pick_the_goldbug_film(minutes: float, old: tuple, new: tuple) -> None:
    """旧片 120 分也在容差内 (容差 12 分), 但片长分得开: 选ゴールドバグ的那部."""
    cands = [_c(old[0], old[1], old[2], old[3]), _c(new[0], new[1], new[2], new[3])]
    assert select_by_evidence(cands, _file(minutes)).key == new[0]


def test_only_candidate_in_tolerance_is_not_enough_when_another_film_is_almost_as_close() -> None:
    """ABF-076: 文件 149.5 分, 2014 年映天 162 分 (差 12.5, 在容差内) 对 2024 年プレステージ 135 分 (差 14.5, 刚出容差). 分不开:
    以前「容差内只有一部就选它」取了旧片; 现在没有别的线索就未定."""
    cands = [_c("436abf00076", 162, "45061", 2014), _c("118abf076", 135, "40136", 2024)]
    selection = select_by_evidence(cands, _file(149.53328333333332))
    assert selection.ambiguous and selection.key is None


def test_abf076_folder_named_after_the_series_decides() -> None:
    cands = [_c("436abf00076", 162, "45061", 2014), _c("118abf076", 135, "40136", 2024, clue=True)]
    selection = select_by_evidence(cands, _file(149.53328333333332))
    assert selection.key == "118abf076" and selection.basis == "path_clue"


def test_abf083_duration_beats_a_folder_clue_that_points_elsewhere() -> None:
    """ABF-083: 文件 153.3 分贴近 2015 年旧片 (150 分), 目录「絶对忠実秘書」指向 2024 年新片 (120 分): 线索与片长打架时以实测片长为准
    (旧 NFO 不再有资格压过片长, 用户 12-19 定); 条目线索 (hint) 也不能把它翻过来."""
    old = _c("436abf00083", 150, "45061", 2015)
    new = _c("118abf083", 120, "40136", 2024, clue=True, hint=True)
    selection = select_by_evidence([old, new], _file(153.25596666666667))
    assert selection.key == "436abf00083" and not selection.ambiguous


def test_abf084_extended_file_closest_and_entry_hint_agree() -> None:
    """ABF-084: 文件 155.8 分 (MGS 加长版) 对 2024 年通販 140 分 / 2015 年旧片 120 分, 都不在容差内;
    最接近的那部又是条目线索 (2024 年) 指向的, 选它. 没有条目线索时未定."""
    old = _c("436abf00084", 120, "45061", 2015)
    new = _c("118abf084", 140, "40136", 2024, hint=True)
    selection = select_by_evidence([old, new], _file(155.8))
    assert selection.key == "118abf084" and selection.basis == "hint_with_duration"
    assert select_by_evidence([old, _c("118abf084", 140, "40136", 2024)], _file(155.8)).ambiguous


def test_no_film_matches_and_no_clue_is_undecided() -> None:
    """同号两部不同的片, 片长都对不上文件 (都差很远): 不写入任何一部 (以前照原排序取第一条)."""
    cands = [_c("a", 60, "x", 2010), _c("b", 200, "y", 2020)]
    assert select_by_evidence(cands, _file(130)).ambiguous


def test_path_year_is_a_clue_only_when_it_matches_exactly_one_film() -> None:
    assert path_years("S:/AV/SKSK-003 (2019)/SKSK-003.mp4") == {2019}
    assert path_years(_LIB + "SUKESUKE#\\SKSK-003\\SKSK-003.mp4") == frozenset()  # 库目录名 / IP 段都不是年份
    cands = [
        Candidate("old", 162, "m1", 2014, year_clue=False),
        Candidate("new", 135, "m2", 2024, year_clue=True),
    ]
    assert select_by_evidence(cands, _file(149.5)).key == "new"


# ---------------------------------------------------------------- DMM: 真实检索页与商品页 (SKSK-003)

_DIGITAL_33 = MediaMetadata.model_validate(
    {  # 开发库 dmm 快照 (2026-12-15, 33sksk00003) 的主要字段
        "number": "SKSK-003",
        "title": "スケ透け挑発物語 第三話 森ななこ",
        "runtime": 114,
        "studio": "AVS collector’s",
        "publisher": "琢斗",
        "series": "スケ透け挑発物語",
        "release": "2013-10-25",
        "actors": ["森ななこ"],
        "directors": ["渡辺琢斗"],
        "external_id": "https://video.dmm.co.jp/av/content/?id=33sksk00003",
    }
)


def _sksk_crawler() -> tuple[DmmCrawler, list[str]]:
    pages = {
        "cid=118sksk003": _gz("dmm", "mono_118sksk003.html.gz"),
        "cid=337sksk003": _gz("dmm", "mono_337sksk003.html.gz"),
        "cid=33sksk003/": _gz("dmm", "mono_33sksk003.html.gz"),
    }
    client = AsyncMock(spec=HttpClient)
    requested: list[str] = []

    async def get_html(url: str, **_: object) -> str:
        requested.append(url)
        if "/search/" in url:
            return _gz("dmm", "search_sksk00003.html.gz")
        for key, html in pages.items():
            if key in url:
                return html
        raise _not_found(url)

    client.get_html.side_effect = get_html
    crawler = DmmCrawler(client)

    async def digital(url: str, _cookies: object) -> MediaMetadata | None:
        requested.append(url)
        return _DIGITAL_33 if "33sksk00003" in url else None

    crawler._scrape_digital = digital  # type: ignore[method-assign]
    return crawler, requested


@pytest.mark.asyncio
async def test_dmm_sksk003_looks_past_the_first_digital_page_and_its_mono_partner() -> None:
    """检索结果: 配信 33sksk00003 (AVS 114 分) 排第一、它有同号通販页 33sksk003 可合并; SUKESUKE 的 118sksk003 (140 分) 排第四.
    以前有通販页可合并就不按片长挑, 取了 AVS 那部; 现在每个商品家族各看一个, 按文件 142 分选 118sksk003, AVS 的商品不再合并进来."""
    crawler, requested = _sksk_crawler()
    query = SearchQuery("SKSK-003", file_path=_LIB + "SUKESUKE#\\SKSK-003\\SKSK-003.mp4", file_duration=_file(141.98))
    meta = await crawler.fetch(query)
    assert meta is not None
    assert meta.runtime == 140 and meta.studio == "SUKESUKE" and meta.release == "2019-06-07"
    assert [a.name for a in meta.actors] == ["森下美怜"]
    assert "スケ透け" not in (meta.title or "")
    assert not any("33sksk" in url for url in [*meta.thumb_urls, *meta.poster_urls, *meta.extrafanart])
    # 判为另一部片的家族不再抓来合并. 廉价再发版探测 (``_regular_before_reissue``, PR 288) 会把同号通販页各抓一次排序,
    # 所以 33sksk003 可能被探测抓一次 (本次抓取内缓存复用), 但不会为合并再抓, 内容也不进结果 (见上面的图片断言).
    assert sum("cid=33sksk003/" in url for url in requested) <= 1


@pytest.mark.asyncio
async def test_dmm_sksk003_without_file_duration_keeps_the_search_order() -> None:
    crawler, _ = _sksk_crawler()
    meta = await crawler.fetch(SearchQuery("SKSK-003"))
    assert meta is not None and meta.studio == "AVS collector’s"


# ---------------------------------------------------------------- r18.dev: 镜像里的真实行 (ABF-076 / ABF-083 / SKSK-003)


def _row(cid: str, service: str, runtime: int, released: str, maker: int, series: int | None, title: str = "") -> dict:
    return {
        "content_id": cid,
        "service_code": service,
        "runtime_mins": runtime,
        "release_date": datetime.date.fromisoformat(released),
        "maker_id": maker,
        "series_id": series,
        "title_ja": title,
    }


_ABF076 = [
    _row("436abf00076", "digital", 162, "2014-09-19", 45061, 209070),
    _row("118abf076", "mono", 135, "2024-02-23", 40136, 4472680, "全裸と日常 vol.01 河合あすな"),
]
_ABF083 = [
    _row("436abf00083", "digital", 150, "2015-05-01", 45061, 209070),
    _row("118abf083", "mono", 120, "2024-03-08", 40136, 4494664, "絶対忠実秘書 鈴村あいり"),
]
_NAMES_ABF = {  # 镜像 derived_maker / derived_series 的名字
    "436abf00076|digital": ["映天", "Eiten", "Perverted Girls Dedicated Blowjob Girl"],
    "118abf076|mono": ["プレステージ", "Prestige", "ABSOLUTELY FANTASIA", "全裸と日常", "河合あすな"],
    "436abf00083|digital": ["映天", "Eiten", "Perverted Girls Dedicated Blowjob Girl"],
    "118abf083|mono": ["プレステージ", "Prestige", "ABSOLUTELY FANTASIA", "絶対忠実秘書", "鈴村あいり"],
}


def test_r18dev_abf076_picks_the_2024_prestige_row_by_folder_name() -> None:
    assert several_films(_ABF076)
    selection = select_row_film(
        _ABF076, _file(149.53328333333332), None, _NAMES_ABF, _LIB + "全裸と日常\\ABF-076\\ABF-076.mp4"
    )
    assert selection.key == "118abf076|mono"
    # 没有目录线索时 (以前): 162 分的旧片是容差内唯一一部, 被选中. 现在分不开就未定.
    assert select_row_film(_ABF076, _file(149.53328333333332), None).ambiguous


def test_r18dev_abf083_duration_wins_over_folder_clue() -> None:
    path = _LIB + "絶対忠実秘書\\ABF-083\\ABF-083.mp4"
    nearest = min(_ABF083, key=lambda r: abs((r.get("runtime_mins") or 0) * 60 - 153.25596666666667 * 60))
    for hint in (None, SearchHint(year=2024, studio="PRESTIGE")):
        selection = select_row_film(_ABF083, _file(153.25596666666667), hint, _NAMES_ABF, path)
        assert selection.key == f"{nearest['content_id']}|{nearest['service_code']}"


def test_r18dev_abf083_decisive_hint_from_the_cross_site_majority_picks_the_2024_row() -> None:
    """其它站的多数一致指向 2024 年那部 (它在 MGS 有 150 分的加长版, 本站只有 120 分): 带 ``decisive`` 线索时压过片长."""
    hint = SearchHint(year=2024, studio="PRESTIGE", decisive=True)
    selection = select_row_film(_ABF083, _file(153.25596666666667), hint)
    assert selection.key == "118abf083|mono" and selection.basis == "consensus"
    # 线索不是 decisive 时仍按片长
    plain = select_row_film(_ABF083, _file(153.25596666666667), SearchHint(year=2024))
    assert plain.key == "436abf00083|digital"


def test_r18dev_sksk003_picks_the_142_minute_digital_row() -> None:
    rows = [
        _row("33sksk003", "mono", 115, "2013-10-25", 40077, 208317),
        _row("33sksk00003", "digital", 114, "2013-10-25", 40077, 208317),
        _row("118sksk00003", "digital", 142, "2019-06-07", 40136, 221571),
        _row("118sksk003", "mono", 140, "2019-06-07", 40136, 221571),
    ]
    assert select_row_film(rows, _file(141.98113333333333), None).key == "118sksk00003|digital"


# ---------------------------------------------------------------- javbus: 真实检索页 (existmag=all 才列出 2019 年那部)


def test_javbus_asks_for_entries_without_magnets() -> None:
    assert JavBusCrawler(AsyncMock(spec=HttpClient)).cookies.get("existmag") == "all"


@pytest.mark.asyncio
async def test_javbus_lists_every_same_number_entry_and_picks_by_duration() -> None:
    client = _client()

    async def get_html(url: str, **_: object) -> str:
        if "/search/" in url:
            return _gz("javbus", "search_SKSK-003.html.gz")
        raise _not_found(url)

    client.get_html = AsyncMock(side_effect=get_html)
    crawler = JavBusCrawler(client)
    urls = await crawler._search_all(SearchQuery("SKSK-003"))
    assert urls == ["https://www.javbus.com/SKSK-003_2019-06-07", "https://www.javbus.com/SKSK-003_2013-10-21"]

    films = {
        urls[0]: MediaMetadata(number="SKSK-003", runtime=142, studio="SUKESUKE", release="2019-06-07"),
        urls[1]: MediaMetadata(number="SKSK-003", runtime=114, studio="AVScollector’s", release="2013-10-21"),
    }

    async def scrape(url: str, _options: object = None) -> MediaMetadata | None:
        return films[url]

    crawler._scrape = scrape  # type: ignore[method-assign]
    # 站内排序反过来 (旧片在前) 也一样按片长挑.
    crawler._search_all = AsyncMock(return_value=[urls[1], urls[0]])  # type: ignore[method-assign]
    meta = await crawler.fetch(SearchQuery("SKSK-003", file_duration=_file(141.98)))
    assert meta is not None and meta.runtime == 142


# ---------------------------------------------------------------- 通用来源: 收集全部同号条目 / 已知地址回退


class _TwoFilms(Crawler):
    picks_by_file_evidence: ClassVar[bool] = True

    def __init__(self, films: dict[str, MediaMetadata], known: str | None = None) -> None:
        super().__init__(_client())
        self.films = films
        self.scraped: list[str] = []

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(name=SiteName.JAVDB, base_url="https://x.test", reuse_known_url=True)

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return next(iter(self.films))

    async def _search_all(self, query: SearchQuery, options: FetchOptions | None = None) -> list[str]:
        return list(self.films)

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        self.scraped.append(url)
        return self.films[url]


_OLD = MediaMetadata(number="BUG-023", runtime=120, studio="奉行", release="2008-08-13", title="SHEMALES FUCK×4")
_NEW = MediaMetadata(number="BUG-023", runtime=131, studio="バミューダ", release="2018-12-21", title="金粉令嬢")


@pytest.mark.asyncio
async def test_generic_source_compares_every_same_number_entry() -> None:
    crawler = _TwoFilms({"https://x.test/old": _OLD, "https://x.test/new": _NEW})
    meta = await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(130.15)))
    assert meta is not None and meta.studio == "バミューダ"
    assert crawler.scraped == ["https://x.test/old", "https://x.test/new"]


@pytest.mark.asyncio
async def test_generic_source_undecided_writes_nothing_and_reports() -> None:
    crawler = _TwoFilms({"https://x.test/old": _OLD, "https://x.test/new": _NEW})
    with undecided_scope() as notes:
        meta = await crawler.fetch(SearchQuery("BUG-023", file_duration=_file(125.5)))
    assert meta is None
    assert [n["site"] for n in notes] == ["javdb"]
    assert len(notes[0]["differences"]) == 2


@pytest.mark.asyncio
async def test_known_url_of_the_other_film_falls_back_to_search() -> None:
    """旧快照记的地址是另一部片 (片长对不上文件): 不直接复用, 回到检索在全部同号条目里重新挑."""
    crawler = _TwoFilms({"https://x.test/old": _OLD, "https://x.test/new": _NEW})
    meta = await crawler.fetch(
        SearchQuery("BUG-023", file_duration=_file(130.15)), FetchOptions(known_url="https://x.test/old")
    )
    assert meta is not None and meta.studio == "バミューダ"


def test_folder_clue_does_not_beat_the_duration_when_the_clued_film_is_far_off() -> None:
    """目录线索与旧 NFO 线索都来自旧 MDCx, 不是独立证据: 它们指向的那部片长与文件差得很远 (总集编对单体) 时, 不能压过片长."""
    near = _c("436abc00001", 150, "45061", 2015)
    far = _c("118abc001", 20, "40136", 2024, clue=True, hint=True)  # 20 分对 153 分: 差很远
    selection = select_by_evidence([near, far], _file(153.26))
    assert selection.key == "436abc00001"


def test_several_films_without_any_runtime_are_undecided_even_with_folder_or_year_clue() -> None:
    """同号几部不同的片都没有片长: 未定. 目录名 / 路径年份来自旧软件按旧刮削结果起的名 (与旧 NFO 同源), 不能单独定片."""
    a = Candidate(key="a", runtime=None, maker="m1", year=2015)
    for path_clue, year_clue in ((False, False), (True, False), (False, True)):
        b = Candidate(key="b", runtime=None, maker="m2", year=2024, path_clue=path_clue, year_clue=year_clue)
        undecided = select_by_evidence([a, b], _file(120))
        assert undecided.ambiguous and undecided.key is None and {c.key for c in undecided.candidates} == {"a", "b"}


def test_folder_clue_cannot_decide_when_no_candidate_is_within_tolerance() -> None:
    """没有任何候选在片长容差内时, 目录名 / 年份线索不能单独定片; 两部都差得不远、分不出就未定."""
    a = Candidate(key="a", runtime=88, maker="m1", year=2015)
    b = Candidate(key="b", runtime=84, maker="m2", year=2024, path_clue=True, year_clue=True)
    selection = select_by_evidence([a, b], _file(120))
    assert selection.key is None and selection.ambiguous


def test_path_clue_matches_one_folder_name_not_the_joined_path() -> None:
    """线索只在单个目录名 / 文件名里找: 前一个目录名的结尾加上下一个的开头拼出的名字不算; 纯假名的名字至少 4 个字符."""
    from amane.crawlers.same_number import names_clue, path_segments

    # 「ゴールド」「バグ」两个目录名拼在一起才是「ゴールドバグ」: 不算出现.
    assert not names_clue(["ゴールドバグ"], path_segments("S:/ゴールド/バグ/BUG-023.mp4"))
    assert names_clue(["ゴールドバグ"], path_segments("S:/ゴールドバグ/BUG-023.mp4"))
    # 纯假名的名字: 3 个字符不够, 4 个才算; 带汉字的名字 3 个字符就行.
    assert not names_clue(["さくら"], path_segments("S:/さくらの庭/X-1.mp4"))
    assert names_clue(["さくらん"], path_segments("S:/さくらん/X-1.mp4"))
    assert names_clue(["桜花園"], path_segments("S:/桜花園/X-1.mp4"))


@pytest.mark.asyncio
async def test_node_undecided_scopes_do_not_leak_into_each_other() -> None:
    """D: 同一站的几个语言节点并发取数, 各自只看自己报的「未定」; 结束后并回外层列表."""
    import asyncio

    from amane.crawlers.same_number import node_undecided_scope, report_undecided

    async def node(report: bool) -> bool:
        with node_undecided_scope() as seen:
            await asyncio.sleep(0)
            if report:
                report_undecided("dmm", [Candidate("a", 1)], None)
            await asyncio.sleep(0)
            return any(n["site"] == "dmm" for n in seen)

    with undecided_scope() as outer:
        flags = await asyncio.gather(node(True), node(False), node(False))
    assert flags == [True, False, False]
    assert len(outer) == 1


@pytest.mark.parametrize(("other", "key"), [("題 出演者", "b"), ("別の題 出演者", None)])
def test_q566_edition_only_entries_pick_the_closest_runtime(other: str, key: str | None) -> None:
    """(fork) 同番号条目只差版次附注 (片商写法不同也算): 选片长最接近的; 标题本身不同的仍未定."""
    title = norm_text(strip_edition_markers("題 出演者 （ブルーレイディスク） 生写真3枚付き"))
    cands = [
        Candidate("a", 150, maker="moodyz", year=2025, title=title),
        Candidate("b", 146, maker="ムーディーズ", year=2025, title=norm_text(other)),
    ]
    assert select_by_evidence(cands, _file(146.4)).key == key
