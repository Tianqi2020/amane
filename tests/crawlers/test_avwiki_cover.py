"""(fork) avwiki 页面挂错别的编号的 DMM 封面时不收."""

from __future__ import annotations

import pytest

from amane.crawlers.sites.avwiki import _other_work_cover

_BASE = "https://pics.dmm.co.jp/digital/video"


@pytest.mark.parametrize(
    ("folder", "number", "other"),
    [
        ("abcd00086", "ABCD-082", True),
        ("abcd00082", "ABCD-082", False),
        ("h_123abcd00082", "ABCD-082", False),
        ("1abcd082", "ABCD-82", False),
        ("wxyz00054", "ABCD-054", False),  # 字母段不同: 认不准
        ("abcd00082", "200ABCD-082", False),
    ],
)
def test_cover_of_another_number(folder: str, number: str, other: bool) -> None:
    assert _other_work_cover(f"{_BASE}/{folder}/{folder}pl.jpg", number) is other
