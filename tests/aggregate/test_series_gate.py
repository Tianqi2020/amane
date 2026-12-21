"""系列取值的闸 (用户 12-19 核实报告 #5): 官方来源有系列名只认官方; 明显不是系列名的值 (单字符 / 类型标签 / 整句片名) 不取."""

from collections import defaultdict

import pytest

from amane.aggregate import aggregate
from amane.aggregate.series_gate import build_series_gate, not_a_series_reason
from amane.crawlers.models import MediaMetadata, SearchQuery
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
    from amane.aggregate.series_gate import SeriesCensus
    from amane.utils.name_key import match_key

    return SeriesCensus(
        {match_key(s): {n: tuple(match_key(t) for t in ts) for n, ts in by.items()} for s, by in films.items()},
        {match_key(t): frozenset(ns) for t, ns in (titles or {}).items()},
        _canon(),
        official={match_key(s): frozenset(ns) for s, ns in (official or {}).items()},
    )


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
        [("javdb", "上司と部下の妻")], titles=["上司と部下の妻"], tags=[], census=census, number="AAA-001"
    )
    assert gate.allowed == {"javdb"}
    # 本片还没进库 (census 里只有别的番号) 也一样
    gate = build_series_gate(
        [("javdb", "上司と部下の妻")], titles=["上司と部下の妻"], tags=[], census=census, number="AAA-009"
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
    ok = build_series_gate([("javdb", "AV Debut")], titles=["別の片名"], tags=["熟女"], census=census, number="X-1")
    assert ok.allowed == {"javdb"}


def test_unofficial_single_character_is_rejected_even_with_census() -> None:
    census = _census({"b": {"AAA-002": ["x"], "AAA-003": ["y"]}})
    gate = build_series_gate([("javbus", "B")], titles=["別の片名"], tags=[], census=census, number="AAA-001")
    assert gate.rejected["javbus"] == "单个字符"


def test_census_ignores_nfo_stale_and_unreleased_snapshots() -> None:
    from amane.db.series_census import census_from_rows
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

    def counting(rows, canon):
        calls.append(1)
        return real(rows, canon)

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
    from amane.db.series_census import census_from_rows

    census = census_from_rows(_cut_rows(), None)
    assert census.full_writing(_CUT, "MEYD-115") == _FULL
    assert census.full_writing(_FULL, "MEYD-115") is None  # 不是截断写法


def test_truncated_series_not_completed_across_labels_or_when_ambiguous() -> None:
    from amane.db.series_census import census_from_rows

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
    from amane.db.series_census import census_from_rows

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


def _single_site(value: str, census, number: str = "SSIS-001", key: str = "javdb"):
    return build_series_gate([(key, value)], titles=["本片の片名"], tags=[], census=census, number=number)


def test_unofficial_single_site_series_without_official_backing_is_rejected() -> None:
    """(12-21 审计 P5, 用户 A-20/A-21) 官方没给、只有 javdb 单站给的系列名, 库里也没有官方来源的同名系列: 不取."""
    census = _census({"単独系列": {"AAA-002": ["別の片名"]}})  # 别的片也只是非官方站给的
    gate = _single_site("単独系列", census)
    assert gate.allowed == set()
    assert "官方" in gate.rejected["javdb"]
    assert _single_site("単独系列", _census({})).allowed == set()  # 库里完全没有这个系列名


def test_unofficial_series_backed_by_official_series_on_another_film_is_kept() -> None:
    """官方在别的片上给过同名系列 (官方漏了这一部): 可补."""
    census = _census({"有佐証系列": {"AAA-002": ["別の片名"]}}, official={"有佐証系列": {"AAA-002"}})
    assert _single_site("有佐証系列", census).allowed == {"javdb"}
    # 佐证只算别的番号: 只有本片自己的官方记录不算
    own = _census({"有佐証系列": {"SSIS-001": ["x"]}}, official={"有佐証系列": {"SSIS-001"}})
    assert _single_site("有佐証系列", own).allowed == set()


def test_unofficial_series_agreed_by_two_independent_sites_is_kept() -> None:
    """不是单站: 两个独立站点组各自给出同一个系列名."""
    gate = build_series_gate(
        [("javdb", "多站系列"), ("avbase", "多站系列")],
        titles=["本片の片名"],
        tags=[],
        census=_census({}),
        number="SSIS-001",
    )
    assert gate.allowed == {"javdb", "avbase"}


def test_without_census_series_gate_keeps_the_old_lenient_behaviour() -> None:
    assert build_series_gate([("javdb", "単独系列")], titles=[], tags=[]).allowed == {"javdb"}


def test_census_records_which_numbers_have_the_series_from_an_official_source() -> None:
    from amane.db.series_census import census_from_rows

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
    from amane.db.series_census import census_from_rows

    meta = MediaMetadata.model_validate({"number": "SSIS-001", "title": "片名", "series": "只有一个站说的系列"})
    result = await aggregate(
        SearchQuery("SSIS-001"),
        {"javdb": MockCrawler(meta)},
        defaultdict(lambda: ["javdb"]),
        series_census=census_from_rows([], None),
    )
    assert not result.metadata.series
    assert any(n.startswith("gate_rejected:javdb:") for n in result.field_notes.get("series", []))
