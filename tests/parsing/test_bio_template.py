"""没有内容的人物简介当没有."""

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.parsing.bio_template import drop_empty_bio, rename_chain_only


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        (None, True),
        ("", True),
        (
            "Hanako Yamada (山田花子/Age 31) Profile: Born: n/a Measurements: B89 / W62 / H90 Height: 167cm "
            "Biography: No biography is available yet for Hanako Yamada (山田花子/Age 31)",
            False,
        ),
        (
            "Measurements: 88-59-90 - Cup: F - Height: ? - Shoe Size: ? Hair Length(s): Long - Hair Color(s): Black",
            False,
        ),
        (
            "Measurements: 88-59-90 - Cup: F - Height: 5.4 ft - Shoe Size: ?\n\n"
            "Hair Length(s): Long - Hair Color(s): Black, Brown",
            False,
        ),
        ("Hanako Yamada is an actress from Tokyo. Measurements: 88-59-90", True),
        ("Measurements: 88-59-90. She started her career in 2019.", True),
        ("Measurements: 88-59-90 - Cup: F\n\nShe started her career in 2019", True),
        ("Height: 160cm", True),
        ("山田花子は、日本のAV女優。", True),
    ],
)
def test_drop_empty_bio(text: str | None, kept: bool) -> None:
    expected = text if kept else None
    assert drop_empty_bio(text) == expected
    assert ActorMetadata(name="山田花子", overview=text).overview == expected


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("月見伊織. 156cm / 35 - 25 - 35. 1995-08-29", False),
        ("生年月日：2001年12月4日\n\n身長とサイズ：T145 B83(Eカップ) W56 H83", False),
        ("１９９３年３月１６日と明記されている。", True),
        ("2015年8月29日にデビュー。", True),
        (
            "藤咲 紫（ふじさき ゆかり）は、日本のAV女優。リンクス所属。\n\nサイズ：T:161 B:87 W:58 H:90cm（Fカップ）",
            True,
        ),
        ("緒方みずき", True),
    ],
)
def test_drop_figures_only(text: str, kept: bool) -> None:
    assert drop_empty_bio(text) == (text if kept else None)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("「秋元千早」[LIGHT]→「卯月ちはや」[AttractiveLLC]", True),
        ("本庄ありさ(Bambi Promotion)→玉乃愛彩(フリー)", True),
        ("新垣ことり(Prime Agency)→志摩ことり(フリー)", True),
        ("本庄ありさ(Bambi Promotion)→玉乃愛彩(フリー)。2019年にデビューした。", False),
        ("身長167cm→168cm", False),
    ],
)
def test_rename_chain_only(text: str, expected: bool) -> None:
    assert rename_chain_only(text) is expected
