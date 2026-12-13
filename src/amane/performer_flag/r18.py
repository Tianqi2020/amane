"""r18dev (本机 PostgreSQL 数据包, 只读): 与某个名字同名的演员的署名作品, 供判定做「共同作品」与「两源互证」.

只查名字与名单来源条目对得上的那几位 (不扫全库). 同名的不同人的作品会混在一起, 所以这里的结果只用来和名单来源列出的作品求交集 /
统计带 DMM 类目的比例, 不单独当证据.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from sqlalchemy import text

from .categories import R18_CATEGORY_IDS
from .judge import R18Works
from .numbers import key_of_cid

if TYPE_CHECKING:
    from ..crawlers.r18dev import R18Database

_ROWS = text(
    "SELECT a.name_kanji AS name, va.content_id AS cid, "
    "COALESCE((SELECT array_agg(DISTINCT c.name_ja) FROM derived_video_category vc "
    "JOIN derived_category c ON c.id = vc.category_id "
    "WHERE vc.content_id = va.content_id AND vc.category_id = ANY(:cats)), ARRAY[]::text[]) AS flagged "
    "FROM derived_actress a JOIN derived_video_actress va ON va.actress_id = a.id "
    "WHERE a.name_kanji = ANY(:names)"
)


async def lookup_by_names(db: R18Database, names: Sequence[str]) -> dict[str, R18Works]:
    """名字 (日文原写法) -> 同名演员的署名作品 (内容编号换成番号键, 按作品去重)."""
    if not names:
        return {}
    async with db.session() as session:
        rows = (await session.execute(_ROWS, {"names": list(names), "cats": list(R18_CATEGORY_IDS)})).all()
    keys: dict[str, set[str]] = defaultdict(set)
    flagged_films: dict[str, set[str]] = defaultdict(set)
    categories: dict[str, dict[str, None]] = defaultdict(dict)
    for name, cid, flagged in rows:
        key = key_of_cid(str(cid))
        if key is None:
            continue
        keys[name].add(key)
        if flagged:
            flagged_films[name].add(key)
            for category in flagged:
                categories[name][str(category)] = None
    return {
        name: R18Works(
            film_keys=frozenset(film_keys),
            total=len(film_keys),
            flagged=len(flagged_films[name]),
            category_names=tuple(categories[name]),
        )
        for name, film_keys in keys.items()
    }


def merge_for_actor(names: Sequence[str], found: Mapping[str, R18Works]) -> R18Works | None:
    """一位演员的各写法 (名字与别名) 查到的结果合并 (同一部片算一次)."""
    parts = [found[name] for name in names if name in found]
    if not parts:
        return None
    film_keys = frozenset().union(*(p.film_keys for p in parts))
    # 作品数 / 带类目数按并集重算: 各写法下的作品集合可能重叠.
    flagged = max(p.flagged for p in parts) if len(parts) == 1 else min(len(film_keys), sum(p.flagged for p in parts))
    categories = tuple(dict.fromkeys(c for p in parts for c in p.category_names))
    return R18Works(film_keys=film_keys, total=len(film_keys), flagged=flagged, category_names=categories)
