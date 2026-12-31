"""(fork) 系列补全: 一览没给演员的作品, 按演员库里各站作品表推测的演员. 读取时现算, 不落库, 只在作品卡上显示.

取法 (用户 12-21 定): 有演员被两个以上站点组 (``aggregate/actor_merge.py::site_group``) 的作品表列了这部时, 取这些演员;
没有而全部线索只来自一个站点组时, 取那一组列的 (页面写明是哪个站); 几个站点组各说各的不给.
演员快照只用当前有效的 (去掉旧数据与身份核对排除 / 定不下的站), 男演员不算.
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import TextClause, text
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_merge import site_group
from ...aggregate.stale import IDENTITY_MARK, STALE_MARK, is_identity_marked, is_stale
from ...crawlers.actor.film_numbers import expand_listed_numbers
from ...crawlers.parsing import fold_number
from ...enums import ActorGender
from .. import sql_casefold  # noqa: F401  # (fork) 注册 amane_casefold
from ..models import Actor, SeriesCatalogWork
from .base import RepositoryMixinBase

__all__ = [
    "MIN_HINT_GROUPS",
    "ActorHint",
    "FilmListing",
    "SeriesActorHintsRepoMixin",
    "WorkActorHints",
    "hinted_actors",
]

MIN_HINT_GROUPS = 2
"""至少几个站点组的作品表列了这部作品, 才算几站一致."""

_CHUNK = 500

# 在 SQL 里展开各站作品表, 只取回对得上的条目: 整份 raw 有几十 KB, 全读进 Python 会占住事件循环.
# 粗筛: 折叠后等于要找的番号, 或带括号 (「错号（正号）」写法, 拆开后才知道); 细判在 ``hinted_actors``.
# raw 不是合法 JSON、快照不是对象时当空对象, 一行坏数据不让整条查询报错.
_LISTINGS_SQL = (
    "SELECT a.id, s.key, n.value, "
    f"json_type(s.value, '$.{STALE_MARK}') IS NOT NULL, "
    f"json_type(s.value, '$.{IDENTITY_MARK}') IS NOT NULL, "
    f"json_extract(s.value, '$.{IDENTITY_MARK}.state') "
    "FROM actors a, "
    "json_each(CASE WHEN json_valid(a.raw) THEN a.raw ELSE '{}' END) s, "
    "json_each(CASE WHEN s.type = 'object' THEN s.value ELSE '{}' END, '$.film_numbers') n "
    "WHERE n.type = 'text' AND ("
    "{fold}(replace(replace(n.value, '-', ''), ' ', '')) IN (SELECT value FROM json_each(:keys)) "
    "OR instr(n.value, '(') > 0 OR instr(n.value, '（') > 0)"
)


def _listings_query(keys: Sequence[str]) -> TextClause:
    """番号全是 ASCII 时用内置 ``lower``; 否则两边都按 ``casefold`` 折 (内置的不折全角字母)."""
    fold = "lower" if all(key.isascii() for key in keys) else "amane_casefold"
    return text(_LISTINGS_SQL.replace("{fold}", fold))


@dataclass(frozen=True)
class FilmListing:
    """一位演员在一个来源 (``site`` 或 ``site:lang``) 的作品表里的一条番号."""

    actor: str
    gender: ActorGender
    source: str
    number: str


@dataclass(frozen=True)
class ActorHint:
    name: str
    sites: list[str]
    """作品表列了这部的站点名, 按字母序."""


@dataclass(frozen=True)
class WorkActorHints:
    actors: list[ActorHint]
    agreed: bool
    """两个以上站点组一致; False 为只有一个站点组有线索."""


def hinted_actors(numbers: Iterable[str], listings: Iterable[FilmListing]) -> dict[str, WorkActorHints]:
    """番号 -> 推测的演员 (列出的站点组多的在前, 同样多按名字); 没有推测的番号不在结果里. 番号按 ``fold_number`` 比."""
    wanted: dict[str, list[str]] = {}
    for number in numbers:
        wanted.setdefault(fold_number(number), []).append(number)
    found: dict[str, dict[str, set[str]]] = {}
    for listing in listings:
        if listing.gender is ActorGender.MALE:
            continue
        for folded in {fold_number(n) for n in expand_listed_numbers([listing.number])} & wanted.keys():
            found.setdefault(folded, {}).setdefault(listing.actor, set()).add(listing.source)
    out: dict[str, WorkActorHints] = {}
    for folded, by_name in found.items():
        groups = {name: {site_group(source) for source in sources} for name, sources in by_name.items()}
        names = [name for name, seen in groups.items() if len(seen) >= MIN_HINT_GROUPS]
        agreed = bool(names)
        if not agreed:
            if len(set[str]().union(*groups.values())) > 1:
                continue
            names = list(by_name)
        names.sort(key=lambda name: (-len(groups[name]), name))
        hints = WorkActorHints(
            actors=[ActorHint(name, sorted({s.split(":", 1)[0] for s in by_name[name]})) for name in names],
            agreed=agreed,
        )
        out.update(dict.fromkeys(wanted[folded], hints))
    return out


def _usable(stale: object, marked: object, state: object) -> bool:
    """按快照上的标记判能不能用, 口径同 ``aggregate/stale.py::current_sources``."""
    marks: dict[str, Any] = {}
    if stale:
        marks[STALE_MARK] = True
    if marked:
        marks[IDENTITY_MARK] = {"state": state}
    return not is_stale(marks) and not is_identity_marked(marks)


async def _film_listings(session: AsyncSession, numbers: Sequence[str]) -> list[FilmListing]:
    conn = await session.connection()
    keys = json.dumps(sorted({fold_number(n) for n in numbers}))
    rows = [
        (int(actor_id), str(source), str(number))
        for actor_id, source, number, stale, marked, state in (
            await conn.execute(_listings_query(json.loads(keys)), {"keys": keys})
        ).all()
        if _usable(stale, marked, state)
    ]
    ids = sorted({actor_id for actor_id, _, _ in rows})
    people: dict[int, tuple[str, ActorGender]] = {}
    for start in range(0, len(ids), _CHUNK):
        stmt = select(Actor.id, Actor.name, Actor.gender).where(col(Actor.id).in_(ids[start : start + _CHUNK]))
        for actor_id, name, gender in (await session.exec(stmt)).all():
            if actor_id is not None:
                people[actor_id] = (name, ActorGender(gender))
    return [FilmListing(*people[actor_id], source, number) for actor_id, source, number in rows if actor_id in people]


class SeriesActorHintsRepoMixin(RepositoryMixinBase):
    async def series_actor_hints(self, catalog_id: int) -> dict[str, WorkActorHints]:
        """清单里一览没给演员的作品 -> 按演员库推测的演员; 清单不存在或都有演员时为空."""
        async with self._session() as session:
            stmt = select(SeriesCatalogWork.number, SeriesCatalogWork.actors).where(
                col(SeriesCatalogWork.catalog_id) == catalog_id
            )
            numbers = sorted({number for number, actors in (await session.exec(stmt)).all() if not actors})
            if not numbers:
                return {}
            return hinted_actors(numbers, await _film_listings(session, numbers))
