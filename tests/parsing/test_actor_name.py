"""演员名 name(alias1, alias2) 拆分测试."""

import pytest

from amane.parsing import split_actor_aliases
from amane.parsing.actor_name import year_marked_base

SPLIT_CASES: list[tuple[str, str, list[str]]] = [
    # 全角单组 (DMM 月度页真实形式)
    ("河北彩花（河北彩伽）", "河北彩花", ["河北彩伽"]),
    # 半角单组
    ("Mikami Yua (みかみ ゆあ)", "Mikami Yua", ["みかみ ゆあ"]),
    # 多种分隔符
    ("A（B, C）", "A", ["B", "C"]),
    ("A（B，C）", "A", ["B", "C"]),
    ("A（B、C）", "A", ["B", "C"]),
    ("A（B・C）", "A", ["B", "C"]),
    # 多组括号: 从外向内拆分, 别名保源顺序
    ("A（B）（C）", "A", ["B", "C"]),
    ("A（B）（C、D）", "A", ["B", "C", "D"]),
    # 空白处理
    (" A （ B ） ", "A", ["B"]),
    # 括号不在尾部: 名字中段的括号不拆分
    ("A (B) C", "A (B) C", []),
    ("A（B）C（D）", "A（B）C", ["D"]),
    # 无括号 / 空组 / 空规范名: 原样返回
    ("三上悠亜", "三上悠亜", []),
    ("A（）", "A（）", []),
    ("（B）", "（B）", []),
    ("", "", []),
    ("   ", "", []),
    # 别名与最终规范名相同 → 丢弃
    ("A（A）", "A", []),
    # 年份区分同名的人: 年份不是别名, 整个写法留作名字
    ("佐々木玲奈(2013)", "佐々木玲奈(2013)", []),
    ("松嶋葵（2014）", "松嶋葵（2014）", []),
    ("A（B）（2013）", "A（B）（2013）", []),
    ("A（2013、B）", "A", ["B"]),
    # 同组内别名去重
    ("A（B、B）", "A", ["B"]),
]


@pytest.mark.parametrize(("raw", "expected_name", "expected_aliases"), SPLIT_CASES)
def test_split_actor_aliases(raw: str, expected_name: str, expected_aliases: list[str]) -> None:
    assert split_actor_aliases(raw) == (expected_name, expected_aliases)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("佐々木玲奈(2013)", "佐々木玲奈", id="半角括号"),
        pytest.param("松嶋葵（2014）", "松嶋葵", id="全角括号"),
        pytest.param(" 松嶋葵 （ 2014 ） ", "松嶋葵", id="括号内外有空白"),
        pytest.param("A（B）（2013）", "A（B）", id="只去掉最后一组年份"),
        pytest.param("高瀬りな2020", None, id="没有括号"),
        pytest.param("みゆ（20）", None, id="两位数是年龄, 不是年份"),
        pytest.param("A（1899）", None, id="不在 19xx / 20xx"),
        pytest.param("A（2013、B）", None, id="括号里不只有年份"),
        pytest.param("（2013）", None, id="括号外没有名字"),
        pytest.param("", None, id="空名"),
    ],
)
def test_year_marked_base(raw: str, expected: str | None) -> None:
    assert year_marked_base(raw) == expected


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("A、B", ["A", "B"]),
        ("A（B、C）、D", ["A（B、C）", "D"]),
        ("A(B、C)、D", ["A(B、C)", "D"]),
        ("A[B、C]、D", ["A[B、C]", "D"]),
        ("A（B（C、D）、E）、F", ["A（B（C、D）、E）", "F"]),
        ("A、B）、C", ["A", "B）", "C"]),  # 多出来的右括号
        ("A（B、C", ["A（B、C"]),  # 没闭合的左括号: 后面都不切
        ("", [""]),
        ("A", ["A"]),
    ],
)
def test_split_outside_brackets(text: str, parts: list[str]) -> None:
    import re

    from amane.parsing import split_outside_brackets

    assert split_outside_brackets(text, re.compile("、")) == parts


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("晶エリー（新井エリー", True),
        ("大沢佑香）", True),
        ("なつめ愛莉(OL", True),
        ("甲（乙（丙）", True),
        ("）甲（", True),
        ("晶エリー（新井エリー、大沢佑香）", False),
        ("れおな[TS]", False),
        ("永井マリア", False),
    ],
)
def test_has_unbalanced_brackets(text: str, expected: bool) -> None:
    from amane.parsing.actor_name import has_unbalanced_brackets

    assert has_unbalanced_brackets(text) is expected
