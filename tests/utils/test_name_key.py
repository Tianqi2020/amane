import pytest

from amane.utils.name_key import is_placeholder_name, match_key

SAME = [
    ("SWITCH（SWITCH）", "SWITCH(SWITCH)"),
    ("AVS collector’s", "AVSCollector's"),
    ("三上 悠亜", "三上悠亜"),
    ("三上　悠亜", "三上悠亜"),
    ("ＡＢＣ", "abc"),
    ("Moodyz", "MOODYZ"),
    ("S-1 NO.1 STYLE", "S1 NO1 STYLE"),
    ("S1・NO.1", "S1 NO 1"),
    ("A–B—C", "ABC"),
    ("波〜浪～", "波~浪~"),
    ("【特典】Foo", "(特典)Foo"),
    ("「Foo」『Bar』", "(Foo)(Bar)"),
    ("〈Foo〉《Bar》", "<Foo>{Bar}"),
    ("[Foo]", "［Foo］"),
    ("é", "é"),
    ("A´B", "AB"),
    ("ｱｲｳ･ｴ", "アイウ・エ"),
    ("", ""),
    # 用户截图里的标签重名.
    ("3P・4P", "3P、4P"),
    ("3P・4P", "3P･4P"),
    ("3P・4P", "3P,4P"),
    ("3P・4P", "3P/4P"),
    ("4时间以上作品", "4時間以上作品"),
    ("キャバ嬢・风俗嬢", "キャバ嬢・風俗嬢"),
    ("マッサージ・リフレ", "マッサージ・リフレ​"),
    ("マッサージ・リフレ", "﻿マッサージ・リフレ"),
    ("マッサージ・リフレ", "マッサージ­・リフレ"),
    ("マッサージ・リフレ", "マッサージ・リフレ️"),
    ("マッサージ・リフレ", "マッサージ・リフレ⁠"),
    ("A，B", "A､B"),
    ("A／B", "A/B"),
]
DIFFERENT = [
    ("ワンズファクトリー", "ワンズファクトリ"),
    ("S1", "S2"),
    ("SWITCH(A)", "SWITCH(B)"),
    ("エスワン", "S1"),
    ("三上悠亜", "三上悠亞"),
    ("ひらがな", "ヒラガナ"),
]


@pytest.mark.parametrize(("left", "right"), SAME)
def test_same_key(left: str, right: str) -> None:
    assert match_key(left) == match_key(right)


@pytest.mark.parametrize(("left", "right"), DIFFERENT)
def test_different_key(left: str, right: str) -> None:
    assert match_key(left) != match_key(right)


@pytest.mark.parametrize(
    "name", [left for left, _ in SAME] + [right for _, right in SAME] + ["ß", "ǅ", "ﬁ", "㌀", "Ａ・Ｂ´"]
)
def test_idempotent(name: str) -> None:
    assert match_key(match_key(name)) == match_key(name)


def test_empty_and_blank() -> None:
    assert match_key("") == ""
    assert match_key(" \t　") == ""


def test_long_vowel_kept() -> None:
    assert "ー" in match_key("ワンズファクトリー")


@pytest.mark.parametrize(
    "name",
    ["", "  ", "----", "－－", "?", "…", "N/A", "unknown", "不明", "なし", "ＳＯＤ"],
)
def test_placeholder_names_are_recognised_by_pattern(name: str) -> None:
    assert is_placeholder_name(name, same_as=["SOD"]) is True


@pytest.mark.parametrize("name", ["X", "Q", "7", "TODO", "XXL", "X2", "Eight", "前田文豪", "タナカ・ベーコン"])
def test_real_looking_names_are_kept(name: str) -> None:
    assert is_placeholder_name(name, same_as=["SOD", None]) is False


@pytest.mark.parametrize("name", ["監督不明", "名無し", "不詳", "未詳", "None", "---"])
def test_more_placeholder_words(name: str) -> None:
    assert is_placeholder_name(name) is True


@pytest.mark.parametrize(
    "name", ["監督 不明", "----監督", "导演：不详".replace("不详", "不詳"), "監督・未詳", "【監督なし】", "監督"]
)
def test_role_label_placeholders(name: str) -> None:
    assert is_placeholder_name(name) is True


@pytest.mark.parametrize("name", ["監督太郎", "不明智", "なし崩"])
def test_names_containing_role_words_are_kept(name: str) -> None:
    assert is_placeholder_name(name) is False


def test_strip_custom_marker() -> None:
    from amane.utils.name_key import strip_custom_marker

    assert strip_custom_marker("(自定义)優等生調教") == "優等生調教"
    assert strip_custom_marker("（自定义）原作") == "原作"
    assert strip_custom_marker("優等生調教") == "優等生調教"
    assert strip_custom_marker("A(自定义)B") == "A(自定义)B"  # 只去开头
    assert strip_custom_marker("(自定义)") == "(自定义)"  # 去掉后为空就保留
