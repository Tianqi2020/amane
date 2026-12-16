"""片商 / 发行商的复合写法 (「品牌/上级」「品牌（中间/上级）」) 入库前拆分."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.maker_composite import MakerLexicon, normalize_makers, parse_composite
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import MetadataField, SiteName
from tests.aggregate.test_engine import MockCrawler

DMM, BUS, LIB = SiteName.DMM, SiteName.JAVBUS, SiteName.JAVLIBRARY


@pytest.mark.parametrize(
    ("name", "brand", "parent", "middle"),
    [
        ("パコパコ団とゆかいな仲間たち/妄想族", "パコパコ団とゆかいな仲間たち", "妄想族", None),
        ("HALENTINO /Daydream Tribe", "HALENTINO", "Daydream Tribe", None),
        ("ゴールドバグ（バミューダ/妄想族）", "ゴールドバグ", "妄想族", "バミューダ"),
        ("夢幻（姦乱者／妄想族）", "夢幻", "妄想族", "姦乱者"),
        (".WorKs/FALENO TUBE", ".WorKs", "FALENO TUBE", None),
    ],
)
def test_parse_composite(name: str, brand: str, parent: str, middle: str | None) -> None:
    parsed = parse_composite(name)
    assert parsed is not None
    assert (parsed.brand, parsed.parent, parsed.middle) == (brand, parent, middle)


@pytest.mark.parametrize("name", ["VIVID（ドリームチケット）", "FALENO TUBE", "AC/D", "A/B/C", "", None, "x（y）/z"])
def test_parse_not_composite(name: str | None) -> None:
    assert parse_composite(name) is None


def _meta(studio: str | None = None, publisher: str | None = None) -> MediaMetadata:
    return MediaMetadata(number="X-1", title="t", studio=studio, publisher=publisher)


def test_split_by_hub_and_standalone_lexicon() -> None:
    lexicon = MakerLexicon.build(["A社/妄想族", "B社/妄想族", "FALENO TUBE"])
    both = normalize_makers(
        {
            "dmm": _meta("パコパコ団/妄想族", "パコパコ団/妄想族"),
            "x": _meta(".WorKs/FALENO TUBE", ".WorKs/FALENO TUBE"),
        },
        lexicon,
    )
    assert (both.views["dmm"].studio, both.views["dmm"].publisher) == ("妄想族", "パコパコ団")  # type: ignore[union-attr]
    assert (both.views["x"].studio, both.views["x"].publisher) == ("FALENO TUBE", ".WorKs")  # type: ignore[union-attr]
    assert both.note("dmm", MetadataField.STUDIO) == "composite_split:dmm"


def test_split_by_same_film_evidence_only() -> None:
    result = normalize_makers({"dmm": _meta("ブランド/上級社", "ブランド/上級社"), "lib": _meta("ブランド")}, None)
    assert result.views["dmm"].studio == "上級社"  # type: ignore[union-attr]


def test_unsure_is_kept_not_split() -> None:
    """AC/DC 这类正名: 没有任何佐证就不拆, 并记为没能确认."""
    lexicon = MakerLexicon.build(["ほかの社", "AC/DC"])
    result = normalize_makers({"dmm": _meta("ACDC/ロック社")}, lexicon)
    assert result.views["dmm"].studio == "ACDC/ロック社"  # type: ignore[union-attr]
    assert ("dmm", MetadataField.STUDIO) in result.unsure


def test_lexicon_single_brand_parent_is_not_hub() -> None:
    assert MakerLexicon.build(["A社/甲社", "A社/甲社"]).parents == frozenset()


@pytest.mark.asyncio
async def test_aggregate_splits_and_notes_and_keeps_snapshot() -> None:
    routes = defaultdict(lambda: [DMM, BUS])
    crawlers = {
        str(DMM): MockCrawler(_meta("バミューダ/妄想族", "ゴールドバグ（バミューダ/妄想族）")),
        str(BUS): MockCrawler(_meta("バミューダ/妄想族", "ゴールドバグ")),
    }
    lexicon = MakerLexicon.build(["A社/妄想族", "B社/妄想族"])
    result = await aggregate(SearchQuery("X-1"), crawlers, routes, maker_lexicon=lexicon)
    assert result.metadata.studio == "妄想族"
    assert result.metadata.publisher == "ゴールドバグ"
    assert "composite_split:dmm" in result.field_notes["studio"]
    assert result.raw[str(DMM)]["studio"] == "バミューダ/妄想族"  # 原始快照保留原值


@pytest.mark.asyncio
async def test_series_never_taken_from_local_nfo_but_rescue_series_is() -> None:
    """系列不取旧 NFO: 链上只有旧 NFO 有系列时留空."""
    routes = defaultdict(lambda: [DMM, SiteName.LOCAL_NFO])
    crawlers = {
        str(DMM): MockCrawler(MediaMetadata(number="X-1", title="t")),
        str(SiteName.LOCAL_NFO): MockCrawler(MediaMetadata(number="X-1", title="t", series="(自定义)旧系列")),
    }
    result = await aggregate(SearchQuery("X-1"), crawlers, routes)
    assert result.metadata.series in (None, "")
    assert "series" not in result.field_sources
    assert result.raw[str(SiteName.LOCAL_NFO)]["series"].endswith("旧系列")  # 原始快照保留


@pytest.mark.asyncio
async def test_persist_layer_splits_rule_target_composite(repo) -> None:
    """规则别名的目标是 DMM 复合写法时, 落库前再拆一次."""
    from amane.db.models import Metadata
    from amane.db.repos.facet_helpers import split_composite_makers

    async with repo._session() as session:
        session.add(Metadata(number="A-1", title="t", studio="B社/妄想族", publisher="B社/妄想族"))
        session.add(Metadata(number="A-2", title="t", studio="C社/妄想族", publisher="C社/妄想族"))
        await session.flush()
        meta = Metadata(number="A-3", title="t", studio="パコ団/妄想族", publisher="パコ団/妄想族")
        await split_composite_makers(session, meta)
        assert (meta.studio, meta.publisher) == ("妄想族", "パコ団")
        keep = Metadata(number="A-4", title="t", studio="ACDC/ロック社", publisher=None)
        await split_composite_makers(session, keep)
        assert keep.studio == "ACDC/ロック社"
