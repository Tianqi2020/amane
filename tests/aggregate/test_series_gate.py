"""系列取值的闸 (用户 12-19 核实报告 #5): 官方来源有系列名只认官方; 明显不是系列名的值 (单字符 / 类型标签 / 整句片名) 不取."""

from amane.aggregate.series_gate import build_series_gate, not_a_series_reason

TITLES = ["彼女の姉と禁断の関係を結んだ夏休みの一週間"]
TAGS = ["AV Debut", "单体作品"]


def test_obviously_not_a_series() -> None:
    assert not_a_series_reason("B", titles=TITLES, tags=TAGS) == "单个字符"
    assert "类型标签" in (not_a_series_reason("AV Debut", titles=TITLES, tags=TAGS) or "")
    assert "整句片名" in (not_a_series_reason(TITLES[0], titles=TITLES, tags=TAGS) or "")
    # 系列名包含了整个片名也不是系列名
    assert "整句片名" in (not_a_series_reason(f"{TITLES[0]}!", titles=TITLES, tags=TAGS) or "")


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
