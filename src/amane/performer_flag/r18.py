"""r18dev (本机 PostgreSQL 数据包, 只读): 与某个名字同名的演员的署名作品, 供判定做「共同作品」与「两源互证」.

只查名字与名单来源条目对得上的那几位 (不扫全库). 同名的不同人各是一份 (按 actress id), 判定时只认作品与库内署名作品有交集的那几位,
结果用来和名单来源列出的作品求交集 / 统计带 DMM 类目的比例, 不单独当证据.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any  # (fork) Any

from sqlalchemy import text

from ..crawlers.r18dev.stage_names import BRACKETED_NAME_SQL, split_stage_names  # (fork)
from .categories import R18_CATEGORY_IDS
from .judge import R18Works
from .numbers import key_of_cid

if TYPE_CHECKING:
    from ..crawlers.r18dev import R18Database

_SELECT = (  # (fork) 按名字与按 id 两种条件共用
    "SELECT a.name_kanji AS name, a.id AS aid, va.content_id AS cid, "
    "COALESCE((SELECT array_agg(DISTINCT c.name_ja ORDER BY c.name_ja) FROM derived_video_category vc "
    "JOIN derived_category c ON c.id = vc.category_id "
    "WHERE vc.content_id = va.content_id AND vc.category_id = ANY(:cats)), ARRAY[]::text[]) AS flagged "
    "FROM derived_actress a JOIN derived_video_actress va ON va.actress_id = a.id "
    "WHERE "
)
_ORDER = " ORDER BY a.id, va.content_id"  # (fork) 判定并列时结果稳定
_ROWS = text(_SELECT + "a.name_kanji = ANY(:names)" + _ORDER)
# (fork) ↓ 精确没有行的名字, 按「現名（旧名）」拆开对上 actress id
_BRACKETED = text(f"SELECT id, name_kanji FROM derived_actress WHERE {BRACKETED_NAME_SQL} ORDER BY id")
_ROWS_BY_ID = text(_SELECT + "a.id = ANY(:ids)" + _ORDER)
# (fork) ↑


async def lookup_by_names(db: R18Database, names: Sequence[str]) -> dict[str, list[R18Works]]:
    """名字 (日文原写法) -> 叫这个名字的各位 r18dev 演员 (按 actress id 分开) 的署名作品 (内容编号换成番号键, 按作品去重).

    同名的不同人不合并: 由判定按库内作品锚定到同一个人 (``judge._judge_actor``).
    (fork) 精确没有行的名字, 再按「現名（旧名）」拆开的各个名字对, 结果仍以查询的名字为键.
    """
    if not names:
        return {}
    async with db.session() as session:
        rows: list[Any] = list(
            (await session.execute(_ROWS, {"names": list(names), "cats": list(R18_CATEGORY_IDS)})).all()
        )
        # (fork) ↓
        if missing := set(names) - {row[0] for row in rows}:
            owners: dict[int, list[str]] = defaultdict(list)
            for aid, kanji in (await session.execute(_BRACKETED)).all():
                for part in split_stage_names(kanji):
                    if part.kanji in missing:
                        owners[int(aid)].append(part.kanji)
            if owners:
                params = {"ids": sorted(owners), "cats": list(R18_CATEGORY_IDS)}
                for _, aid, cid, flagged in (await session.execute(_ROWS_BY_ID, params)).all():
                    rows.extend((name, aid, cid, flagged) for name in owners[int(aid)])
        # (fork) ↑
    return await asyncio.to_thread(_grouped, rows)  # (fork, Q248) 逐行换番号键不占事件循环


def _grouped(rows: Sequence[Any]) -> dict[str, list[R18Works]]:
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
