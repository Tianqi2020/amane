"""r18dev (本机 PostgreSQL 数据包, 只读): 与某个名字同名的演员的署名作品, 供判定做「共同作品」与「两源互证」.

只查名字与名单来源条目对得上的那几位 (不扫全库). 同名的不同人各是一份 (按 actress id), 判定时只认作品与库内署名作品有交集的那几位,
结果用来和名单来源列出的作品求交集 / 统计带 DMM 类目的比例, 不单独当证据.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import text

from .categories import R18_CATEGORY_IDS
from .judge import R18Works
from .numbers import key_of_cid

if TYPE_CHECKING:
    from ..crawlers.r18dev import R18Database

_ROWS = text(
    "SELECT a.name_kanji AS name, a.id AS aid, va.content_id AS cid, "
    "COALESCE((SELECT array_agg(DISTINCT c.name_ja) FROM derived_video_category vc "
    "JOIN derived_category c ON c.id = vc.category_id "
    "WHERE vc.content_id = va.content_id AND vc.category_id = ANY(:cats)), ARRAY[]::text[]) AS flagged "
    "FROM derived_actress a JOIN derived_video_actress va ON va.actress_id = a.id "
    "WHERE a.name_kanji = ANY(:names)"
)


async def lookup_by_names(db: R18Database, names: Sequence[str]) -> dict[str, list[R18Works]]:
    """名字 (日文原写法) -> 叫这个名字的各位 r18dev 演员 (按 actress id 分开) 的署名作品 (内容编号换成番号键, 按作品去重).

    同名的不同人不合并: 由判定按库内作品锚定到同一个人 (``judge._judge_actor``).
    """
    if not names:
        return {}
    async with db.session() as session:
        rows = (await session.execute(_ROWS, {"names": list(names), "cats": list(R18_CATEGORY_IDS)})).all()
    keys: dict[tuple[str, int], set[str]] = defaultdict(set)
    flagged_films: dict[tuple[str, int], set[str]] = defaultdict(set)
    categories: dict[tuple[str, int], dict[str, None]] = defaultdict(dict)
    for name, aid, cid, flagged in rows:
        key = key_of_cid(str(cid))
        if key is None:
            continue
        who = (name, int(aid))
        keys[who].add(key)
        if flagged:
            flagged_films[who].add(key)
            for category in flagged:
                categories[who][str(category)] = None
    out: dict[str, list[R18Works]] = defaultdict(list)
    for (name, aid), film_keys in keys.items():
        out[name].append(
            R18Works(
                actress_id=aid,
                film_keys=frozenset(film_keys),
                total=len(film_keys),
                flagged=len(flagged_films[(name, aid)]),
                category_names=tuple(categories[(name, aid)]),
            )
        )
    return dict(out)
