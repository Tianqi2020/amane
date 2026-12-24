"""反推精选总集编的原片: 没有任何网站给出名单时, 按系列、发售日与演员在片库里找.

一部片要先像是总集编 (够长, 且标题带合集字样或有两位以上演员), 才去找它的原片. 原片须同片商、同系列、更早发售、本身不像总集编.
每位演员都恰好对上一部、且合计不短于总集编时算推断, 一位演员对上几部或只有部分演员对得上时算候选.
演员名单只用来找原片, 找到的结果不得反过来改演员名单.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from ..crawlers.series_kinds import has_compilation_keyword
from ..utils.name_key import match_key
from .models import LibraryFilm

__all__ = ["Inference", "SeriesIndex", "looks_like_selection"]

MIN_RUNTIME = 200
"""短于这个分钟数的不当总集编来反推 (片库里能推出原片的最短一部是 238 分)."""
MIN_CAST = 2
FULL_LENGTH_RATIO = 0.95
"""原片合计至少要有总集编这个比例的长度: 整部并进去的, 片头与版权页剪掉后会略有出入."""
MIN_COVERED = 0.5
"""候选至少要有这个比例的演员对得上."""

_LONG_TITLE = re.compile(r"\d+\s*時間|\d+\s*作品|大全集|作品集|オムニバス|アンソロジー|厳選")


@dataclass(frozen=True, slots=True)
class Inference:
    inferred: tuple[LibraryFilm, ...] = ()
    candidates: tuple[LibraryFilm, ...] = ()


def looks_like_selection(film: LibraryFilm) -> bool:
    if (film.runtime or 0) < MIN_RUNTIME:
        return False
    return _titled_as_selection(film) or len(film.actors) >= MIN_CAST


def _titled_as_selection(film: LibraryFilm) -> bool:
    title = unicodedata.normalize("NFKC", film.title)
    return has_compilation_keyword(title) or _LONG_TITLE.search(title) is not None


@dataclass
class SeriesIndex:
    """片库里的影片按 (片商, 系列) 分好."""

    _groups: dict[tuple[str, str], list[LibraryFilm]] = field(default_factory=dict)

    @classmethod
    def build(cls, films: Iterable[LibraryFilm]) -> SeriesIndex:
        index = cls()
        for film in films:
            if film.series and film.studio and film.release:
                index._groups.setdefault(_group(film), []).append(film)
        return index

    def infer(self, film: LibraryFilm) -> Inference:
        release, runtime = film.release, film.runtime
        if not (film.series and film.studio and release and runtime and film.actors) or not looks_like_selection(film):
            return Inference()
        earlier = [
            other
            for other in self._groups.get(_group(film), [])
            if other.id != film.id
            and other.release is not None
            and other.release < release
            and other.runtime is not None
            and other.runtime < runtime
            and not (other.runtime >= MIN_RUNTIME and _titled_as_selection(other))
        ]
        cast = {match_key(name) for name in film.actors}
        by_actor: dict[str, list[LibraryFilm]] = {name: [] for name in cast}
        for other in earlier:
            names = {match_key(name) for name in other.actors}
            if names and names <= cast:
                for name in names:
                    by_actor[name].append(other)
        covered = [films for films in by_actor.values() if films]
        if (len(covered) < MIN_CAST and len(cast) >= MIN_CAST) or not covered:
            return Inference()
        found = _unique(other for films in covered for other in films)
        complete = len(covered) == len(cast) and all(len(films) == 1 for films in covered)
        length = sum(other.runtime or 0 for other in found)
        if complete and len(cast) >= MIN_CAST and length >= runtime * FULL_LENGTH_RATIO:
            return Inference(inferred=found)
        if len(covered) / len(cast) >= MIN_COVERED:
            return Inference(candidates=found)
        return Inference()


def _group(film: LibraryFilm) -> tuple[str, str]:
    return match_key(film.studio), match_key(film.series)


def _unique(films: Iterable[LibraryFilm]) -> tuple[LibraryFilm, ...]:
    ordered: Sequence[LibraryFilm] = sorted({film.id: film for film in films}.values(), key=_order)
    return tuple(ordered)


def _order(film: LibraryFilm) -> tuple[str, str]:
    return film.release or "", film.number
