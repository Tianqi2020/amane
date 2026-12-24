"""没有内容的人物简介当没有."""

import pytest

from amane.crawlers.actor import ActorMetadata
from amane.parsing.bio_template import drop_empty_bio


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
