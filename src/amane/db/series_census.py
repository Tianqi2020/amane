"""(fork) 系列闸的库内佐证: 读库里各片网上来源快照的系列与片名 (``SeriesCensus``). 只读; 口径见 ``aggregate/series_gate.py``."""

from __future__ import annotations

import time
import weakref
from collections.abc import Mapping, Sequence
from typing import Any

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.series_gate import SeriesCensus
from ..aggregate.stale import IDENTITY_MARK, STALE_MARK
from ..enums import Language, SiteName
from ..parsing.genre_canon import (
    GenreCanonicalizer,
    GenreKind,
    MappingRef,
    Outcome,
    genre_key,
    learned_genre,
)
from ..utils.name_key import match_key
from .models import GenreMapping, LearnedGenre, Metadata

__all__ = ["canon_key_function", "census_from_rows", "load_series_census"]

_TTL = 120.0
_CACHE: weakref.WeakKeyDictionary[Any, tuple[float, SeriesCensus]] = weakref.WeakKeyDictionary()
_NAME_PREFIX = "name:"
_CODE_PREFIX = "code:"


def canon_key_function(canon: GenreCanonicalizer):
    """分类归一键: 映射到同一类别 (或同一保留名) 的各种写法给同一个键, 不是类别 (未知 / 待判 / 原样保留) 给 ``None``."""

    def key(text: str) -> str | None:
        decision = canon.decide(text)
        if decision.outcome in (Outcome.MAPPED, Outcome.ATTR) and decision.code:
            return _CODE_PREFIX + decision.code
        if decision.outcome is Outcome.KEPT and decision.name:
            return _NAME_PREFIX + genre_key(decision.name)
        return None

    return key


def _usable(snapshot: object) -> bool:
    """网上来源的现行快照: 不是沿用的旧快照, 也不是身份存疑 (没放行) 的."""
    if not isinstance(snapshot, Mapping) or STALE_MARK in snapshot:
        return False
    mark = snapshot.get(IDENTITY_MARK)
    return mark is None or (isinstance(mark, Mapping) and mark.get("state") == "released")


def census_from_rows(rows: Sequence[tuple[str, Mapping[str, Any] | None]], canon) -> SeriesCensus:
    films: dict[str, dict[str, tuple[str, ...]]] = {}
    titles: dict[str, set[str]] = {}
    for number, raw in rows:
        if not number or not raw:
            continue
        film_titles: list[str] = []
        series_keys: set[str] = set()
        for key, snap in raw.items():
            if str(key).split(":", 1)[0] == SiteName.LOCAL_NFO or not _usable(snap):
                continue
            title = snap.get("title")
            if isinstance(title, str) and (title_key := match_key(title)):
                film_titles.append(title_key)
                titles.setdefault(title_key, set()).add(number)
            series = snap.get("series")
            if isinstance(series, str) and (series_key := match_key(series)):
                series_keys.add(series_key)
        unique_titles = tuple(dict.fromkeys(film_titles))
        for series_key in series_keys:
            films.setdefault(series_key, {})[number] = unique_titles
    return SeriesCensus(films, {k: frozenset(v) for k, v in titles.items()}, canon)


async def load_series_census(session: AsyncSession, *, fresh: bool = False) -> SeriesCensus:
    """库里各片 (未丢弃的) 的系列 / 片名统计, 与分类归一函数 (库里的映射行 + 学到的类别 + 内置种子); 同一引擎 120 秒内共用缓存."""
    engine = session.get_bind()
    cached = _CACHE.get(engine)
    now = time.monotonic()
    if not fresh and cached is not None and now - cached[0] < _TTL:
        return cached[1]
    mappings = {
        row.match_key: MappingRef(row.action, row.code, row.keep_name, row.origin, row.reason)
        for row in (await session.exec(select(GenreMapping))).all()
    }
    canon = GenreCanonicalizer(Language.JP, mappings=mappings)
    for learned in (await session.exec(select(LearnedGenre))).all():
        try:
            canon.add_learned(learned_genre(learned.code, learned.name, GenreKind(learned.kind)))
        except ValueError:
            continue
    rows = (
        await session.exec(select(col(Metadata.number), col(Metadata.raw)).where(col(Metadata.discarded_at).is_(None)))
    ).all()
    census = census_from_rows([(n, r) for n, r in rows], canon_key_function(canon))
    _CACHE[engine] = (now, census)
    return census
