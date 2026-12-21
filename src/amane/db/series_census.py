"""(fork) 系列闸的库内佐证: 读库里各片网上来源快照的系列与片名 (``SeriesCensus``). 只读; 口径见 ``aggregate/series_gate.py``."""

from __future__ import annotations

import asyncio
import time
import weakref
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES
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
from .models import GenreMapping, LearnedGenre

__all__ = ["canon_key_function", "census_from_rows", "load_series_census"]

_TTL = 300.0
_CACHE: weakref.WeakKeyDictionary[Any, tuple[float, SeriesCensus]] = weakref.WeakKeyDictionary()
_LOCKS: weakref.WeakKeyDictionary[Any, asyncio.Lock] = weakref.WeakKeyDictionary()
"""同一引擎同时只有一个载入在跑: 并发的调用等它做完直接用缓存, 不各读一遍."""
# 只取需要的字段 (各来源快照的片名 / 系列 / 两个标记), 不把整列 raw (含剧照、简介等) 读进内存.
_ROWS_SQL = text(
    f"""
    SELECT m.number, j.key,
           json_extract(j.value, '$.title'), json_extract(j.value, '$.series'),
           json_type(j.value, '$.{STALE_MARK}'),
           json_type(j.value, '$.{IDENTITY_MARK}'), json_extract(j.value, '$.{IDENTITY_MARK}.state')
    FROM metadata AS m, json_each(m.raw) AS j
    WHERE m.discarded_at IS NULL AND m.raw IS NOT NULL
      AND typeof(j.key) = 'text' AND j.key != :nfo AND j.key NOT LIKE :nfo_lang
      AND j.type = 'object'
    """
)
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
    spellings: dict[str, Counter[tuple[bool, str]]] = {}
    official_films: dict[str, set[str]] = {}  # (12-21 审计 P5) 系列比对键 -> 官方来源给了它的番号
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
                official = str(key).split(":", 1)[0] in OFFICIAL_ACTOR_SITES
                spellings.setdefault(series_key, Counter())[(official, series.strip())] += 1
                if official:
                    official_films.setdefault(series_key, set()).add(number)
        unique_titles = tuple(dict.fromkeys(film_titles))
        for series_key in series_keys:
            films.setdefault(series_key, {})[number] = unique_titles
    writings = {
        key: max(counts.items(), key=lambda kv: (kv[0][0], kv[1]))[0][1] for key, counts in spellings.items() if counts
    }
    return SeriesCensus(
        films,
        {k: frozenset(v) for k, v in titles.items()},
        canon,
        writings,
        {k: frozenset(v) for k, v in official_films.items()},
    )


def _rows_from_sql(records: Sequence[Sequence[Any]]) -> list[tuple[str, dict[str, Any]]]:
    """SQL 取回的 (番号, 来源键, 片名, 系列, 旧快照标记类型, 身份标记类型, 身份状态) 还原成 ``census_from_rows`` 吃的「番号 -> 精简快照」."""
    films: dict[str, dict[str, Any]] = {}
    for number, key, title, series, stale_type, identity_type, state in records:
        snap: dict[str, Any] = {"title": title, "series": series}
        if stale_type is not None:
            snap[STALE_MARK] = {}
        if identity_type == "object":
            snap[IDENTITY_MARK] = {"state": state}
        elif identity_type not in (None, "null"):
            snap[IDENTITY_MARK] = identity_type  # 不是对象的标记: 按没放行处理 (``_usable``)
        films.setdefault(number, {})[key] = snap
    return list(films.items())


async def load_series_census(session: AsyncSession, *, fresh: bool = False) -> SeriesCensus:
    """库里各片 (未丢弃的) 的系列 / 片名统计, 与分类归一函数 (库里的映射行 + 学到的类别 + 内置种子); 同一引擎 5 分钟内共用缓存, 并发载入只做一次.

    快照字段在库里用 JSON 函数取 (只取片名、系列与两个标记), 不读整列 ``raw``.
    """
    engine = session.get_bind()
    cached = _CACHE.get(engine)
    if not fresh and cached is not None and time.monotonic() - cached[0] < _TTL:
        return cached[1]
    lock = _LOCKS.setdefault(engine, asyncio.Lock())
    async with lock:
        started = time.monotonic()
        cached = _CACHE.get(engine)
        if not fresh and cached is not None and started - cached[0] < _TTL:
            return cached[1]  # 排队期间别的调用已经载好了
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
        connection = await session.connection()
        records = (
            await connection.execute(_ROWS_SQL, {"nfo": str(SiteName.LOCAL_NFO), "nfo_lang": f"{SiteName.LOCAL_NFO}:%"})
        ).all()
        census = census_from_rows(_rows_from_sql(records), canon_key_function(canon))
        _CACHE[engine] = (time.monotonic(), census)
        return census
