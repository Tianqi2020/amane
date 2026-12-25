"""从商品简介里读收录名单: 「再編集」的声明、点名的番号、``収録作品`` 之后用引号列出的片名."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .numbers import number_key, number_of_cid

__all__ = ["PlotSources", "parse_plot"]

_RECUT = re.compile(r"[(（]\s*品番\s*[:：]\s*(?P<cid>[0-9a-z_]+)\s*[)）]\s*を\s*再編集", re.IGNORECASE)
_LISTED = re.compile(r"収録(?:作品|タイトル)|作品(?:を|の)?収録|タイトル(?:を|の)?収録|総集編|再編集")
_LIST_HEAD = re.compile(r"収録\s*(?:\d+\s*)?(?:作品|タイトル)\s*[:：]?\s*(?=「)")
_QUOTED = re.compile(r"「([^「」]{2,120})」[\s、,・／/＆&]*")
_NUMBER = re.compile(r"(?<![A-Za-z0-9])(?P<label>[A-Za-z]{2,7})[-－ー](?P<digits>\d{3,5})(?![\dA-Za-z])")
_NOT_LABEL = frozenset({"VOL", "NO", "PART", "SEX", "HD", "FHD", "DVD", "BD", "VR", "TOP", "BEST", "KG", "AGE", "SP"})
_MIN_TITLES = 2


@dataclass(frozen=True, slots=True)
class PlotSources:
    recut_of: str | None = None
    """「本作是某番号的再編集」里的番号."""
    numbers: tuple[str, ...] = ()
    titles: tuple[str, ...] = ()
    """``収録作品`` 之后用引号列出的片名 (没有番号, 要拿去片库里比对)."""

    @property
    def empty(self) -> bool:
        return self.recut_of is None and not self.numbers and not self.titles


def parse_plot(plot: str | None, number: str) -> PlotSources:
    if not plot:
        return PlotSources()
    text = unicodedata.normalize("NFKC", plot)
    own = number_key(number)
    recut = _RECUT.search(text)
    recut_of = number_of_cid(recut["cid"]) if recut is not None else None
    if recut_of is not None and number_key(recut_of) != own:
        return PlotSources(recut_of=recut_of)
    if _LISTED.search(text) is None:
        return PlotSources()
    numbers = {
        number_key(found): found
        for match in _NUMBER.finditer(text)
        if match["label"].upper() not in _NOT_LABEL
        and number_key(found := f"{match['label'].upper()}-{match['digits']}") != own
    }
    return PlotSources(numbers=tuple(numbers.values()), titles=_titles(text))


def _titles(text: str) -> tuple[str, ...]:
    head = _LIST_HEAD.search(text)
    if head is None:
        return ()
    titles: list[str] = []
    position = head.end()
    while (match := _QUOTED.match(text, position)) is not None:
        titles.append(match[1].strip())
        position = match.end()
    return tuple(dict.fromkeys(titles)) if len(titles) >= _MIN_TITLES else ()
