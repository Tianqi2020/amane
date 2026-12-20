"""系列取值的闸 (用户 12-19 核实报告 #5): 官方来源有系列名只认官方; 明显不是系列名的值 (单字符 / 类型标签 / 整句片名) 不取."""

import pytest

from amane.aggregate.series_gate import build_series_gate, not_a_series_reason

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
    """官方来源只免整句片名一条: 单个字符、截断残片、与类型标签相同照旧拒."""
    gate = build_series_gate(
        [("dmm", "B"), ("official", "in…"), ("mgstage", "AV Debut")], titles=["B"], tags=["AV Debut"]
    )
    assert gate.allowed == set()
    assert gate.rejected == {
        "dmm": "单个字符",
        "official": "省略号截断的残片, 不是完整的系列名",
        "mgstage": "与影片的类型标签相同, 是类别不是系列",
    }
