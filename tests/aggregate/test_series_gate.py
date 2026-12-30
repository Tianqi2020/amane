"""系列取值的闸 (用户 12-19 核实报告 #5): 官方来源有系列名只认官方; 明显不是系列名的值 (单字符 / 类型标签 / 整句片名) 不取."""

from collections import defaultdict
from dataclasses import replace

import pytest

from amane.aggregate import aggregate
from amane.aggregate.identity import FileWitness
from amane.aggregate.series_gate import build_series_gate, not_a_series_reason
from amane.crawlers.editions import parse_cid
from amane.crawlers.models import MediaMetadata, SearchQuery
from amane.db.series_census import census_from_rows
from tests.aggregate.moon_data import file_duration
from tests.aggregate.test_engine import MockCrawler

TITLES = ["夏休みに古い灯台を訪ねた一週間の記録"]
TAGS = ["AV Debut", "单体作品"]


def test_obviously_not_a_series() -> None:
    assert not_a_series_reason("B", titles=TITLES, tags=TAGS) == "单个字符"
    assert "类型标签" in (not_a_series_reason("AV Debut", titles=TITLES, tags=TAGS) or "")
    assert "整句片名" in (not_a_series_reason(TITLES[0], titles=TITLES, tags=TAGS) or "")
    # 系列名包含了整个片名也不是系列名
    assert "整句片名" in (not_a_series_reason(f"{TITLES[0]}!", titles=TITLES, tags=TAGS) or "")


@pytest.mark.parametrize(
    ("value", "truncated"),
    [
        ("in…", True),  # WAAP 官网登记的系列名就是这一截
        ("in...", True),
        ("ＩＮ‥", True),
        ("お姉…", True),
        ("あの日の約束…", False),  # 去掉省略号后还有好几个字: 可能是真名
        ("in", False),  # 没有省略号
        ("…in", False),  # 省略号不在末尾
    ],
)
def test_truncated_series_fragments(value: str, truncated: bool) -> None:
    reason = not_a_series_reason(value, titles=TITLES, tags=TAGS)
    assert (reason is not None and "截断" in reason) is truncated


def test_truncated_official_series_lets_another_source_fill_in() -> None:
    gate = build_series_gate([("waap", "in…"), ("javbus", "脅迫スイートルーム")], titles=TITLES, tags=TAGS)
    assert "截断" in gate.rejected["waap"]
    assert gate.allowed == {"javbus"}


def test_real_series_names_pass_even_when_the_title_contains_them() -> None:
    title = ["AngelKiss 星空ありすの初体験"]
    assert not_a_series_reason("AngelKiss", titles=title, tags=[]) is None
    assert not_a_series_reason("○○シリーズ", titles=["○○シリーズ 第3弾 夏の思い出"], tags=[]) is None


def test_official_source_wins_and_others_are_rejected() -> None:
    gate = build_series_gate(
        [("javdb", "別の系列"), ("dmm:jp", "公式系列")],
        titles=TITLES,
        tags=TAGS,
    )
    assert gate.allowed == {"dmm:jp"}
    assert "官方" in gate.rejected["javdb"]


def test_untrusted_official_source_gets_no_priority() -> None:
    """官方站的身份还没定下 (存疑 / 没定下主群): 不享受「只认官方」, 与别的来源一起按链顺序取."""
    gate = build_series_gate(
        [("javdb", "正确系列"), ("dmm:jp", "错片系列")], titles=TITLES, tags=TAGS, untrusted=["dmm:jp"]
    )
    # 各站说法不同、两个独立组各一票打平: 不取其一, 也不偏向官方
    assert gate.note == "tie" and not gate.allowed
    gate = build_series_gate(
        [("javdb", "正确系列"), ("javbus", "正确系列"), ("dmm:jp", "错片系列")],
        titles=TITLES,
        tags=TAGS,
        untrusted=["dmm:jp"],
    )
    assert gate.allowed == {"javdb", "javbus"}


def test_official_without_a_series_lets_consistent_aggregators_fill_in() -> None:
    gate = build_series_gate([("javdb", "系列甲"), ("javbus", "系列甲")], titles=TITLES, tags=TAGS)
    assert gate.allowed == {"javdb", "javbus"} and gate.rejected == {}


def test_shape_check_applies_before_official_choice() -> None:
    gate = build_series_gate([("dmm:jp", "B"), ("javdb", "真系列")], titles=TITLES, tags=TAGS)
    assert gate.rejected["dmm:jp"] == "单个字符"
    assert gate.allowed == {"javdb"}  # 官方给的是「B」被挡下后, 官方等于没给, 别的来源可补


def test_short_titles_do_not_veto_by_containment() -> None:
    """片名只有 1~2 字时几乎什么系列名里都包含得了: 不做「包含片名」否决 (相同才算整句片名)."""
    assert not_a_series_reason("真系列名", titles=["系"], tags=[]) is None
    assert not_a_series_reason("真系列名", titles=["系列"], tags=[]) is None
    assert "整句片名" in (not_a_series_reason("系列", titles=["系列"], tags=[]) or "")
    assert "整句片名" in (not_a_series_reason("真系列名", titles=["系列名"], tags=[]) or "")  # 3 字起照旧


def test_unofficial_disagreement_goes_by_independent_site_group_majority() -> None:
    """官方没给、非官方各站说法不同: 按独立站点组多数取 (同站不同语言只算一票), 打平不取."""
    cands = [("javdb:ja", "系列甲"), ("javdb:zh", "系列甲"), ("javbus", "系列乙"), ("avbase", "系列乙")]
    gate = build_series_gate(cands, titles=[], tags=[])
    assert gate.allowed == {"javbus", "avbase"} and gate.note == "majority"
    assert set(gate.rejected) == {"javdb:ja", "javdb:zh"}
    tied = build_series_gate([("javdb", "系列甲"), ("javbus", "系列乙")], titles=[], tags=[])
    assert tied.allowed == set() and tied.note == "tie" and set(tied.rejected) == {"javdb", "javbus"}
    # 一致时没有备注; 官方给了仍只认官方
    assert build_series_gate([("javdb", "系列甲"), ("javbus", "系列甲")], titles=[], tags=[]).note == ""


def test_legacy_nfo_title_and_tags_do_not_veto_a_series() -> None:
    """判「整句片名 / 类型标签」用的片名与标签只取网上来源: 旧 NFO 的片名恰好等于网上系列名时, 不能拿它否决."""
    from amane.aggregate.engine import FetchNode, _series_gate_for
    from amane.crawlers.models import MediaMetadata

    web = MediaMetadata(number="ABC-001", title="別の片名", series="本物の系列")
    nfo = MediaMetadata(number="ABC-001", title="本物の系列", tags=["本物の系列"])
    chain = [FetchNode("javdb", None)]
    gate = _series_gate_for(chain, {"javdb": web, "local_nfo": nfo})
    assert gate.allowed == {"javdb"} and gate.rejected == {}


def test_tie_rejects_romanized_candidates_too_and_majority_only_lets_matching_ones_through() -> None:
    """打平时所有候选都拒 (罗马字写法不参与票数, 但也不能被 engine 的罗马字退路捡回来); 多数时罗马字写法一并拒掉."""
    tied = build_series_gate(
        [("javbus", "シリーズA"), ("avbase", "シリーズB"), ("javdatabase", "Series A")], titles=[], tags=[]
    )
    assert tied.allowed == set() and tied.note == "tie"
    assert set(tied.rejected) == {"javbus", "avbase", "javdatabase"}
    majority = build_series_gate(
        [("javdatabase", "Series B"), ("javbus", "シリーズA"), ("avbase", "シリーズA"), ("javdb", "シリーズB")],
        titles=[],
        tags=[],
    )
    assert majority.allowed == {"javbus", "avbase"}
    assert "javdatabase" in majority.rejected and "javdb" in majority.rejected


# ---- 官方来源免整句片名 / 类型标签检查; 非官方的跨片豁免与分类归一 ----


def _canon():
    from amane.db.series_census import canon_key_function
    from amane.enums import Language
    from amane.parsing.genre_canon import GenreCanonicalizer

    return canon_key_function(GenreCanonicalizer(Language.JP))


def _census(
    films: dict[str, dict[str, list[str]]],
    titles: dict[str, set[str]] | None = None,
    official: dict[str, set[str]] | None = None,
):
    from amane.aggregate.series_gate import FilmFacts, SeriesCensus
    from amane.utils.name_key import match_key

    # 官方给了系列的片都与本片 (AAA-001 / SSIS-001 的 ``_SIMILAR``) 同片商、同厂牌: 只测系列名本身的过滤, 不测补认第一部的相似点
    peer_facts = {
        n.upper(): FilmFacts(n, frozenset({"片商甲"}), frozenset({"厂牌乙"}))
        for numbers in (official or {}).values()
        for n in numbers
    }
    return SeriesCensus(
        {match_key(s): {n: tuple(match_key(t) for t in ts) for n, ts in by.items()} for s, by in films.items()},
        {match_key(t): frozenset(ns) for t, ns in (titles or {}).items()},
        _canon(),
        official={match_key(s): frozenset(ns) for s, ns in (official or {}).items()},
        facts=peer_facts,
    )


def _similar(number: str = "AAA-001"):
    from amane.aggregate.series_gate import FilmFacts

    return FilmFacts(number, frozenset({"片商甲"}), frozenset({"厂牌乙"}))


def test_official_series_equal_to_a_source_title_passes() -> None:
    """DMM / 片商官网常把首部片名当系列名 (去掉演员名 / 卷号): 官方来源给的不做整句片名检查."""
    gate = build_series_gate([("dmm", "制服美少女と性交")], titles=["制服美少女と性交"], tags=[])
    assert gate.allowed == {"dmm"} and gate.rejected == {}


def test_official_series_that_is_most_of_the_title_passes() -> None:
    title = "本番オーケー！？噂の裏ピンサロ 23"
    gate = build_series_gate([("prestige", "本番オーケー！？噂の裏ピンサロ")], titles=[title], tags=[])
    assert gate.allowed == {"prestige"}


def test_official_series_also_listed_as_a_tag_passes() -> None:
    """片商官网把系列也列成标签: 官方来源给的不做类型标签检查."""
    gate = build_series_gate([("nagae", "投稿実話")], titles=["別の片名"], tags=["投稿実話", "熟女"])
    assert gate.allowed == {"nagae"}


def test_official_single_character_is_still_rejected() -> None:
    gate = build_series_gate([("dmm", "B"), ("javdb", "真系列")], titles=["別の片名"], tags=[])
    assert gate.rejected["dmm"] == "单个字符" and gate.allowed == {"javdb"}


def test_unofficial_whole_title_series_used_by_other_films_passes() -> None:
    """非官方来源的系列值与本片片名相同, 但库里别的番号也用它做系列、且那部片的片名不同: 是真系列."""
    census = _census(
        {"上司と部下の妻": {"AAA-001": ["上司と部下の妻 2"], "AAA-002": ["別の片名"]}},
        official={"上司と部下の妻": {"AAA-002"}},
    )
    gate = build_series_gate(
        [("javdb", "上司と部下の妻")],
        titles=["上司と部下の妻"],
        tags=[],
        census=census,
        number="AAA-001",
        facts=_similar("AAA-001"),
    )
    assert gate.allowed == {"javdb"}
    # 本片还没进库 (census 里只有别的番号) 也一样
    gate = build_series_gate(
        [("javdb", "上司と部下の妻")],
        titles=["上司と部下の妻"],
        tags=[],
        census=census,
        number="AAA-009",
        facts=_similar("AAA-009"),
    )
    assert gate.allowed == {"javdb"}


def test_unofficial_whole_title_series_shared_only_with_another_number_of_the_same_film_is_rejected() -> None:
    """另一个番号的片名也等于系列值 (同一部片的两个番号): 不算跨片佐证, 仍挡."""
    census = _census({"まさか私の妻が": {"AAA-001": ["まさか私の妻が"], "AAA-002": ["まさか私の妻が"]}})
    gate = build_series_gate(
        [("javdb", "まさか私の妻が")], titles=["まさか私の妻が"], tags=[], census=census, number="AAA-001"
    )
    assert gate.allowed == set() and "整句片名" in gate.rejected["javdb"]


def test_unofficial_series_equal_to_another_film_title_is_rejected() -> None:
    """本片片名与它不同, 但它恰好是库里另一部片的整句片名, 且没有别的片拿它当系列: 是别片的片名."""
    census = _census({}, titles={"別の片の整句片名です": {"AAA-002"}})
    gate = build_series_gate(
        [("javdb", "別の片の整句片名です")], titles=["本片の片名"], tags=[], census=census, number="AAA-001"
    )
    assert gate.allowed == set() and "另一部片" in gate.rejected["javdb"]


def test_genre_spelling_is_compared_by_canonical_genre() -> None:
    """「AV Debut」与标签「デビュー作品」「出道作品」是同一个类别 (分类归一词表): 是类别不是系列."""
    census = _census({}, official={"AV Debut": {"AAA-002"}})
    for tag in ("デビュー作品", "出道作品"):
        gate = build_series_gate([("javdb", "AV Debut")], titles=["別の片名"], tags=[tag], census=census, number="X-1")
        assert gate.allowed == set() and "类型标签" in gate.rejected["javdb"]
    ok = build_series_gate(
        [("javdb", "AV Debut")], titles=["別の片名"], tags=["熟女"], census=census, number="X-1", facts=_similar("X-1")
    )
    assert ok.allowed == {"javdb"}


def test_unofficial_single_character_is_rejected_even_with_census() -> None:
    census = _census({"b": {"AAA-002": ["x"], "AAA-003": ["y"]}})
    gate = build_series_gate([("javbus", "B")], titles=["別の片名"], tags=[], census=census, number="AAA-001")
    assert gate.rejected["javbus"] == "单个字符"


def test_census_ignores_nfo_stale_and_unreleased_snapshots() -> None:
    from amane.utils.name_key import match_key

    rows = [
        (
            "AAA-001",
            {
                "javdb": {"series": "系列甲", "title": "片名一"},
                "local_nfo": {"series": "系列乙", "title": "旧NFO片名"},
                "javbus": {"series": "系列丙", "title": "旧", "_stale": {"reason": "x"}},
                "avbase": {"series": "系列丁", "title": "疑", "_identity": {"state": "held"}},
                "dmm": {"series": "系列戊", "title": "放行", "_identity": {"state": "released"}},
            },
        )
    ]
    census = census_from_rows(rows, None)
    assert set(census.films) == {match_key("系列甲"), match_key("系列戊")}
    assert match_key("旧NFO片名") not in census.titles and match_key("片名一") in census.titles


@pytest.mark.asyncio
async def test_repository_series_census_counts_numbers_per_series(repo) -> None:
    from amane.utils.name_key import match_key

    await repo.upsert_metadata("AAA-001", raw={"javdb": {"series": "系列甲", "title": "片名一"}})
    await repo.upsert_metadata("AAA-002", raw={"javdb": {"series": "系列甲", "title": "片名二"}})
    census = await repo.series_census(fresh=True)
    assert set(census.films[match_key("系列甲")]) == {"AAA-001", "AAA-002"}
    assert set(census.other_films("系列甲", "AAA-001")) == {"AAA-002"}
    assert census.canon is not None and census.canon("AV Debut") == census.canon("デビュー作品") is not None


@pytest.mark.asyncio
async def test_repository_series_census_reads_only_needed_fields_with_the_same_filters(repo) -> None:
    """SQL 取字段的口径与 ``census_from_rows`` 一致: 跳过旧 NFO (含带语言的键)、旧快照与没放行的; 丢弃的片不数."""
    from amane.utils.name_key import match_key

    await repo.upsert_metadata(
        "AAA-001",
        raw={
            "javdb": {"series": "系列甲", "title": "片名一", "plot": "很长的简介" * 50},
            "local_nfo": {"series": "系列乙", "title": "旧NFO片名"},
            "javbus": {"series": "系列丙", "title": "旧", "_stale": {"reason": "x"}},
            "avbase": {"series": "系列丁", "title": "疑", "_identity": {"state": "held"}},
            "dmm:ja": {"series": "系列戊", "title": "放行", "_identity": {"state": "released"}},
        },
    )
    census = await repo.series_census(fresh=True)
    assert set(census.films) == {match_key("系列甲"), match_key("系列戊")}
    assert match_key("旧NFO片名") not in census.titles


@pytest.mark.asyncio
async def test_concurrent_series_census_loads_run_once(repo, monkeypatch) -> None:
    import asyncio

    from amane.db import series_census as module

    await repo.upsert_metadata("AAA-001", raw={"javdb": {"series": "系列甲", "title": "片名一"}})
    calls: list[int] = []
    real = module.census_from_rows

    def counting(rows, canon, **kwargs):
        calls.append(1)
        return real(rows, canon, **kwargs)

    monkeypatch.setattr(module, "census_from_rows", counting)
    await repo.series_census(fresh=True)
    calls.clear()
    module._CACHE.clear()
    results = await asyncio.gather(*(repo.series_census() for _ in range(5)))
    assert len(calls) == 1 and all(r is results[0] for r in results)


_LONG = "とても長い架空の系列名ここまで"


@pytest.mark.parametrize(
    ("title", "rejected"),
    [
        pytest.param(f"{_LONG} 14", False, id="空格加卷号"),
        pytest.param(f"{_LONG}。 67 副題が続く", False, id="句点后加卷号再接副题"),
        pytest.param(f"{_LONG} 5 夏休みSP", False, id="卷号后接特辑"),
        pytest.param(f"{_LONG}VOL.3", False, id="VOL写法"),
        pytest.param(f"{_LONG} 第5弾", False, id="第N弾"),
        pytest.param(f"{_LONG} Ⅱ", False, id="罗马数字"),
        pytest.param(f"{_LONG} 4時間", True, id="数字后接单位是片长不是卷号"),
        pytest.param(f"{_LONG}14人", True, id="数字后接人是人数"),
        pytest.param(f"{_LONG} 総集編", True, id="后面不是卷号"),
        pytest.param(_LONG, True, id="与片名相同"),
    ],
)
def test_series_followed_by_a_volume_number_is_not_the_whole_title(title: str, rejected: bool) -> None:
    """片名 = 系列名 + 独立卷号 是标准写法, 系列名占了片名大部分也不算整句片名; 数字后面直接跟字 (片长 / 人数) 不算卷号."""
    why = not_a_series_reason(_LONG, titles=[title], tags=[])
    assert (why == "是整句片名") is rejected


def test_truncated_series_gives_way_to_the_complete_spelling() -> None:
    """站点截短的系列名 (省略号结尾) 在别的来源给了完整写法时不取; 没有完整写法可比时照旧."""
    gate = build_series_gate([("javbus", f"{_LONG[:8]}…"), ("javdb", _LONG)], titles=[], tags=[])
    assert gate.allowed == {"javdb"} and "截断" in gate.rejected["javbus"]
    alone = build_series_gate([("javbus", f"{_LONG[:8]}…")], titles=[], tags=[])
    assert alone.allowed == {"javbus"} and alone.rejected == {}
    unrelated = build_series_gate([("javbus", "別の系列…"), ("javdb", _LONG)], titles=[], tags=[])
    assert "截断" not in unrelated.rejected.get("javbus", "")  # 不是别人的开头: 不算截断 (照多数 / 打平的规则处理)


@pytest.mark.parametrize(
    ("titles", "official_allowed"),
    [
        pytest.param([_LONG], True, id="首卷片名就是系列名"),
        pytest.param([f"{_LONG} 花子"], True, id="片名是系列名加女优名"),
        pytest.param([f"{_LONG} 架空花子", _LONG[:6]], True, id="别站登记的短片名"),
        pytest.param([f"{_LONG} 架空花子", f"{_LONG[:9]}…"], True, id="别站截断的片名"),
    ],
)
def test_official_series_named_after_the_title_is_kept(titles: list[str], official_allowed: bool) -> None:
    """官方来源的系列名不查整句片名 (以片名命名的系列是站点登记的); 同样的值来自非官方来源仍按整句片名拒."""
    official = build_series_gate([("dmm", _LONG), ("javbus", "別の系列")], titles=titles, tags=[])
    assert ("dmm" in official.allowed) is official_allowed and "官方" in official.rejected["javbus"]
    unofficial = build_series_gate([("javbus", _LONG)], titles=titles, tags=[])
    assert unofficial.rejected == {"javbus": "是整句片名"}


def test_official_series_still_goes_through_the_shape_checks() -> None:
    """官方来源免整句片名与类型标签两条 (片商官网把系列也列成标签, 见 ``test_official_series_also_listed_as_a_tag_passes``):
    单个字符、截断残片照旧拒."""
    gate = build_series_gate(
        [("dmm", "B"), ("official", "in…"), ("mgstage", "AV Debut")], titles=["B"], tags=["AV Debut"]
    )
    assert gate.allowed == {"mgstage"}
    assert gate.rejected == {
        "dmm": "单个字符",
        "official": "省略号截断的残片, 不是完整的系列名",
    }


# --- 截断写法按库内完整写法补全 (MEYD-115 一类) ---

_CUT = "本番なしのマットヘルスに行って出てきたのは…"
_FULL = "本番なしのマットヘルスに行って出てきたのは隣家の高慢な美人妻。"


def _cut_rows():
    return [
        ("MEYD-156", {"dmm": {"title": "a", "series": _FULL}, "javbus": {"title": "a", "series": _CUT}}),
        ("MEYD-175", {"dmm": {"title": "b", "series": _FULL}, "r18dev:jp": {"title": "b", "series": _CUT}}),
        ("MEYD-115", {"dmm": {"title": "c", "series": _CUT}}),
    ]


def test_truncated_series_completed_from_same_label_films() -> None:
    census = census_from_rows(_cut_rows(), None)
    assert census.full_writing(_CUT, "MEYD-115") == _FULL
    assert census.full_writing(_FULL, "MEYD-115") is None  # 不是截断写法


def test_truncated_series_not_completed_across_labels_or_when_ambiguous() -> None:
    census = census_from_rows(_cut_rows(), None)
    assert census.full_writing(_CUT, "ABC-001") is None  # 别的厂牌番号: 不借
    rows = [
        *_cut_rows(),
        (
            "MEYD-200",
            {"dmm": {"title": "d", "series": _CUT[:-1] + "別の続き"}, "javbus": {"title": "d", "series": _CUT}},
        ),
    ]
    assert census_from_rows(rows, None).full_writing(_CUT, "MEYD-115") is None  # 两种完整写法: 定不了


@pytest.mark.asyncio
async def test_engine_completes_truncated_series_from_census() -> None:
    census = census_from_rows(_cut_rows(), None)
    meta = MediaMetadata.model_validate({"number": "MEYD-115", "title": "片名", "series": _CUT})
    result = await aggregate(
        SearchQuery("MEYD-115"),
        {"dmm": MockCrawler(meta)},
        defaultdict(lambda: ["dmm"]),
        series_census=census,
    )
    assert result.metadata.series == _FULL
    assert "truncated_completed" in result.field_notes.get("series", [])


def _facts(number: str = "SSIS-001", *, studio=(), publisher=(), directors=(), release=None):
    from amane.aggregate.series_gate import FilmFacts, name_keys

    return FilmFacts(
        number,
        frozenset(k for v in studio for k in name_keys(v)),
        frozenset(k for v in publisher for k in name_keys(v)),
        frozenset(k for v in directors for k in name_keys(v)),
        release,
    )


def _peer_census(series: str, peers: list, *, runs=None, catalog=()):
    """官方给了 ``series`` 的几部片 (``peers``) 与它们的资料."""
    from amane.aggregate.series_gate import SeriesCensus
    from amane.utils.name_key import match_key

    key = match_key(series)
    return SeriesCensus(
        {key: {p.number: () for p in peers}},
        {},
        _canon(),
        official={key: frozenset(p.number for p in peers)},
        facts={p.number.upper(): p for p in peers},
        catalog={key: tuple(catalog)},
        runs=runs or {},
    )


def _third_party(value: str, census, facts, number: str = "SSIS-001", key: str = "javdb"):
    return build_series_gate([(key, value)], titles=["本片の片名"], tags=[], census=census, number=number, facts=facts)


def test_unofficial_single_site_series_without_official_backing_is_rejected() -> None:
    """(12-21 审计 P5, 用户 A-20/A-21) 官方没给、只有 javdb 单站给的系列名, 库里也没有官方来源的同名系列: 不取."""
    census = _census({"単独系列": {"AAA-002": ["別の片名"]}})  # 别的片也只是非官方站给的
    gate = _third_party("単独系列", census, _facts())
    assert gate.allowed == set()
    assert "官方" in gate.rejected["javdb"]
    assert _third_party("単独系列", _census({}), _facts()).allowed == set()  # 库里完全没有这个系列名


def test_series_agreed_by_two_unofficial_sites_is_not_enough_without_official_backing() -> None:
    """用户口径里没有「两个独立站一致」这条路 (上一版自己加的解读, 12-21 去掉): 没有官方同名系列, 几个站说都不取."""
    gate = build_series_gate(
        [("javdb", "多站系列"), ("avbase", "多站系列")],
        titles=["本片の片名"],
        tags=[],
        census=_census({}),
        number="SSIS-001",
        facts=_facts(),
    )
    assert gate.allowed == set() and set(gate.rejected) == {"javdb", "avbase"}


def test_first_part_with_two_likenesses_is_adopted() -> None:
    """补认第一部: 第三方给了系列名、官方给过同名系列, 同片商 + 同前缀 (2 项) 直接取."""
    peer = _facts("SSIS-050", studio=["エスワン"], publisher=["エスワン"], directors=["監督乙"])
    census = _peer_census("有佐証系列", [peer])
    gate = _third_party("有佐証系列", census, _facts(studio=["エスワン"], directors=["監督甲"]))
    assert gate.allowed == {"javdb"} and gate.pending == {}


def test_first_part_with_one_likeness_goes_to_review() -> None:
    peer = _facts("ABC-050", studio=["エスワン"], directors=["監督乙"])
    census = _peer_census("有佐証系列", [peer])
    gate = _third_party("有佐証系列", census, _facts(studio=["エスワン"]))
    assert gate.allowed == set()
    assert set(gate.pending) == {"javdb"}
    pending = gate.pending["javdb"]
    assert pending.value == "有佐証系列" and pending.points == ("同片商",) and pending.peer == "ABC-050"
    assert "同片商" in gate.rejected["javdb"] and "待审" in gate.rejected["javdb"]


def test_first_part_with_no_likeness_is_rejected() -> None:
    peer = _facts("ABC-050", studio=["エスワン"], publisher=["甲社"], directors=["監督乙"])
    census = _peer_census("有佐証系列", [peer])
    gate = _third_party("有佐証系列", census, _facts(studio=["別片商"], publisher=["乙社"], directors=["監督丙"]))
    assert gate.allowed == set() and gate.pending == {}
    assert "相似" in gate.rejected["javdb"]


def test_same_director_needs_both_sides_to_have_one() -> None:
    peer = _facts("ABC-050", directors=[])
    census = _peer_census("有佐証系列", [peer])
    gate = _third_party("有佐証系列", census, _facts("SSIS-001", directors=[]))
    assert gate.pending == {} and gate.allowed == set()


def test_official_catalog_gives_the_backing_and_the_prefix() -> None:
    """官方系列清单 (没有片商 / 导演资料, 只有番号) 也算官方给过同名系列; 前缀相同算一项."""
    from amane.aggregate.series_gate import FilmFacts

    census = _peer_census("清单系列", [], catalog=[FilmFacts("SSIS-070")])
    gate = _third_party("清单系列", census, _facts())
    assert set(gate.pending) == {"javdb"} and gate.pending["javdb"].points == ("番号前缀相同",)


def test_new_prefix_after_999_counts_as_the_same_prefix() -> None:
    """满 999 以后换新前缀: 同厂牌下旧前缀最大号 >= 900, 新前缀最早发行日落在旧前缀最后发行日之后 1 年内."""
    from datetime import date

    from amane.aggregate.series_gate import PrefixRun

    old = _facts("ABC-100", publisher=["甲社"])
    runs = {("甲社", "ABC"): PrefixRun(999, date(2015, 1, 1), date(2018, 6, 1))}
    census = _peer_census("接续系列", [old], runs=runs)
    mine = _facts("ABD-001", publisher=["甲社"], release=date(2018, 9, 1))
    likeness = census.likeness("接续系列", mine)
    assert likeness is not None and likeness.points[0] == "同厂牌" and "接续" in likeness.points[1]
    assert _third_party("接续系列", census, mine, number="ABD-001").allowed == {"javdb"}  # 同厂牌 + 前缀接续 = 2 项
    # 隔了一年多不算接续 (只剩同厂牌 1 项, 进待审)
    late = _facts("ABD-001", publisher=["甲社"], release=date(2019, 9, 1))
    assert _third_party("接续系列", census, late, number="ABD-001").pending["javdb"].points == ("同厂牌",)
    # 旧前缀最大号不到 900 不算
    short = {("甲社", "ABC"): PrefixRun(300, date(2015, 1, 1), date(2018, 6, 1))}
    gate = _third_party("接续系列", _peer_census("接续系列", [old], runs=short), mine, number="ABD-001")
    assert gate.pending["javdb"].points == ("同厂牌",)


def test_series_backing_only_counts_other_numbers() -> None:
    own = _facts("SSIS-001", studio=["エスワン"], publisher=["エスワン"])
    census = _peer_census("有佐証系列", [own])
    assert _third_party("有佐証系列", census, own).allowed == set()


def test_without_census_series_gate_keeps_the_old_lenient_behaviour() -> None:
    assert build_series_gate([("javdb", "単独系列")], titles=[], tags=[]).allowed == {"javdb"}


def test_census_records_which_numbers_have_the_series_from_an_official_source() -> None:
    rows = [
        ("AAA-001", {"dmm": {"series": "系列甲", "title": "一"}, "javdb": {"series": "系列乙", "title": "一"}}),
        ("AAA-002", {"javdb": {"series": "系列甲", "title": "二"}}),
    ]
    census = census_from_rows(rows, None)
    assert census.official_elsewhere("系列甲", "AAA-002") is True
    assert census.official_elsewhere("系列甲", "AAA-001") is False
    assert census.official_elsewhere("系列乙", "AAA-002") is False


@pytest.mark.asyncio
async def test_engine_notes_the_gate_rejection_when_a_single_unofficial_site_series_is_refused() -> None:
    """(12-21) 闸门明确拒绝的系列写进字段笔记 ``gate_rejected:<来源>:<理由>``, 离线重算据此把「变空」当成规则的结果自动采用."""
    meta = MediaMetadata.model_validate({"number": "SSIS-001", "title": "片名", "series": "只有一个站说的系列"})
    result = await aggregate(
        SearchQuery("SSIS-001"),
        {"javdb": MockCrawler(meta)},
        defaultdict(lambda: ["javdb"]),
        series_census=census_from_rows([], None),
    )
    assert not result.metadata.series
    assert any(n.startswith("gate_rejected:javdb:") for n in result.field_notes.get("series", []))


@pytest.mark.asyncio
async def test_repository_census_carries_peer_facts_catalog_and_prefix_runs(repo) -> None:
    """(12-21 补认第一部) 载入库内统计时带上官方同名系列里各片的片商 / 厂牌 / 导演 / 发行日、官方系列清单作品、(厂牌, 前缀) 的发行范围."""
    from datetime import date

    from amane.aggregate.series_gate import PrefixRun, number_serial
    from amane.db.models import SeriesCatalog, SeriesCatalogWork
    from amane.utils.name_key import match_key

    for number, release in (("ABC-998", "2018-05-01"), ("ABC-999", "2018-06-01")):
        await repo.upsert_metadata(
            number,
            studio="片商甲",
            publisher="厂牌乙",
            directors=["監督丙"],
            release=release,
            raw={"dmm": {"series": "系列甲", "title": f"片名{number}"}},
        )
    async with repo._write_session() as session:
        catalog = SeriesCatalog(dmm_series_id="9", name="清单系列")
        session.add(catalog)
        await session.flush()
        assert catalog.id is not None
        session.add(
            SeriesCatalogWork(catalog_id=catalog.id, number="XYZ-010", release="2019-01-01", content_id="1xyz00010")
        )
        session.add(SeriesCatalogWork(catalog_id=catalog.id, number="XYZ-011", content_id="1xyz00011", in_source=False))
        session.add(SeriesCatalogWork(catalog_id=catalog.id, number="XYZ-012", content_id="不是编号"))
        await session.commit()

    census = await repo.series_census(fresh=True)
    peers = {p.number: p for p in census.official_peers("系列甲", "ABC-001")}
    assert set(peers) == {"ABC-998", "ABC-999"}
    assert peers["ABC-999"].studios == {match_key("片商甲")} and peers["ABC-999"].directors == {match_key("監督丙")}
    assert peers["ABC-999"].release == date(2018, 6, 1)
    assert census.runs[(match_key("厂牌乙"), "ABC")] == PrefixRun(999, date(2018, 5, 1), date(2018, 6, 1))
    assert {w.number for w in census.official_peers("清单系列", "SSIS-001")} == {"XYZ-010", "XYZ-011", "XYZ-012"}
    # 来源不再列出的作品、拆不出商品编号的作品不作「清单列有本片」的依据
    assert census.listed == {("1", "xyz", "10"): frozenset({match_key("清单系列")})}
    assert number_serial("ABC-999") == 999


@pytest.mark.asyncio
async def test_engine_turns_a_one_likeness_candidate_into_a_pending_review_not_a_value() -> None:
    """补认第一部: 相似点只有 1 项的第三方系列名不取, 转人工审 (系列规则待审, 选「网上」补认, 选「NFO」不补认)."""
    from amane.aggregate.series_gate import FilmFacts, SeriesCensus
    from amane.utils.name_key import match_key

    key = match_key("第一部系列")
    census = SeriesCensus(
        {key: {"ZZZ-002": ()}},
        {},
        _canon(),
        official={key: frozenset({"ZZZ-002"})},
        facts={"ZZZ-002": FilmFacts("ZZZ-002", frozenset({match_key("片商甲")}))},
    )
    meta = MediaMetadata.model_validate(
        {"number": "SSIS-001", "title": "片名", "series": "第一部系列", "studio": "片商甲", "publisher": "别厂牌"}
    )
    result = await aggregate(
        SearchQuery("SSIS-001"), {"javdb": MockCrawler(meta)}, defaultdict(lambda: ["javdb"]), series_census=census
    )
    assert not result.metadata.series
    review = next(r for r in result.rule_reviews if r["field"] == "series")
    assert review["value"] == "第一部系列" and review["alternative"] == ""
    assert "同片商" in review["reason"] and "补认第一部待审" in review["reason"]
    assert any(n.startswith("gate_rejected:javdb:") for n in result.field_notes.get("series", []))


@pytest.mark.asyncio
async def test_engine_adopts_a_two_likeness_candidate() -> None:
    from amane.aggregate.series_gate import FilmFacts, SeriesCensus
    from amane.utils.name_key import match_key

    key = match_key("第一部系列")
    census = SeriesCensus(
        {key: {"SSIS-002": ()}},
        {},
        _canon(),
        official={key: frozenset({"SSIS-002"})},
        facts={"SSIS-002": FilmFacts("SSIS-002", frozenset({match_key("片商甲")}))},
    )
    meta = MediaMetadata.model_validate(
        {"number": "SSIS-001", "title": "片名", "series": "第一部系列", "studio": "片商甲"}
    )
    result = await aggregate(
        SearchQuery("SSIS-001"), {"javdb": MockCrawler(meta)}, defaultdict(lambda: ["javdb"]), series_census=census
    )
    assert result.metadata.series == "第一部系列"
    assert not [r for r in result.rule_reviews if r["field"] == "series"]


_OWN, _NAMESAKE = "5527id00009", "5534id00009"  # 同一番号的两部片: 商品编号的店铺前缀不同


def _listing_census(rows: list[tuple[str, str, str | None]]):
    """官方系列清单的作品: (系列名, 番号, 商品编号); 库里没有任何片给过这些系列."""
    return census_from_rows([], None, catalog_rows=[(name, number, None, cid) for name, number, cid in rows])


def _product_facts(*cids: str):
    return replace(_facts("ID-009"), products=frozenset(p.product for cid in cids if (p := parse_cid(cid)) is not None))


@pytest.mark.parametrize(
    ("listed", "cids", "expected"),
    [
        pytest.param([("清单系列", "ID-009", _OWN)], [_OWN], {"javbus"}, id="listed"),
        pytest.param([("清单系列", "ID-009", "5527id009")], ["5527id00009so"], {"javbus"}, id="padding-and-suffix"),
        pytest.param([("清单●列", "ID-009", _OWN)], [_OWN], {"javbus"}, id="masked-catalog-name"),
        # 只有番号相同: 清单里是同番号的另一部片, 照旧比相似点 (番号前缀 1 项, 转人工审).
        pytest.param([("清单系列", "ID-009", _NAMESAKE), ("清单系列", "ID-010", None)], [_OWN], set(), id="namesake"),
        pytest.param([("清单系列", "ID-009", _OWN), ("清单系列", "ID-010", None)], [], set(), id="film-without-cid"),
        pytest.param(
            [("清单系列", "ID-009", None), ("清单系列", "ID-010", None)], [_OWN], set(), id="work-without-cid"
        ),
        pytest.param([("别的系列", "ID-009", _OWN), ("清单系列", "ID-010", None)], [_OWN], set(), id="other-series"),
    ],
)
def test_official_catalog_listing_this_very_film_settles_the_series(
    listed: list[tuple[str, str, str | None]], cids: list[str], expected: set[str]
) -> None:
    """官方系列清单按商品编号列有本片, 且系列名与第三方给的同名: 直接取, 不比相似点."""
    gate = _third_party("清单系列", _listing_census(listed), _product_facts(*cids), number="ID-009", key="javbus")
    assert gate.allowed == expected
    assert set(gate.pending) == ({"javbus"} - expected)


def test_catalog_listing_beats_other_spellings_but_not_official_sources_or_doubted_sites() -> None:
    census = _listing_census([("清单系列", "ID-009", _OWN)])

    def gate(candidates: list[tuple[str, str]], untrusted: tuple[str, ...] = ()):
        facts = _product_facts(_OWN)
        return build_series_gate(
            candidates, titles=["片名"], tags=[], census=census, number="ID-009", untrusted=untrusted, facts=facts
        )

    both = gate([("javdb", "别的写法"), ("javbus", "清单系列")])
    assert both.allowed == {"javbus"} and "清单" in both.rejected["javdb"]
    assert gate([("dmm", "官方系列"), ("javbus", "清单系列")]).allowed == {"dmm"}
    assert gate([("javbus", "清单系列")], untrusted=("javbus",)).allowed == set()
    # 清单列有本片不等于系列名成立: 单个来源都没给时不凭空补.
    assert gate([]).allowed == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("still_cid", "expected"),
    [pytest.param(_OWN, "清单系列", id="own-cid"), pytest.param(_NAMESAKE, None, id="namesake-cid")],
)
async def test_engine_adopts_a_series_whose_catalog_lists_the_film(still_cid: str, expected: str | None) -> None:
    """文件片长排除了 DMM (同番号的另一部), 只剩第三方站: 它的剧照带着本片的商品编号, 清单列有这个编号才取它的系列名."""

    def still(cid: str) -> str:
        return f"https://pics.dmm.co.jp/digital/video/{cid}/{cid}-1.jpg"

    base = {"number": "ID-009", "title": "本片的片名"}
    javbus = {**base, "series": "清单系列", "runtime": 144, "release": "2019-02-22", "extrafanart": [still(still_cid)]}
    dmm = {
        "number": "ID-009",
        "title": "同番号的另一部",
        "runtime": 247,
        "release": "2026-03-27",
        "source_url": f"https://video.dmm.co.jp/av/content/?id={_NAMESAKE}",
    }
    nfo = MediaMetadata.model_validate({**base, "series": "旧资料系列", "extrafanart": [still(_OWN)]})
    minutes = file_duration(143.6)
    result = await aggregate(
        SearchQuery("ID-009", file_duration=minutes),
        {
            "dmm": MockCrawler(MediaMetadata.model_validate(dmm)),
            "javbus": MockCrawler(MediaMetadata.model_validate(javbus)),
            "local_nfo": MockCrawler(nfo),
        },
        defaultdict(lambda: ["dmm", "javbus", "local_nfo"]),
        witness=FileWitness(view=None, file_duration=minutes),
        series_census=_listing_census([("清单系列", "ID-009", _OWN), ("清单系列", "ID-010", None)]),
    )
    assert "dmm" in {item["site"] for item in result.excluded_sources}
    assert result.metadata.series == expected
    assert [r["field"] for r in result.rule_reviews if r["field"] == "series"] == ([] if expected else ["series"])


def test_film_facts_follow_the_facet_rules_so_names_match_the_stored_spelling() -> None:
    """本片的片商 / 导演先按分类治理规则收敛 (别名改成标准名), 才与库里别的片落库后的写法对得上."""
    from amane.aggregate.engine import _film_facts
    from amane.db.facet_rules import rules_from_rows
    from amane.db.models import FacetKind, FacetRuleAction
    from amane.utils.name_key import match_key

    rules = rules_from_rows([(FacetKind.STUDIO, "別名片商", FacetRuleAction.ALIAS, "標準片商", None)])
    meta = MediaMetadata.model_validate({"number": "SSIS-001", "studio": "別名片商", "directors": ["監督甲"]})
    facts = _film_facts("SSIS-001", [meta], rules)
    assert facts.studios == {match_key("標準片商")} and facts.directors == {match_key("監督甲")}
    assert _film_facts("SSIS-001", [meta]).studios == {match_key("別名片商")}


@pytest.mark.asyncio
async def test_loop_keeps_running_while_series_census_is_built(repo, monkeypatch) -> None:
    """(fork) 佐证统计在线程里算."""
    from amane.db import series_census as module
    from tests.loop_heartbeat import heartbeat

    await repo.upsert_metadata("AAA-001", raw={"javdb": {"series": "系列甲", "title": "片名一"}})
    async with heartbeat() as monitor:
        monkeypatch.setattr(module, "census_from_rows", monitor.guard(module.census_from_rows))
        await repo.series_census(fresh=True)
    assert monitor.alive == {"census_from_rows": True}


# ---- 片名样的系列名: 另有一部片在用就采用 (清单 A-21) ----

_SHARED = "放課後の図書室で待っていた二人の秘密"


def _shared_census(peer_titles: list[str], peer):
    from amane.aggregate.series_gate import SeriesCensus
    from amane.utils.name_key import match_key

    return SeriesCensus(
        {match_key(_SHARED): {peer.number: tuple(match_key(t) for t in peer_titles)}},
        {},
        _canon(),
        facts={peer.number.upper(): peer},
    )


def _shared_gate(census, facts, title: str, number: str = "AAA-001"):
    return build_series_gate([("javdb", _SHARED)], titles=[title], tags=[], census=census, number=number, facts=facts)


@pytest.mark.parametrize(
    ("peer_number", "studio"),
    [("BBB-002", "片商甲"), ("AAA-002", "片商乙")],  # 同片商; 同番号前缀
)
@pytest.mark.parametrize("title", [f"{_SHARED} 甲野花子", f"新人 {_SHARED}の続き 完全版"])
def test_title_like_series_used_by_another_film_is_adopted(peer_number: str, studio: str, title: str) -> None:
    """第三方给的系列名是片名的整句或一段, 另一部片也在用, 且同片商或同番号前缀: 官方没给过也取."""
    census = _shared_census([f"{_SHARED} 乙川雪子"], _facts(peer_number, studio=[studio]))
    gate = _shared_gate(census, _facts("AAA-001", studio=["片商甲"]), title)
    assert gate.allowed == {"javdb"} and gate.pending == {}


def test_title_like_series_from_the_first_work_is_adopted() -> None:
    """系列名是第一部的片名, 本片片名与它不同 (只是别的那部片的片名含有它)."""
    census = _shared_census([_SHARED], _facts("AAA-002", studio=["片商甲"]))
    gate = _shared_gate(census, _facts("AAA-001", studio=["片商甲"]), "別の片名")
    assert gate.allowed == {"javdb"}


def test_title_like_series_peer_with_one_identical_title_but_another_performer_counts() -> None:
    """另一部片有的来源片名与本片一模一样, 别的来源带着别的演员名: 是另一部片 (同名系列的不同作品)."""
    census = _shared_census([_SHARED, f"{_SHARED} 乙川雪子"], _facts("AAA-002", studio=["片商甲"]))
    gate = _shared_gate(census, _facts("AAA-001", studio=["片商甲"]), _SHARED)
    assert gate.allowed == {"javdb"}


def test_title_like_series_used_only_by_this_film_stays_rejected() -> None:
    census = _shared_census([f"{_SHARED} 甲野花子"], _facts("AAA-001", studio=["片商甲"]))
    gate = _shared_gate(census, _facts("AAA-001", studio=["片商甲"]), f"{_SHARED} 甲野花子")
    assert gate.allowed == set()


def test_title_like_series_needs_a_similar_peer() -> None:
    """另一部片在片商、厂牌、番号前缀上都对不上 (只是重名): 不取."""
    census = _shared_census([f"{_SHARED} 乙川雪子"], _facts("BBB-002", studio=["片商乙"]))
    gate = _shared_gate(census, _facts("AAA-001", studio=["片商甲"]), f"{_SHARED} 甲野花子")
    assert gate.allowed == set()


def test_series_outside_every_title_still_needs_official_backing() -> None:
    census = _shared_census(["別の片名その二"], _facts("AAA-002", studio=["片商甲"]))
    gate = _shared_gate(census, _facts("AAA-001", studio=["片商甲"]), "別の片名")
    assert gate.allowed == set() and "官方" in gate.rejected["javdb"]


@pytest.mark.asyncio
async def test_series_title_a21_targets_only_films_without_an_official_series() -> None:
    from amane.handlers.rule_targets import MOVIE_TARGETS

    shared = {"javdb": {"series": _SHARED}}
    films = [
        (1, [], shared),
        (2, [], shared | {"dmm": {"series": "官方系列"}}),  # 官方有系列名: 只认官方, 不受影响
        (3, [], {"javdb": {"series": "只有一部在用"}}),
    ]

    class Repo:
        async def series_census(self, *, fresh: bool = False):
            return census_from_rows([("AAA-001", shared), ("AAA-002", shared)], None)

        async def iter_live_raws(self):
            for film in films:
                yield film

    assert await MOVIE_TARGETS["series-title-a21"](Repo(), None, None) == {1}  # type: ignore[arg-type]


# ---- 系列页取证与单字母系列名 (清单 A-21) ----

_FIRST = "一週間の禁欲の果てに彼女の親友と僕だけで過ごした彼女不在の2日間。"
_SECOND = "一週間の禁欲の果てに彼女のルームメイトと僕だけで過ごした彼女不在の3日間。 甲野花子"


def _listed_gate(census, facts, title: str):
    return build_series_gate([("javdb", _FIRST)], titles=[title], tags=[], census=census, number="AAA-001", facts=facts)


def test_series_page_works_count_as_other_films_using_the_name() -> None:
    """来源站系列页列出的别的作品 (库里没有) 也算「不止一部」, 番号前缀相同作辅助确认; 片名与系列名几乎一样也算片名样."""
    raw = {"javdb": {"series": _FIRST, "title": _SECOND, "series_works": [["AAA-001", _SECOND], ["AAA-000", "x"]]}}
    census = census_from_rows([("AAA-001", raw)], None)
    assert _listed_gate(census, _facts("AAA-001"), _SECOND).allowed == {"javdb"}
    alone = {"javdb": {"series": _FIRST, "title": _SECOND, "series_works": [["AAA-001", _SECOND]]}}
    assert _listed_gate(census_from_rows([("AAA-001", alone)], None), _facts("AAA-001"), _SECOND).allowed == set()
    other = {"javdb": {"series": _FIRST, "title": _SECOND, "series_works": [["BBB-000", "x"]]}}
    assert _listed_gate(census_from_rows([("AAA-001", other)], None), _facts("AAA-001"), _SECOND).allowed == set()


def test_series_works_fetched_this_scrape_extend_the_census() -> None:
    census = census_from_rows([], None)
    assert census.needs_series_page(_FIRST, "AAA-001", [_FIRST])
    extended = census.with_works([(_FIRST, [["AAA-000", "x"]])])
    assert not extended.needs_series_page(_FIRST, "AAA-001", [_FIRST])
    assert census.needs_series_page(_FIRST, "AAA-001", [_FIRST])  # 原统计不变


def test_series_page_is_only_fetched_for_title_like_names() -> None:
    plain = census_from_rows([("AAA-001", {"javdb": {"series": _FIRST, "title": "まったく別の話"}})], None)
    assert not plain.needs_series_page(_FIRST, "AAA-001")
    assert plain.needs_series_page(_FIRST, "AAA-001", [_FIRST + " 第二話"])  # 本次页面的片名带着它
    own = census_from_rows([("AAA-001", {"javdb": {"series": _FIRST, "title": _FIRST}})], None)
    assert own.needs_series_page(_FIRST, "AAA-001")
    other = census_from_rows([("BBB-002", {"dmm": {"title": _FIRST}})], None)
    assert other.needs_series_page(_FIRST, "AAA-001")  # 是别的番号的整句片名


def test_single_letter_series_goes_to_review() -> None:
    gate = build_series_gate([("javbus", "B")], titles=["別の片名"], tags=[])
    assert gate.allowed == set() and gate.pending["javbus"].value == "B" and gate.pending["javbus"].points == ()
    assert build_series_gate([("javbus", "あ")], titles=["別の片名"], tags=[]).pending == {}


@pytest.mark.asyncio
async def test_series_evidence_films_picks_javdb_without_peers_and_single_letters() -> None:
    from types import SimpleNamespace

    from amane.handlers.rule_targets import series_evidence_films

    films = {
        1: ("AAA-001", {"javdb": {"series": _FIRST, "title": _FIRST}}),
        2: ("BBB-001", {"javbus": {"series": "B"}}),
        3: ("CCC-001", {"javdb": {"series": "官方也给了的系列"}, "dmm": {"series": "官方系列"}}),
        4: ("DDD-001", {"javdb": {"series": "抓过系列页的系列", "series_works": [["DDD-000", "x"]]}}),
    }

    class Repo:
        async def series_census(self, *, fresh: bool = False):
            return census_from_rows(list(films.values()), None)

        async def iter_live_raws(self):
            for key, (_number, raw) in films.items():
                yield key, [], raw

        async def get_metadata(self, metadata_id: int):
            return SimpleNamespace(number=films[metadata_id][0], series=None, content_type="censored", variant="")

    found = await series_evidence_films(Repo())  # type: ignore[arg-type]
    assert [(number, site) for number, _type, _variant, site in found] == [("AAA-001", "javdb"), ("BBB-001", "")]
