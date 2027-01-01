"""(fork) r18dev ``name_kanji`` 里的「現名（旧名、旧名）」写法拆成各个名字, 供按名字查的地方在精确查不到时用."""

import re
from typing import NamedTuple

__all__ = ["BRACKETED_NAME_SQL", "StageName", "split_stage_names"]

BRACKETED_NAME_SQL = "name_kanji ~ '[（(]'"
"""先在库里把范围缩到带括号的行, 再拆."""

_OPEN_RE = re.compile(r"[（(]")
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
    """读音按同样的括号和个数对齐; 对不齐只留现名的 (没有括号 = 整段是现名的读音)."""
    value = (value or "").strip()
    parts = _bracketed(value)
    if parts is not None and len(parts) == count:
        return list(parts)
    head = _OPEN_RE.split(value)[0].strip()
    return [head or None, *[None] * (count - 1)]


def split_stage_names(kanji: str, kana: str | None = None, romaji: str | None = None) -> list[StageName]:
    """现名排第一, 后面是各旧名. 不是「現名（旧名）」写法返回空表."""
    names = _bracketed(kanji)
    if names is None:
        return []
    return [StageName(*item) for item in zip(names, _align(kana, len(names)), _align(romaji, len(names)), strict=True)]
