"""标题与简介的首选来源: 字段链编译, 以及首选来源取不到值时沿链往后取."""

import pytest

from amane.aggregate import aggregate, anchor_priority, compile_priority
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.enums import Language, MetadataField, SiteName

TITLE, PLOT, STUDIO = MetadataField.TITLE, MetadataField.PLOT, MetadataField.STUDIO
DMM, OFF, DB, BUS, FALENO = SiteName.DMM, SiteName.OFFICIAL, SiteName.JAVDB, SiteName.JAVBUS, SiteName.FALENO


@pytest.mark.parametrize(
    ("desc", "route", "prefer", "anchors", "exclude", "expected_title", "expected_studio"),
    [
        ("首选来源排在 route 原顺序之前", [OFF, DMM, DB], {}, [DMM], {}, [DMM, OFF, DB], [OFF, DMM, DB]),
        (
            "首选来源在全局 field_priority 之前",
            [OFF, DMM, DB],
            {TITLE: [DB]},
            [DMM],
            {},
            [DMM, DB, OFF],
            [OFF, DMM, DB],
        ),
        ("首选来源不在 route 里无效", [OFF, DB], {}, [DMM], {}, [OFF, DB], [OFF, DB]),
        ("黑名单剔除首选来源", [OFF, DMM, DB], {}, [DMM], {TITLE: [DMM]}, [OFF, DB], [OFF, DMM, DB]),
        ("多个首选来源保持给定顺序", [OFF, DMM, DB, BUS], {}, [BUS, DMM], {}, [BUS, DMM, OFF, DB], [OFF, DMM, DB, BUS]),
        ("没有首选来源时与全局设置一致", [OFF, DMM, DB], {TITLE: [DB]}, [], {}, [DB, OFF, DMM], [OFF, DMM, DB]),
        ("重复站点去重", [OFF, DMM, DB], {TITLE: [DMM, DB]}, [DMM], {}, [DMM, DB, OFF], [OFF, DMM, DB]),
        ("空 route 得到空链", [], {}, [DMM], {}, [], []),
    ],
)
def test_text_anchor_chain(
    desc: str,
    route: list[SiteName],
    prefer: dict[MetadataField, list[SiteName]],
    anchors: list[SiteName],
    exclude: dict[MetadataField, list[SiteName]],
    expected_title: list[SiteName],
    expected_studio: list[SiteName],
) -> None:
    chains = compile_priority(route, anchor_priority(prefer, anchors, [TITLE, PLOT]), exclude)
    assert chains[TITLE] == expected_title, desc
    # 其它字段不受首选来源影响.
    assert chains[STUDIO] == expected_studio, desc


def test_anchor_priority_covers_only_preferred_fields() -> None:
    prefer = {PLOT: [DB]}
    out = anchor_priority(prefer, [DMM], [TITLE, PLOT])
    assert out == {PLOT: [DMM, DB], TITLE: [DMM]}
    assert prefer == {PLOT: [DB]}  # 不改入参
    # 只列部分字段: 其余字段仍按 route 顺序.
    chains = compile_priority([OFF, DMM, DB], anchor_priority({}, [DMM], [STUDIO]))
    assert chains[STUDIO] == [DMM, OFF, DB]
    assert chains[TITLE] == chains[PLOT] == [OFF, DMM, DB]
    # 没有首选字段或首选站点: 与全局设置一致.
    assert anchor_priority(prefer, [DMM], []) == prefer
    assert anchor_priority(prefer, [], [TITLE]) == prefer


class _Crawler:
    def __init__(self, result: MediaMetadata | None) -> None:
        self._result = result

    async def fetch(self, query: SearchQuery, options: object = None) -> MediaMetadata | None:
        return self._result


def _meta(**values: object) -> MediaMetadata:
    return MediaMetadata.model_validate({"number": "ABC-123", **values})


async def _run(dmm: MediaMetadata | None, official: MediaMetadata | None, **kwargs: object):
    route = [OFF, DMM]
    chains = compile_priority(route, anchor_priority({}, [DMM], [TITLE, PLOT]))
    return await aggregate(
        SearchQuery("ABC-123"),
        {str(OFF): _Crawler(official), str(DMM): _Crawler(dmm)},
        chains,
        **kwargs,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_anchor_site_value_wins_over_route_order() -> None:
    result = await _run(
        _meta(title="DMM 标题", plot="DMM 简介", studio="DMM 厂"),
        _meta(title="官网标题", plot="官网简介", studio="官网厂"),
    )
    assert result.metadata.title == "DMM 标题"
    assert result.metadata.plot == "DMM 简介"
    assert result.field_sources["title"] == str(DMM)
    # 非标题简介字段仍按 route 顺序.
    assert result.metadata.studio == "官网厂"


@pytest.mark.parametrize(
    ("desc", "dmm"),
    [
        ("DMM 没有收录 (无结果)", None),
        ("DMM 标题与简介为空", _meta(title="", plot="")),
        ("DMM 简介是空白", _meta(title="", plot="    ")),
        ("DMM 标题是乱码", _meta(title="タイトル��", plot="")),
    ],
)
@pytest.mark.asyncio
async def test_anchor_unavailable_falls_to_next_source(desc: str, dmm: MediaMetadata | None) -> None:
    result = await _run(dmm, _meta(title="官网标题", plot="官网简介"))
    assert result.metadata.title == "官网标题", desc
    assert result.metadata.plot == "官网简介", desc
    assert result.field_sources["title"] == str(OFF), desc


@pytest.mark.asyncio
async def test_anchor_title_not_japanese_falls_to_next_source() -> None:
    """日文标题目标语言下, 只可能是中文写法的首选来源标题不采用 (与普通取值同一判据)."""
    result = await _run(
        _meta(title="这个标题是简体中文写法"),
        _meta(title="日本語のタイトル"),
        field_language={TITLE: Language.JP},
    )
    assert result.metadata.title == "日本語のタイトル"


async def _run_chain(sources: list[tuple[SiteName, MediaMetadata | None]], **kwargs: object):
    chains = compile_priority([site for site, _ in sources], {})
    return await aggregate(
        SearchQuery("ABC-123"),
        {str(site): _Crawler(data) for site, data in sources},
        chains,
        **kwargs,  # type: ignore[arg-type]
    )


DIRECTORS, SERIES = MetadataField.DIRECTORS, MetadataField.SERIES
JP = {DIRECTORS: Language.JP, SERIES: Language.JP, STUDIO: Language.JP}
LIB = SiteName.JAVLIBRARY


@pytest.mark.asyncio
async def test_romanized_director_yields_to_later_japanese_source() -> None:
    """日文口径: 前面来源给罗马字、后面来源给含日文的写法时取后者."""
    result = await _run_chain(
        [(DMM, _meta()), (LIB, _meta(directors=["SamoAri"])), (BUS, _meta(directors=["さもあり"]))],
        field_language=JP,
    )
    assert result.metadata.directors == ["さもあり"]
    assert result.field_sources["directors"] == str(BUS)


@pytest.mark.asyncio
async def test_romanized_only_candidate_is_used_with_note() -> None:
    result = await _run_chain([(DMM, _meta()), (LIB, _meta(directors=["SamoAri"]))], field_language=JP)
    assert result.metadata.directors == ["SamoAri"]
    assert result.field_sources["directors"] == str(LIB)
    assert result.field_notes["directors"] == [f"romanized_only:{LIB}"]


@pytest.mark.asyncio
async def test_latin_studio_kept_when_no_japanese_alternative() -> None:
    """本身就是英文名的片商: 没有别的来源给含日文的写法时照常取第一个."""
    result = await _run_chain([(DMM, _meta(studio="MOODYZ")), (BUS, _meta(studio="MOODYZ"))], field_language=JP)
    assert result.metadata.studio == "MOODYZ"
    assert result.field_sources["studio"] == str(DMM)


@pytest.mark.asyncio
async def test_romanized_preference_only_for_japanese_language_fields() -> None:
    result = await _run_chain(
        [(LIB, _meta(directors=["SamoAri"])), (BUS, _meta(directors=["さもあり"]))],
        field_language={DIRECTORS: Language.ZH_CN},
    )
    assert result.metadata.directors == ["SamoAri"]
    assert DIRECTORS not in result.field_notes or not result.field_notes["directors"]


PUBLISHER = MetadataField.PUBLISHER


@pytest.mark.asyncio
async def test_studio_and_publisher_romanized_not_demoted() -> None:
    """片商 / 发行商按中 > 英 > 日取, 不套罗马字降级: 前面来源的英文写法照常胜出."""
    field_language = {**JP, PUBLISHER: Language.JP}
    result = await _run_chain(
        [(DMM, _meta(studio="Max A", publisher="Calen")), (LIB, _meta(studio="マックスエー", publisher="カレン"))],
        field_language=field_language,
    )
    assert result.metadata.studio == "Max A" and result.metadata.publisher == "Calen"
    assert result.field_sources["studio"] == str(DMM)
    assert not result.field_notes.get("studio") and not result.field_notes.get("publisher")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("SamoAri", True),
        ("ＳａｍｏＡｒｉ", True),  # 全角拉丁字母
        ("さもあり", False),
        ("森田 Taro", False),  # 含汉字
        ("X（エックス）", False),
        ("12345", False),  # 没有字母
        ("", False),
    ],
)
def test_is_romanized(value: str, expected: bool) -> None:
    from amane.utils.language import is_romanized

    assert is_romanized(value) is expected


@pytest.mark.asyncio
async def test_romanized_mixed_list_with_japanese_name_is_not_romanized() -> None:
    """名单里混有日文名: 整份不算罗马字, 照常按链序取 (all 不能写成 any)."""
    result = await _run_chain(
        [(LIB, _meta(directors=["SamoAri", "さもあり"])), (BUS, _meta(directors=["別人"]))], field_language=JP
    )
    assert result.metadata.directors == ["SamoAri", "さもあり"]
    assert result.field_sources["directors"] == str(LIB)


@pytest.mark.asyncio
async def test_romanized_series_yields_to_later_japanese_source() -> None:
    """前一个来源只有罗马字, 后一个来源有日文写法, 最终取日文, 且不留 romanized_only 说明."""
    result = await _run_chain(
        [(DMM, _meta()), (LIB, _meta(series="Roman Series")), (BUS, _meta(series="日本語シリーズ"))],
        field_language=JP,
    )
    assert result.metadata.series == "日本語シリーズ"
    assert not result.field_notes.get("series")


@pytest.mark.asyncio
async def test_remaster_label_series_is_skipped_for_the_original_series() -> None:
    """DMM 把リマスター版的系列写成「AIリマスター（片商）」: 这是版本标记, 取链上别的来源给的原作系列."""
    result = await _run_chain(
        [(DMM, _meta(series="AIリマスター（SODクリエイト）")), (LIB, _meta(series="人間○○"))], field_language=JP
    )
    assert result.metadata.series == "人間○○"
    assert result.field_sources["series"] == str(LIB)
    assert result.field_notes["series"] == [f"edition_label:{DMM}"]


@pytest.mark.asyncio
async def test_remaster_label_series_alone_leaves_series_empty() -> None:
    result = await _run_chain([(DMM, _meta(series="AIリマスター（SODクリエイト）"))], field_language=JP)
    assert not result.metadata.series


@pytest.mark.asyncio
async def test_custom_marker_is_stripped_from_source_series() -> None:
    result = await _run_chain([(DMM, _meta(series="(自定义)優等生調教"))], field_language=JP)
    assert result.metadata.series == "優等生調教"


def test_legacy_nfo_series_marker_is_stripped() -> None:
    from amane.handlers.legacy_nfo import metadata_update

    assert metadata_update(MetadataField.SERIES, "(自定义)優等生調教") == {"series": "優等生調教"}


ENGLISH_PLOT = "A newlywed wife is attacked while her husband is away."


@pytest.mark.parametrize(
    ("desc", "language", "sources", "expected_plot", "expected_source", "expected_note"),
    [
        (
            "中文口径: 前面来源只有英文, 后面来源有日文原文, 取日文 (之后翻译)",
            Language.ZH_CN,
            [(DMM, ENGLISH_PLOT), (BUS, "夫の留守に襲われた新妻。")],
            "夫の留守に襲われた新妻。",
            BUS,
            None,
        ),
        (
            "繁体口径同样排后英文",
            Language.ZH_TW,
            [(DMM, ENGLISH_PLOT), (BUS, "夫の留守に襲われた新妻。")],
            "夫の留守に襲われた新妻。",
            BUS,
            None,
        ),
        (
            "日文口径同样排后英文",
            Language.JP,
            [(DMM, ENGLISH_PLOT), (BUS, "夫の留守に襲われた新妻。")],
            "夫の留守に襲われた新妻。",
            BUS,
            None,
        ),
        (
            "英文口径: 英文就是目标语言, 按链序取第一个",
            Language.EN,
            [(DMM, ENGLISH_PLOT), (BUS, "夫の留守に襲われた新妻。")],
            ENGLISH_PLOT,
            DMM,
            None,
        ),
        (
            "整条链只有英文: 仍取英文并记备注, 不让简介为空",
            Language.ZH_CN,
            [(DMM, ENGLISH_PLOT), (BUS, None)],
            ENGLISH_PLOT,
            DMM,
            f"foreign_language_only:{DMM}",
        ),
        (
            "整条链只有英文且有多个: 取链上第一个",
            Language.ZH_CN,
            [(DMM, None), (BUS, ENGLISH_PLOT), (DB, "Another English description.")],
            ENGLISH_PLOT,
            BUS,
            f"foreign_language_only:{BUS}",
        ),
        (
            "中文简介本身不算罗马字: 照常按链序取",
            Language.ZH_CN,
            [(DMM, "新婚妻子在丈夫不在时遭遇袭击。"), (BUS, "夫の留守に襲われた新妻。")],
            "新婚妻子在丈夫不在时遭遇袭击。",
            DMM,
            None,
        ),
        (
            "夹着假名或汉字的英文简介不算罗马字",
            Language.ZH_CN,
            [(DMM, "Yuu (ゆう) meets a stranger."), (BUS, "夫の留守に襲われた新妻。")],
            "Yuu (ゆう) meets a stranger.",
            DMM,
            None,
        ),
        (
            "乱码与英文: 两者都不合格时乱码永不采用, 取英文",
            Language.ZH_CN,
            [(DMM, "あらすじ��"), (BUS, ENGLISH_PLOT)],
            ENGLISH_PLOT,
            BUS,
            f"foreign_language_only:{BUS}",
        ),
    ],
)
@pytest.mark.asyncio
async def test_plot_romanized_yields_to_cjk_source(
    desc: str,
    language: Language,
    sources: list[tuple[SiteName, str | None]],
    expected_plot: str,
    expected_source: SiteName,
    expected_note: str | None,
) -> None:
    result = await _run_chain([(site, _meta(plot=plot)) for site, plot in sources], field_language={PLOT: language})
    assert result.metadata.plot == expected_plot, desc
    assert result.field_sources["plot"] == str(expected_source), desc
    assert result.field_notes.get("plot", []) == ([expected_note] if expected_note else []), desc


@pytest.mark.asyncio
async def test_plot_romanized_never_takes_local_nfo() -> None:
    """链上只有旧 NFO 有日文简介、网上来源只有英文: 旧 NFO 不是可信来源, 取英文."""
    result = await _run_chain(
        [(DMM, _meta(plot=ENGLISH_PLOT)), (SiteName.LOCAL_NFO, _meta(plot="旧 NFO のあらすじ"))],
        field_language={PLOT: Language.ZH_CN},
    )
    assert result.metadata.plot == ENGLISH_PLOT
    assert result.field_sources["plot"] == str(DMM)
