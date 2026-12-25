"""(fork) 番号解析的缓存版与原函数结果相同, 逃逸串是缓存键的一部分."""

from __future__ import annotations

import pytest

from amane.parsing import file_info, parse_file_info

PATHS = [
    "ZZT-901.mp4",
    "zzt-901-C.mp4",
    "ＺＺＴ－９０１.mp4",
    "D:/片/ZZT-902/cd1.mp4",
    "D:/a/b/c/ZZT00903_4K.mkv",
    "FC2-PPV-1234567.mp4",
    "D:/欧美/zzstudio.24.01.05.name.mp4",
    "site@ZZT-904-CD2.mp4",
    "no number here.mp4",
    "XYZSITE-ZZT-905.mp4",
]
ESCAPES: list[list[str] | None] = [None, [], ["xyzsite"], ["ZZT"], ["", "site@"]]


@pytest.mark.parametrize("escape", ESCAPES)
def test_cached_identify_equals_uncached(escape: list[str] | None) -> None:
    for path in PATHS:
        stem, dirs = path.rsplit("/", 1)[-1].rsplit(".", 1)[0], tuple(path.split("/")[1:-1])
        for fallback in (True, False):
            expected = file_info._identify(stem, dirs, list(escape or []), fallback=fallback)
            for _ in range(2):
                got = file_info._identify_cached(stem, dirs, tuple(escape or ()), fallback=fallback)
                assert got == expected
        first = parse_file_info(path, escape_strings=escape)
        assert parse_file_info(path, escape_strings=escape) == first
        assert parse_file_info(path, escape_strings=escape) is not first


def test_escape_strings_are_part_of_the_key() -> None:
    path = "ZZT-XYZ-905.mp4"
    assert parse_file_info(path).number == "XYZ-905"
    assert parse_file_info(path, escape_strings=["-XYZ"]).number == "ZZT-905"
    assert parse_file_info(path).number == "XYZ-905"
