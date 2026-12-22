"""(fork) 弃置包的名字: 一律以番号开头; 同一部片的几个视频、同番号的不同版本放进同一个文件夹也不重名; 115 盘点仍认得出番号与分集号."""

from __future__ import annotations

import pytest

from amane.library.discard_pack import pack_stems
from amane.parsing.file_info import parse_file_info


@pytest.mark.parametrize(
    ("variant", "cds", "taken", "expected"),
    [
        ("", [None], [], ["ABC-123"]),
        ("", [1, 2], [], ["ABC-123-CD1", "ABC-123-CD2"]),
        ("", [2, 1], [], ["ABC-123-CD2", "ABC-123-CD1"]),
        ("", [3], [], ["ABC-123-CD3"]),  # 库里只剩一段
        ("", [None, None], [], ["ABC-123-CD1", "ABC-123-CD2"]),  # 两份副本
        ("", [1, 1], [], ["ABC-123-CD1", "ABC-123-CD2"]),  # 同一段的两份副本
        ("", [None, 2], [], ["ABC-123-CD1", "ABC-123-CD2"]),
        ("2009", [None], [], ["ABC-123 [2009]"]),
        ("2", [1, 2], [], ["ABC-123 [2]-CD1", "ABC-123 [2]-CD2"]),
        ("", [None], ["abc-123"], ["ABC-123-CD1"]),  # 上次的包已传到 115
        ("", [1], ["ABC-123-CD1"], ["ABC-123-CD2"]),
        ("", [None, None], ["ABC-123-CD1", "ABC-123-CD3"], ["ABC-123-CD2", "ABC-123-CD4"]),
    ],
)
def test_names(variant: str, cds: list[int | None], taken: list[str], expected: list[str]) -> None:
    names = pack_stems("ABC-123", variant, cds, taken)

    assert names == expected
    assert len({n.casefold() for n in names}) == len(names)
    for name in names:
        assert parse_file_info(text=name).number == "ABC-123"


def test_characters_not_allowed_in_file_names_are_replaced() -> None:
    assert pack_stems("ABC/123:?", "a*b", [None]) == ["ABC_123_ [a_b]"]
