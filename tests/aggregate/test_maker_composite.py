"""片商 / 发行商的复合写法 (「品牌/上级」「品牌（中间/上级）」) 入库前拆分."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.maker_composite import MakerLexicon, _key, normalize_makers, parse_composite
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.db.maker_lexicon import composite_roundtrip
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


PAIRS = (
    [(f"社{i}/妄想族", f"Co{i}/Mousouzoku") for i in range(6)]
    + [(f"局{i}/妄想族", f"Co{i}/Daydreamers") for i in range(3)]
    + [
        ("他社/妄想族", "Ta Co/HERO"),
        ("甲社/妄想族", "Kou Co/Daydream Tribe"),
        ("乙社/妄想族", "Otsu Co/Daydream Tribe"),
    ]
)


def test_canonical_parent_unified_by_dominant_spelling() -> None:
    lexicon = MakerLexicon.build([], PAIRS)
    assert lexicon.canonical[_key("妄想族")] == "Mousouzoku"
    assert lexicon.canonical[_key("Daydreamers")] == "Mousouzoku"
    assert _key("HERO") not in lexicon.canonical  # 只出现一次: 不当同一家


@pytest.mark.asyncio
async def test_dmm_japanese_composite_ends_as_single_english_parent() -> None:
    """DMM 的日文复合值没有整条规则时, 拆出的上级按库内统一成同一个英文写法 (同一家公司只剩一个写法)."""
    from tests.aggregate.test_engine import _rule_loader, _rules

    routes = defaultdict(lambda: [DMM])
    crawlers = {str(DMM): MockCrawler(_meta("新社/妄想族", "新社/妄想族"))}
    lexicon = MakerLexicon.build(["A社/妄想族", "B社/妄想族"], PAIRS)
    result = await aggregate(
        SearchQuery("X-1"), crawlers, routes, maker_lexicon=lexicon, load_rules=_rule_loader(_rules())
    )
    assert result.metadata.studio == "Mousouzoku"
    assert result.metadata.publisher == "新社"
    assert any(n.startswith("composite_parent:") for n in result.field_notes["studio"])


@pytest.mark.asyncio
async def test_whole_name_rule_applies_before_split() -> None:
    """复合名有整条规则 (英文映射) 时先套规则; 目标是复合写法就再按口径拆, 上级仍统一."""
    from amane.db.facet_rules import RuleEntry
    from amane.db.models import FacetRuleAction
    from tests.aggregate.test_engine import _rule_loader, _rules

    rules = _rules(
        {
            ("studio", "新社/妄想族"): RuleEntry(FacetRuleAction.ALIAS, target_name="New Co/Daydream Tribe"),
            ("publisher", "新社/妄想族"): RuleEntry(FacetRuleAction.ALIAS, target_name="New Co/Daydream Tribe"),
        }
    )
    routes = defaultdict(lambda: [DMM])
    crawlers = {str(DMM): MockCrawler(_meta("新社/妄想族", "新社/妄想族"))}
    lexicon = MakerLexicon.build(["A社/妄想族", "B社/妄想族", "Cee Co/Daydream Tribe", "Dee Co/Daydream Tribe"], PAIRS)
    result = await aggregate(
        SearchQuery("X-1"), crawlers, routes, maker_lexicon=lexicon, load_rules=_rule_loader(rules)
    )
    assert result.metadata.studio == "Mousouzoku"
    assert result.metadata.publisher == "New Co"


# 开发库里 妄想族 / エマニエル 两个日文上级各自指向的英文上级的规则条数 (固定当前并入结果)
REAL_PAIRS = (
    [(f"社{i}/妄想族", f"Co{i}/Mousouzoku") for i in range(69)]
    + [(f"社{i}/妄想族", f"Co{i}/Daydreamers") for i in range(22)]
    + [(f"社{i}/妄想族", f"Co{i}/Daydream Tribe") for i in range(22)]
    + [(f"社{i}/妄想族", f"Co{i}/HERO") for i in range(6)]
    + [(f"社{i}/妄想族", f"Co{i}/Daydream Family") for i in range(3)]
    + [(f"社{i}/妄想族", f"Co{i}/The Daydream Tribe") for i in range(3)]
    + [(f"社{i}/妄想族", f"Co{i}/Daydream") for i in range(2)]
    + [(f"社{i}/妄想族", f"Co{i}/Daydream Tribes") for i in range(2)]
    + [(f"社{i}/妄想族", f"Co{i}/Daydream Group") for i in range(2)]
    + [("社X/妄想族", "CoX/Dreamers")]
    + [(f"局{i}/エマニエル", f"Bu{i}/Emmanuelle") for i in range(27)]
    + [(f"局{i}/エマニエル", f"Bu{i}/HERO") for i in range(2)]
    + [("局X/エマニエル", "BuX/Emanuel")]
)


def test_pinned_unification_of_real_data_shape() -> None:
    """当前库里的并入结果: 妄想族系 8 个写法 → Mousouzoku, エマニエル → Emmanuelle; HERO / 只出现 1 次的写法不并."""
    canonical = MakerLexicon.build([], REAL_PAIRS).canonical
    assert {k for k, v in canonical.items() if v == "Mousouzoku"} == {
        _key(n)
        for n in (
            "妄想族",
            "Daydreamers",
            "Daydream Tribe",
            "Daydream Family",
            "The Daydream Tribe",
            "Daydream",
            "Daydream Tribes",
            "Daydream Group",
        )
    }
    assert {k for k, v in canonical.items() if v == "Emmanuelle"} == {_key("エマニエル")}
    assert len(canonical) == 9


@pytest.mark.asyncio
async def test_publisher_pkpd_shape_is_split_even_when_a_manual_rule_targets_the_composite() -> None:
    """PKPD-185: 手动规则「パコパコ団とゆかいな仲间たち → …仲間たち/妄想族」的目标本身是复合名, 也要拆开 (发行商取品牌段)."""
    from amane.db.facet_rules import RuleEntry
    from amane.db.models import FacetRuleAction
    from tests.aggregate.test_engine import _rule_loader, _rules

    target = "パコパコ団とゆかいな仲間たち/妄想族"
    rules = _rules(
        {("publisher", "パコパコ団とゆかいな仲间たち"): RuleEntry(FacetRuleAction.ALIAS, target_name=target)}
    )
    routes = defaultdict(lambda: [DMM])
    crawlers = {str(DMM): MockCrawler(_meta(target, "パコパコ団とゆかいな仲间たち"))}
    lexicon = MakerLexicon.build([target, "別社/妄想族"], REAL_PAIRS)
    result = await aggregate(
        SearchQuery("PKPD-185"), crawlers, routes, maker_lexicon=lexicon, load_rules=_rule_loader(rules)
    )
    assert result.metadata.publisher == "パコパコ団とゆかいな仲間たち"
    assert result.metadata.studio == "Mousouzoku"


@pytest.mark.asyncio
async def test_studio_unified_by_raw_japanese_parent_not_by_mapped_english() -> None:
    """AQSH-122: 原值「アクアモール/エマニエル」被规则映射成「Aquamall/Hero」, 上级按原值的エマニエル统一成 Emmanuelle, 不落成 Hero."""
    from amane.db.facet_rules import RuleEntry
    from amane.db.models import FacetRuleAction
    from tests.aggregate.test_engine import _rule_loader, _rules

    raw = "アクアモール/エマニエル"
    rules = _rules(
        {
            ("studio", raw): RuleEntry(FacetRuleAction.ALIAS, target_name="Aquamall/Hero"),
            ("publisher", raw): RuleEntry(FacetRuleAction.ALIAS, target_name="Aquamall/Hero"),
        }
    )
    routes = defaultdict(lambda: [DMM])
    crawlers = {str(DMM): MockCrawler(_meta(raw, raw))}
    lexicon = MakerLexicon.build([raw, "別局/エマニエル", "Aaa Co/Hero", "Bbb Co/Hero"], REAL_PAIRS)
    result = await aggregate(
        SearchQuery("AQSH-122"), crawlers, routes, maker_lexicon=lexicon, load_rules=_rule_loader(rules)
    )
    assert result.metadata.studio == "Emmanuelle"
    assert result.metadata.publisher == "Aquamall"


async def _seed_two_hubs(repo) -> None:
    from amane.db.models import Metadata

    async with repo._session() as session:
        session.add(Metadata(number="A-1", title="t", studio="B社/妄想族", publisher="B社/妄想族"))
        session.add(Metadata(number="A-2", title="t", studio="C社/妄想族", publisher="C社/妄想族"))
        await session.commit()


@pytest.mark.asyncio
async def test_persist_split_only_on_scrape_write(repo) -> None:
    """落库兜底拆分只在刮削写入 (upsert) 生效; 手动写入 / 锁定的字段 / 来源是手动的字段不拆."""
    from amane.db.models import Metadata
    from amane.db.repo_types import WriteMode

    await _seed_two_hubs(repo)
    composite = "Fuck Group And Fun Friends/Daydreamers"
    await repo.upsert_metadata(number="Z-1", title="t", studio=composite, publisher=composite)
    async with repo._session() as session:
        from sqlmodel import select

        row = (await session.exec(select(Metadata).where(Metadata.number == "Z-1"))).one()
        manual_id = row.id
        row.studio, row.publisher = composite, composite
        session.add(row)
        await session.commit()
    # 手动改标题 / 写 user_rating 不碰片商
    await repo.update_metadata(manual_id, mode=WriteMode.MANUAL, user_rating=8.0)
    await repo.update_metadata(manual_id, mode=WriteMode.MANUAL, title="新标题")
    got = (await repo.get_metadata_by_ids([manual_id]))[0]
    assert (got.studio, got.publisher) == (composite, composite)
    # 手动写复合片商 (自动加锁) 同样原样保留
    await repo.update_metadata(manual_id, mode=WriteMode.MANUAL, studio="Foo/Daydreamers")
    got = (await repo.get_metadata_by_ids([manual_id]))[0]
    assert got.studio == "Foo/Daydreamers"


@pytest.mark.asyncio
async def test_persist_layer_skips_locked_and_manual_fields(repo) -> None:
    from amane.db.maker_lexicon import split_composite_makers
    from amane.db.models import Metadata

    await _seed_two_hubs(repo)
    async with repo._session() as session:
        meta = Metadata(
            number="A-3", title="t", studio="パコ団/妄想族", publisher="パコ団/妄想族", locked_fields=["studio"]
        )
        meta.field_sources = {"publisher": "manual"}
        await split_composite_makers(session, meta, {}, {"studio": "x", "publisher": "x"})
        assert (meta.studio, meta.publisher) == ("パコ団/妄想族", "パコ団/妄想族")
        free = Metadata(number="A-4", title="t", studio="パコ団/妄想族", publisher="パコ団/妄想族")
        await split_composite_makers(session, free, {}, {"studio": "x", "publisher": "x"})
        assert (free.studio, free.publisher) == ("妄想族", "パコ団")
        same = Metadata(number="A-5", title="t", studio="ACDC/ロック社", publisher=None)
        await split_composite_makers(session, same, {}, {"studio": "ACDC/ロック社", "publisher": None})
        assert same.studio == "ACDC/ロック社"


def test_composite_roundtrip_only_counts_names_that_split_back_to_the_source() -> None:
    """同步判「已是拆好的写法」: 发行商只比显示名的品牌段, 片商比上级并认牌子其余名字的上级统一写法; 目标不是复合名的正常规则不算."""
    lexicon = MakerLexicon.build(
        [],
        [
            (f"{b}/エマニエル", f"{e}/Emmanuelle")
            for b, e in (("KSB企画", "KSB Kikaku"), ("B-hole", "B-Hole"), ("M社", "M Co"))
        ],
    )
    pub, studio = MetadataField.PUBLISHER, MetadataField.STUDIO
    assert composite_roundtrip(lexicon, pub, "パコパコ団とゆかいな仲間たち", "パコパコ団とゆかいな仲間たち/妄想族")
    # 英文品牌名换成日文复合显示名是正常的翻译规则 (拆完是日文品牌, 与来源不同): 不算已处理, 规则照写
    assert not composite_roundtrip(
        lexicon,
        pub,
        "All-Japan Amateur Photographers Union",
        "全日本カメコ協同組合/妄想族",
        ["全日本カメコ協同組合/妄想族", "All-Japan Amateur Photographers Union/Daydream Fantasy Lovers"],
    )
    assert not composite_roundtrip(lexicon, studio, "復刻版", "Fukkokuban")
    # AQSH: 显示名的上级是 Hero, 牌子的日文名上级 エマニエル 统一成 Emmanuelle
    assert not composite_roundtrip(lexicon, studio, "Emmanuelle", "Aquamall/Hero")
    assert composite_roundtrip(
        lexicon, studio, "Emmanuelle", "Aquamall/Hero", ["アクアモール/エマニエル", "Aquamall/Hero"]
    )
    assert composite_roundtrip(lexicon, studio, "FALENO TUBE", ".WorKs/FALENO TUBE")
    # 上级还没有统一写法 (词表认不出) 时, 库里是日文上级原样: 也算拆好的写法
    cold = MakerLexicon.build([], [])
    assert composite_roundtrip(cold, studio, "エマニエル", "Aquamall/Hero", ["アクアモール/エマニエル"])
    assert not composite_roundtrip(cold, studio, "Emmanuelle", "Aquamall/Hero", ["アクアモール/エマニエル"])
