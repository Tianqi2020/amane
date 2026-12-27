"""(fork) 系列闸的库内佐证: 读库里各片网上来源快照的系列与片名 (``SeriesCensus``). 只读; 口径见 ``aggregate/series_gate.py``."""

from __future__ import annotations

import asyncio
import json
import time
import weakref
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.actor_merge import OFFICIAL_ACTOR_SITES
from ..aggregate.series_gate import (
    FilmFacts,
    PrefixRun,
    SeriesCensus,
    add_series_works,
    name_keys,
    number_prefix,
    number_serial,
    parse_day,
)
from ..aggregate.stale import IDENTITY_MARK, STALE_MARK
from ..crawlers.editions import ProductKey, parse_cid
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
           json_extract(j.value, '$.title'), json_extract(j.value, '$.series'), json_extract(j.value, '$.series_works'),
           json_type(j.value, '$.{STALE_MARK}'),
           json_type(j.value, '$.{IDENTITY_MARK}'), json_extract(j.value, '$.{IDENTITY_MARK}.state')
    FROM metadata AS m, json_each(m.raw) AS j
    WHERE m.discarded_at IS NULL AND m.raw IS NOT NULL
      AND typeof(j.key) = 'text' AND j.key != :nfo AND j.key NOT LIKE :nfo_lang
      AND j.type = 'object'
    """
)
# (12-21 补认第一部) 库里没弃置的片的片商 / 厂牌 / 导演 / 发行日, 与官方系列清单里的作品 (清单名 + 关联的本地系列名都算同名);
# 商品编号只取来源现在仍列出的作品
_FACTS_SQL = text("SELECT number, studio, publisher, directors, release FROM metadata WHERE discarded_at IS NULL")
_CATALOG_SQL = text(
    """
    SELECT c.name, w.number, w.release, CASE WHEN w.in_source THEN w.content_id END FROM series_catalog_works AS w
    JOIN series_catalogs AS c ON c.id = w.catalog_id WHERE w.kind = 'ORIGINAL'
    UNION
    SELECT s.name, w.number, w.release, CASE WHEN w.in_source THEN w.content_id END FROM series_catalog_links AS l
    JOIN series AS s ON s.id = l.series_id
    JOIN series_catalog_works AS w ON w.catalog_id = l.catalog_id WHERE w.kind = 'ORIGINAL'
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


def _film_facts(number: str, studio: Any, publisher: Any, directors: Any, release: Any) -> FilmFacts:
    names = directors if isinstance(directors, list) else []
    return FilmFacts(
        number,
        name_keys(studio if isinstance(studio, str) else None),
        name_keys(publisher if isinstance(publisher, str) else None),
        frozenset(k for d in names if isinstance(d, str) for k in name_keys(d)),
        parse_day(release if isinstance(release, str) else None),
    )


def _prefix_runs(films: Sequence[FilmFacts]) -> dict[tuple[str, str], PrefixRun]:
    """(厂牌比对键, 番号前缀) -> 最大序号与最早 / 最后发行日."""
    acc: dict[tuple[str, str], list[Any]] = {}
    for film in films:
        prefix, serial = number_prefix(film.number), number_serial(film.number)
        if not prefix or serial is None:
            continue
        for publisher in film.publishers:
            slot = acc.setdefault((publisher, prefix), [0, None, None])
            slot[0] = max(slot[0], serial)
            if film.release is not None:
                slot[1] = film.release if slot[1] is None else min(slot[1], film.release)
                slot[2] = film.release if slot[2] is None else max(slot[2], film.release)
    return {key: PrefixRun(*slot) for key, slot in acc.items()}


def census_from_rows(
    rows: Sequence[tuple[str, Mapping[str, Any] | None]],
    canon,
    *,
    film_rows: Sequence[Sequence[Any]] = (),
    catalog_rows: Sequence[Sequence[Any]] = (),
) -> SeriesCensus:
    """``film_rows``: (番号, 片商, 厂牌, 导演列表, 发行日), 库里没弃置的片 (补认第一部比相似点用); ``catalog_rows``: (系列名, 番号, 发行日, 商品编号), 官方系列清单的作品."""
    films: dict[str, dict[str, tuple[str, ...]]] = {}
    titles: dict[str, set[str]] = {}
    spellings: dict[str, Counter[tuple[bool, str]]] = {}
    official_films: dict[str, set[str]] = {}  # (12-21 审计 P5) 系列比对键 -> 官方来源给了它的番号
    listed_works: list[tuple[str, Any]] = []  # (清单 A-21) (系列比对键, 来源站系列页列出的作品)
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
                if works := snap.get("series_works"):
                    listed_works.append((series_key, works))
                official = str(key).split(":", 1)[0] in OFFICIAL_ACTOR_SITES
                spellings.setdefault(series_key, Counter())[(official, series.strip())] += 1
                if official:
                    official_films.setdefault(series_key, set()).add(number)
        unique_titles = tuple(dict.fromkeys(film_titles))
        for series_key in series_keys:
            films.setdefault(series_key, {})[number] = unique_titles
    for series_key, works in listed_works:  # 库里自己有的片用库里的片名, 系列页只补库里没有的
        add_series_works(films, series_key, _json_list(works))
    writings = {
        key: max(counts.items(), key=lambda kv: (kv[0][0], kv[1]))[0][1] for key, counts in spellings.items() if counts
    }
    film_facts = [_film_facts(*row) for row in film_rows]
    catalog: dict[str, list[FilmFacts]] = {}
    listed: dict[ProductKey, set[str]] = {}
    for name, number, release, content_id in catalog_rows:
        if isinstance(name, str) and isinstance(number, str) and (key := match_key(name)):
            catalog.setdefault(key, []).append(FilmFacts(number, release=parse_day(release)))
            if isinstance(content_id, str) and (parts := parse_cid(content_id)) is not None:
                listed.setdefault(parts.product, set()).add(key)
    return SeriesCensus(
        films,
        {k: frozenset(v) for k, v in titles.items()},
        canon,
        writings,
        {k: frozenset(v) for k, v in official_films.items()},
        {f.number.upper(): f for f in film_facts},
        {k: tuple(v) for k, v in catalog.items()},
        _prefix_runs(film_facts),
        {k: frozenset(v) for k, v in listed.items()},
    )


def _rows_from_sql(records: Sequence[Sequence[Any]]) -> list[tuple[str, dict[str, Any]]]:
    """SQL 取回的 (番号, 来源键, 片名, 系列, 旧快照标记类型, 身份标记类型, 身份状态) 还原成 ``census_from_rows`` 吃的「番号 -> 精简快照」."""
    films: dict[str, dict[str, Any]] = {}
    for number, key, title, series, works, stale_type, identity_type, state in records:
        snap: dict[str, Any] = {"title": title, "series": series, "series_works": works}
        if stale_type is not None:
            snap[STALE_MARK] = {}
        if identity_type == "object":
            snap[IDENTITY_MARK] = {"state": state}
        elif identity_type not in (None, "null"):
            snap[IDENTITY_MARK] = identity_type  # 不是对象的标记: 按没放行处理 (``_usable``)
        films.setdefault(number, {})[key] = snap
    return list(films.items())


def _json_list(value: Any) -> list[Any]:
    """SQL 直接取回的 JSON 列是文本: 还原成列表; 不是列表的当空."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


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
        fact_records = (await connection.execute(_FACTS_SQL)).all()
        catalog_rows = (await connection.execute(_CATALOG_SQL)).all()

        def build() -> SeriesCensus:  # (fork) 只读上面取出的纯数据行, 放线程: 首次要算两秒以上
            film_rows = [(n, st, pb, _json_list(d), r) for n, st, pb, d, r in fact_records]
            return census_from_rows(
                _rows_from_sql(records), canon_key_function(canon), film_rows=film_rows, catalog_rows=catalog_rows
            )

        census = await asyncio.to_thread(build)
        _CACHE[engine] = (time.monotonic(), census)
        return census
