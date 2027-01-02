"""(fork) 来源交叉核对与取值: Q316、Q409、Q533、Q284 的验收用例."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.cover_rescue import rescue_cover
from amane.aggregate.release_dates import DateSource, pick_dates
from amane.aggregate.series_gate import SeriesCensus, build_series_gate
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.crawlers.sites.avbase import verified_stills
from amane.enums import MetadataField
from tests.aggregate.test_cover_rescue import GONE, NUMBER, OTHER, Retry, _cover_only, _result
from tests.aggregate.test_engine import MockCrawler


@pytest.mark.asyncio
async def test_q316_discarded_source_takes_its_link_and_number_along() -> None:
    """Q316: 聚合时照记过链接与编号的来源, 封面回合判成另一部片后不能还挂在结果里."""
    result = await _result()
    result.metadata.source_urls.update({"javdatabase": "https://example.test/wrong", "dmm": "https://example.test/own"})
    result.metadata.external_ids["javdatabase"] = "wrong-1"
    wrong = MockCrawler(_cover_only(["別人"], [OTHER]))

    await rescue_cover(
        SearchQuery(NUMBER),
        {"javdatabase": wrong},  # type: ignore[dict-item]
        result,
        sites=["javdatabase"],
        attempted=[GONE],
        retry=Retry(set()),
    )

    assert "javdatabase" not in result.metadata.source_urls
    assert "javdatabase" not in result.metadata.external_ids
    assert result.metadata.source_urls["dmm"] == "https://example.test/own"


@pytest.mark.parametrize("maker", ["gloryquest", "nagae"])
def test_q409_dmm_date_wins_over_a_lone_maker_page(maker: str) -> None:
    """Q409 (清单 A-08): 片商官网排最前、只它一家写这一天时, 实体发售日取 DMM 页面的."""
    picked = pick_dates([DateSource(maker, "2024-01-16"), DateSource("dmm", "2024-01-23", "2024-01-13")])
    assert picked.physical == ("2024-01-23", "dmm")


def test_q409_maker_date_stays_when_another_site_writes_the_same_day() -> None:
    picked = pick_dates(
        [DateSource("nagae", "2024-01-16"), DateSource("javlibrary", "2024-01-16"), DateSource("dmm", "2024-01-23")]
    )
    assert picked.physical == ("2024-01-16", "nagae")


def test_q409_without_dmm_the_day_written_by_most_groups_wins_over_source_order() -> None:
    """Q409 (清单 E-10): 不单凭取值顺序取第一个."""
    picked = pick_dates(
        [
            DateSource("javdb", "2016-11-13"),
            DateSource("sougouwiki_film", "2016-11-19"),
            DateSource("r18dev:jp", None, "2016-11-19"),
            DateSource("avbase", None, None, "2016-11-19"),
        ]
    )
    assert picked.physical == ("2016-11-19", "sougouwiki_film")


def test_q409_two_sources_200_days_apart_go_to_review() -> None:
    picked = pick_dates([DateSource("javlibrary", "2020-01-01"), DateSource("javdb", "2020-07-19")])
    assert picked.review is not None and picked.review.others == {"javdb": "2020-07-19"}


def test_q409_lone_third_party_series_without_official_backing_is_not_taken() -> None:
    gate = build_series_gate([("javdb", "系列甲")], titles=["別の片名"], tags=[], census=SeriesCensus(), number="X-1")
    assert gate.allowed == set()


_TITLE = "夫婦人質事件 朝昼晩とマ○コが擦り切れるまで犯かれ続けた妻"
_RIGHT = "夫婦人質事件 朝昼晩とマ○コが擦り切れるまで犯され続けた妻"


async def _title_of(titles: dict[str, str]) -> str | None:
    crawlers = {
        site: MockCrawler(
            MediaMetadata(number="NSPS-861", title=title, release="2019-01-07", runtime=120, studio="ながえスタイル")
        )
        for site, title in titles.items()
    }
    result = await aggregate(SearchQuery("NSPS-861"), crawlers, defaultdict(lambda: list(crawlers)))  # type: ignore[arg-type]
    return result.metadata.title


@pytest.mark.asyncio
async def test_q409_maker_title_typo_is_corrected_by_two_other_sources() -> None:
    title = await _title_of({"nagae": _TITLE, "javbus": f"{_RIGHT} 凛音とうか", "javstash": f"{_RIGHT} 凛音とうか"})
    assert title == _RIGHT


@pytest.mark.parametrize(
    "others",
    [
        {"javbus": _RIGHT},  # 只有一个别的来源
        {"javbus": _RIGHT, "javstash": _RIGHT, "javdb": _TITLE},  # 有站照官网写
        {"javbus": _TITLE.replace("妻", "嫁"), "javstash": _RIGHT},  # 别的来源说法不一
    ],
)
@pytest.mark.asyncio
async def test_q409_maker_title_is_kept_without_an_agreed_correction(others: dict[str, str]) -> None:
    assert await _title_of({"nagae": _TITLE, **others}) == _TITLE


@pytest.mark.asyncio
async def test_q533_library_site_title_loses_the_bluray_marker() -> None:
    crawlers = {"javlibrary": MockCrawler(MediaMetadata(number="MIDE-390", title="題名 （ブルーレイディスク）"))}
    result = await aggregate(
        SearchQuery("MIDE-390"),
        crawlers,  # type: ignore[arg-type]
        defaultdict(lambda: list(crawlers), {MetadataField.TITLE: ["javlibrary"]}),
    )
    assert result.metadata.title == "題名"


def test_q284_duga_stills_are_verified_by_matching_content() -> None:
    """Q284 (NCAC-116): DUGA 编号核不上番号, 但标题、片商、时长与番号核得上的 FANZA 商品一致, 剧照可用."""

    def product(source: str, product_id: str, samples: list[str]) -> dict[str, object]:
        return {
            "source": source,
            "product_id": product_id,
            "title": "令嬢市場 女体に群がる獣たち…",
            "maker": {"name": "新世紀文藝社"},
            "iteminfo": {"volume": "301"},
            "sample_image_urls": [{"l": url} for url in samples],
        }

    stills = ["https://pic.duga.jp/unsecure/shinseiki/0098/cap/0001.jpg"]
    products = [product("fanza", "h_1275ncac116", []), product("duga", "shinseiki-0098", stills)]
    assert verified_stills(products, "NCAC-116") == stills
