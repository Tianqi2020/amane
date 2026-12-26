"""115 上文件名里的分集与特典写法 (纯函数). 只用于 115 这一侧, 公共的番号解析与片库识别不变.

分集号存成一个整数: 正数是 CD 号; 特典不是分集, 用负数和它分开 (``SP`` / ``SP1``), 这样同番号的特典与正片、各段
在索引、原版核实与转码里自然分开数.

- 公共规则认得出的分集 (``-cd1``、``-1``、``.part1`` 等) 照旧.
- ``番号_SP``、``番号_SP1`` (``SP`` 前也可以是 ``-``、``.``、空格) 是特典, 只看这一个名字就能定.
- ``番号_1`` ``番号_2`` …… 或番号后面直接跟 ``A`` ``B`` ``C`` ……: 同一文件夹、同一番号的影片文件从 1 (A) 起连续、
  不重号、至少两个时才按 CD 认; 公共规则已认出的 CD (含 ``-CDn-`` 的新包) 算作已占的号. 否则不猜.
- 分卷 (``.partN.rar``、``.rNN``、``.zNN``、``.NNN``) 先归成一组, 去掉分卷后缀再认, 一组算一个.
- ``FIX`` (番号后独立的 ``_FIX`` / ``-FIX``) 是修正版: 不参与连续性判断、不算重号; 带 ``_1`` 的跟着那一组认成 CD1.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ..parsing.file_info import parse_file_info

if TYPE_CHECKING:
    from collections.abc import Sequence

BARE_SPECIAL = -100
"""不带序号的 ``SP``."""
_SPECIAL = re.compile(
    r"[-_. ]SP(?:(?=\d{3,4}[pi](?![a-z]))|(\d{0,2})(?=$|[-_. (\[]|FIX|[48]K))",
    re.IGNORECASE,
)
_FIX = re.compile(r"[-_]FIX(?![a-z0-9])", re.IGNORECASE)
_NUMBERED = re.compile(r"_([1-9]\d?)$")
_LETTERED = re.compile(r"(?<=\d)([A-Za-z])$")
_DIGITS = re.compile(r"\d+")
_VARIANT = re.compile(r"\s*\[[^\]]*\]$")
_VOLUME = re.compile(r"(?:(?:\.part\d+)?\.rar|\.r\d{2,3}|\.z\d{2}|\.zip|\.7z(?:\.\d{3})?|\.\d{3})$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Named:
    """文件夹里的一个影片文件."""

    id: str
    name: str
    number: str | None
    """从它自己的文件名认出的番号; 不是从文件名认出的为空."""


def base_stem(name: str) -> str:
    """认分集用的名字: 分卷去掉分卷后缀, 别的去掉扩展名."""
    found = _VOLUME.search(name)
    return name[: found.start()] if found else PurePosixPath(name).stem


def part_order(cd: int | None) -> tuple[int, int]:
    """排序: 没分集的、CD 各段、然后特典 SP、SP1、SP2."""
    if cd is None or cd >= 0:
        return 0, cd or 0
    return 1, 0 if cd == BARE_SPECIAL else -cd


def part_label(cd: int | None) -> str | None:
    """分集号的写法: ``CD2`` / ``SP`` / ``SP1``; 没有为空."""
    if not cd:
        return None
    if cd > 0:
        return f"CD{cd}"
    return "SP" if cd == BARE_SPECIAL else f"SP{-cd}"


def _follows_number(base: str, number: str) -> bool:
    """``base`` 是否正好写到番号结束 (后面可以有区分值 ``[...]``)."""
    base = _VARIANT.sub("", base.rstrip())
    runs = _DIGITS.findall(number)
    return bool(runs) and base.endswith(runs[-1]) and parse_file_info(text=base).number == number


def _without_fix(stem: str) -> tuple[str, bool]:
    """去掉番号后面的 ``FIX`` 标记."""
    found = _FIX.search(stem)
    if found is None:
        return stem, False
    number = parse_file_info(text=stem).number
    runs = _DIGITS.findall(number) if number else []
    if not runs or runs[-1] not in stem[: found.start()]:
        return stem, False
    return stem[: found.start()] + stem[found.end() :], True


def is_fix(name: str) -> bool:
    """名字里番号后面带修正标记."""
    return _without_fix(base_stem(name))[1]


def special_of(stem: str) -> int | None:
    """名字里的特典标记 (紧跟番号); 没有为空."""
    stem = _without_fix(stem)[0]
    for found in _SPECIAL.finditer(stem):
        number = parse_file_info(text=stem).number
        if number is not None and _follows_number(stem[: found.start()], number):
            return -int(found[1]) if found[1] and int(found[1]) else BARE_SPECIAL
    return None


def own_part(name: str) -> int | None:
    """单看一个文件名能定的分集号或特典号."""
    stem = base_stem(name)
    special = special_of(stem)
    return special if special is not None else parse_file_info(text=_without_fix(stem)[0]).cd


def _bare(stem: str, number: str) -> int | None:
    """``_1`` 或番号后的 ``A`` 这类写法里的序号."""
    for pattern, lettered in ((_NUMBERED, False), (_LETTERED, True)):
        found = pattern.search(stem)
        if found is not None and _follows_number(stem[: found.start()], number):
            return ord(found[1].upper()) - ord("A") + 1 if lettered else int(found[1])
    return None


def folder_parts(files: Sequence[Named]) -> dict[str, int | None]:
    """一个文件夹里全部影片文件各自的分集号 (id → 号)."""
    units: dict[tuple[str, str], list[Named]] = {}
    for file in files:
        volume = _VOLUME.search(file.name)
        units.setdefault(("volume", base_stem(file.name).casefold()) if volume else ("file", file.id), []).append(file)

    result: dict[str, int | None] = {}
    occupied: dict[str, list[int]] = {}
    """番号 → 公共规则已认出的 CD."""
    bare: dict[str, list[tuple[list[Named], int]]] = {}
    fixed: list[tuple[list[Named], str, int]] = []
    for members in units.values():
        name = members[0].name
        number = next((file.number for file in members if file.number), None)
        part, fix = own_part(name), is_fix(name)
        for file in members:
            result[file.id] = part
        if number is None:
            continue
        if part is not None:
            if part > 0 and not fix:
                occupied.setdefault(number, []).append(part)
            continue
        order = _bare(_without_fix(base_stem(name))[0], number)
        if order is None:
            continue
        if fix:
            fixed.append((members, number, order))
        else:
            bare.setdefault(number, []).append((members, order))

    recognized: set[str] = set()
    for number, groups in bare.items():
        orders = sorted([*occupied.get(number, []), *(order for _, order in groups)])
        if len(orders) > 1 and orders == list(range(1, len(orders) + 1)):
            recognized.add(number)
            result.update({file.id: order for members, order in groups for file in members})
    for members, number, order in fixed:
        if number in recognized or order in occupied.get(number, []):
            result.update({file.id: order for file in members})
    return result
