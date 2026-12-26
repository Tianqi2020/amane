"""115 上文件名里的分集与特典写法 (纯函数). 只用于 115 这一侧, 公共的番号解析与片库识别不变.

分集号存成一个整数: 正数是 CD 号; 特典不是分集, 用负数和它分开 (``SP`` / ``SP1``), 这样同番号的特典与正片、各段
在索引、原版核实与转码里自然分开数.

- 公共规则认得出的分集 (``-cd1``、``-1``、``.part1`` 等) 照旧.
- ``番号_SP``、``番号_SP1`` 是特典, 只看这一个名字就能定.
- ``番号_1`` ``番号_2`` …… 或番号后面直接跟 ``A`` ``B`` ``C`` ……: 同一文件夹、同一番号的影片文件从 1 (A) 起连续、
  不重号、至少两个时才按 CD 认; 否则不猜.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ..parsing.file_info import parse_file_info

if TYPE_CHECKING:
    from collections.abc import Sequence

_BARE_SP = -100
"""不带序号的 ``SP``."""
_SPECIAL = re.compile(r"[-_]SP(\d{0,2})(?=$|-)", re.IGNORECASE)
_NUMBERED = re.compile(r"_([1-9]\d?)$")
_LETTERED = re.compile(r"(?<=\d)([A-Za-z])$")
_DIGITS = re.compile(r"\d+")


@dataclass(frozen=True, slots=True)
class Named:
    """文件夹里的一个影片文件."""

    id: str
    name: str
    number: str | None
    """从它自己的文件名认出的番号; 不是从文件名认出的为空."""


def part_label(cd: int | None) -> str | None:
    """分集号的写法: ``CD2`` / ``SP`` / ``SP1``; 没有为空."""
    if not cd:
        return None
    if cd > 0:
        return f"CD{cd}"
    return "SP" if cd == _BARE_SP else f"SP{-cd}"


def _follows_number(base: str, number: str) -> bool:
    """``base`` 是否正好写到番号结束."""
    runs = _DIGITS.findall(number)
    return bool(runs) and base.rstrip().endswith(runs[-1]) and parse_file_info(text=base).number == number


def special_of(stem: str) -> int | None:
    """名字里的特典标记 (紧跟番号); 没有为空."""
    for found in _SPECIAL.finditer(stem):
        number = parse_file_info(text=stem).number
        if number is not None and _follows_number(stem[: found.start()], number):
            return -int(found[1]) if found[1] and int(found[1]) else _BARE_SP
    return None


def own_part(name: str) -> int | None:
    """单看一个文件名能定的分集号或特典号."""
    stem = PurePosixPath(name).stem
    special = special_of(stem)
    return special if special is not None else parse_file_info(text=stem).cd


def folder_parts(files: Sequence[Named]) -> dict[str, int | None]:
    """一个文件夹里全部影片文件各自的分集号 (id → 号)."""
    result: dict[str, int | None] = {}
    groups: dict[tuple[str, bool], list[tuple[str, int]]] = {}
    for file in files:
        result[file.id] = part = own_part(file.name)
        if part is not None or file.number is None:
            continue
        stem = PurePosixPath(file.name).stem
        for pattern, lettered in ((_NUMBERED, False), (_LETTERED, True)):
            found = pattern.search(stem)
            if found is not None and _follows_number(stem[: found.start()], file.number):
                order = ord(found[1].upper()) - ord("A") + 1 if lettered else int(found[1])
                groups.setdefault((file.number, lettered), []).append((file.id, order))
                break
    for members in groups.values():
        if len(members) > 1 and sorted(order for _, order in members) == list(range(1, len(members) + 1)):
            result.update(members)
    return result
