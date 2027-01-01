"""(fork) r18dev ``name_kanji`` 里的「現名（旧名、旧名）」写法拆成各个名字, 供按名字查的地方在精确查不到时用."""

import re
from typing import NamedTuple

from ...utils.name_variants import romaji_keys

__all__ = ["BRACKETED_NAME_SQL", "StageName", "split_stage_names"]

BRACKETED_NAME_SQL = "name_kanji ~ '[（(]'"
"""先在库里把范围缩到带括号的行, 再拆."""

_BRACKETED_RE = re.compile(r"^\s*(?P<head>[^（()）]+?)\s*[（(](?P<inner>[^（()）]*)[）)]\s*$")
_SEPARATOR_RE = re.compile(r"[、,，\t]")  # 不拆「・」: 它是名字的一部分


class StageName(NamedTuple):
    kanji: str
    kana: str | None
    romaji: str | None


def _bracketed(value: str) -> list[str] | None:
    """「現（旧、旧）」→ ``[現, 旧, 旧]``; 不是这种写法返回 ``None``."""
    if (match := _BRACKETED_RE.match(value)) is None:
        return None
    formers = [part.strip() for part in _SEPARATOR_RE.split(match["inner"]) if part.strip()]
    head = match["head"].strip()  # 连全角空格
    return [head, *formers] if head and formers else None


def _align(value: str | None, count: int) -> list[str | None]:
    """读音带着对得上的括号 (个数相同) 才按段配; 否则谁都不给: 没括号的整段可能是几个读音连写、旧名的读音或写错的."""
    parts = _bracketed((value or "").strip())
    if parts is not None and len(parts) == count:
        return list(parts)
    return [None] * count


def _readings_conflict(kana: str | None, romaji: str | None) -> bool:
    """同一段两种读音对不上. 缺一种或任一边转不出罗马字键则没法核对, 不算对不上.

    只比整串 (两段时连颠倒顺序一起比), 姓名断点错位的 (``Yuki Makimotochi`` 对 ``まきもとちゆき``) 查不出.
    """
    if not (kana and romaji):
        return False
    spoken, written = romaji_keys(kana), romaji_keys(romaji)
    return bool(spoken and written and spoken.isdisjoint(written))


def split_stage_names(kanji: str, kana: str | None = None, romaji: str | None = None) -> list[StageName]:
    """现名排第一, 后面是各旧名. 不是「現名（旧名）」写法返回空表.

    任一段的 kana 与 romaji 对不上, 这一行的读音全部不给: 多半是两边的现名旧名写反了, 哪一边对分不出来.
    """
    names = _bracketed(kanji)
    if names is None:
        return []
    kanas, romajis = _align(kana, len(names)), _align(romaji, len(names))
    if any(map(_readings_conflict, kanas, romajis, strict=True)):
        kanas = romajis = [None] * len(names)
    return [StageName(*item) for item in zip(names, kanas, romajis, strict=True)]
