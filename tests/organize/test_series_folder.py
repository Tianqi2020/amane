"""tests for amane.organize.series_folder -- 系列文件夹与系列的比对规则."""

from pathlib import Path

import pytest

from amane.organize.series_folder import folder_key, folder_matches, is_exempt_folder, series_folder_of


@pytest.mark.parametrize(
    ("rel", "number", "expected"),
    [
        ("3.1次元AV/AIAV-001/AIAV-001.mp4", "AIAV-001", "3.1次元AV"),
        ("AIAV-001/x.mp4", "AIAV-001", None),
        ("x.mp4", "AIAV-001", None),
        ("S/aiav-001-C/x.mp4", "AIAV-001", "S"),
        ("S/OTHER-002/x.mp4", "AIAV-001", None),
        ("A/B/AIAV-001/x.mp4", "AIAV-001", "B"),
        ("S/AIAV-0010/x.mp4", "AIAV-001", "S"),
    ],
)
def test_series_folder_of(tmp_path: Path, rel: str, number: str, expected: str | None) -> None:
    assert series_folder_of(tmp_path / rel, number, tmp_path) == expected


def test_series_folder_of_outside_root(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    other = tmp_path / "other"
    assert series_folder_of(other / "S" / "AIAV-001" / "x.mp4", "AIAV-001", root) is None


def test_series_folder_of_grandparent_is_root(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    assert series_folder_of(root / "AIAV-001" / "x.mp4", "AIAV-001", root) is None


@pytest.mark.parametrize(
    ("folder", "expected"),
    [
        ("(自定义)合集", True),
        ("（自定义）合集", True),
        ("自定义", False),
        ("合集(自定义)", False),
        ("", False),
    ],
)
def test_is_exempt_folder(folder: str, expected: bool) -> None:
    assert is_exempt_folder(folder) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Ｓｅｒｉｅｓ Ａ", "seriesa"),
        (r'Ti:tle? "x"<>|*\/', "titlex"),
        ("name.", "name"),
        ("a\tb　c", "abc"),
        ("", ""),
    ],
)
def test_folder_key(value: str, expected: str) -> None:
    assert folder_key(value) == expected


@pytest.mark.parametrize(
    ("folder", "candidates", "expected"),
    [
        ("3.1次元AV", ["3.1次元AV"], True),
        ("Ｓｅｒｉｅｓ Ａ", ["series a"], True),
        ("Title Part 2", ["Title: Part 2?"], True),
        ("长系列名…", ["长系列名后面还有很多"], True),
        ("长系列名…", ["别的系列名后面还有很多"], False),
        ("…", ["任意"], False),
        ("A", [None, "", "B"], False),
        ("A", [None, "B", "a"], True),
        ("A", [], False),
        ("A", [None, None, None], False),
        ("A", ["  "], False),
        ("SWITCH(SWITCH)", ["SWITCH（SWITCH）"], True),
        ("Foo-Bar", ["foo bar"], True),
        ("ワンズファクトリ", ["ワンズファクトリー"], False),
        # (12-21 审计 O1, 用户 12-10 打码还原「通配一致」) 旧文件夹里的打码字当单字通配, 其余字符一致就算一致
        ("虚構系列をチ●ポ抜きまくって", ["虚構系列をチンポ抜きまくって"], True),
        ("虚構系列をチ○ポ抜きまくって", ["虚構系列をチンポ抜きまくって"], True),
        ("虚構系列をチ◯ポ抜きまくって", ["虚構系列をチンポ抜きまくって"], True),
        ("虚構の女子●生", ["虚構の女子校生"], True),
        ("虚構の女子●生", ["虚構の女子○生"], True),
        ("虚構系列をチ●ポ抜きまくって…", ["虚構系列をチンポ抜きまくってさらに続く"], True),  # 截断 + 通配
        ("虚構系列をチ●ポ抜きまくって", ["虚構系列をチンポ抜きまくる"], False),  # 其余字符有差异: 仍要确认
        ("虚構系列をチ●ポ抜きまくって", ["虚構系列をチ抜きまくって"], False),  # 一个打码字只代表一个字
        ("虚構系列をチ●ポ抜きまくって", ["虚構系列をチンポ、抜きまくって。"], False),  # 标点差异仍不一致
        ("●●", ["虚構"], False),  # 几乎全是打码: 不当通配
        ("虚構の女子校生", ["虚構の女子●生"], False),  # 只有文件夹名里的打码字是通配
    ],
)
def test_folder_matches(folder: str, candidates: list[str | None], expected: bool) -> None:
    assert folder_matches(folder, candidates) is expected


@pytest.mark.parametrize(
    ("folder", "series"),
    [
        ("放課後の約束", "放課後の約束！！"),
        ("夏の思い出", "夏の思い出。"),
        ("海―山の旅", "海─山の旅"),
        ("「星空の下で」", "星空の下で"),
        ("*朝までずっと", "→朝までずっと"),
        ("制服の町の", "制服の町の○"),
        ("私、待っていました…", "「私、待っていました…」"),
    ],
)
def test_folder_matches_ignores_punctuation_and_symbols(folder: str, series: str) -> None:
    assert folder_matches(folder, [series])


@pytest.mark.parametrize(
    ("folder", "series"),
    [
        ("放課後の汗だく練習", "放課後の汗だく練習4本番！"),  # 多出字
        ("放課後の汗だく", "放課後の汗だく練習"),  # 名字被截短 (没带省略号)
        ("夏の海へ行こう", "冬の山へ行こう"),
        ("A-B!", "AB"),  # 剩下不到 4 个字
        ("放課後の約束！…", "放課後の約束の続き"),  # 截断名的前缀比对不放宽
    ],
)
def test_folder_matches_still_blocks_real_differences(folder: str, series: str) -> None:
    assert not folder_matches(folder, [series])
