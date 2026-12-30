"""``_provider_kin`` + ``_kin`` (整批只扫一次演员表) 与逐个站点编号各查一次的写法, 结果逐项相同."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

import pytest
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from amane.db.models import Actor, ActorAlias, ActorSiteId
from amane.db.repos.costars import _NAME_KEYED_PROVIDERS, _kin, _provider_kin

if TYPE_CHECKING:
    from amane.db.repository import Repository


async def _one_scan_per_id(session: AsyncSession, actor: Actor, names: Collection[str]) -> tuple[str, ...]:
    """改写前的函数体 (原样), 当作基准."""
    found: set[int] = set()
    stmt = select(col(ActorSiteId.site), col(ActorSiteId.site_person_id)).where(col(ActorSiteId.actor_id) == actor.id)
    for site, person in (await session.exec(stmt)).all():
        same = select(col(ActorSiteId.actor_id)).where(
            col(ActorSiteId.site) == site, col(ActorSiteId.site_person_id) == person
        )
        found.update((await session.exec(same)).all())
    for site, person in (actor.provider_ids or {}).items():
        if site in _NAME_KEYED_PROVIDERS or not person:
            continue
        same = select(col(Actor.id)).where(func.json_extract(col(Actor.provider_ids), f'$."{site}"') == person)
        found.update(i for i in (await session.exec(same)).all() if i is not None)
    if names:
        found.update(
            (await session.exec(select(col(ActorAlias.actor_id)).where(col(ActorAlias.name).in_(list(names))))).all()
        )
    found.discard(actor.id or 0)
    stmt = select(col(Actor.name)).where(col(Actor.id).in_(sorted(found)))
    return tuple(sorted((await session.exec(stmt)).all()))


# (展示名, provider_ids, 别名, 影片来源给的站点编号)
_PEOPLE: list[tuple[str, dict[str, Any], tuple[str, ...], tuple[tuple[str, str], ...]]] = [
    ("A", {"javdb": "x1", "avbase": "10"}, ("shared",), (("dmm", "900"),)),
    ("B", {"javdb": "x1"}, (), ()),
    ("C", {"avbase": "10"}, ("Shared",), ()),
    ("D", {"javdb": "X1"}, ("shared",), ()),  # 编号与别名只差大小写
    ("E", {"avbase": "x1"}, (), ()),  # 同一编号值在别的站
    ("F", {"gfriends": "same"}, (), (("dmm", "900"),)),
    ("G", {"gfriends": "same"}, (), ()),  # 名字当编号的站不算
    ("H", {"javdb": "", "minnano": "7"}, ("A",), ()),
    ("I", {"javdb": "", "minnano": "07"}, (), ()),
    ("J", {"minnano": 7}, (), ()),  # 库里存成数字: 与字符串编号不相等
    ("K", {"minnano": 7}, (), ()),
    ("L", {}, ("A", "shared"), ()),
    ("Ａ", {"wikidata": "Q1"}, (), ()),  # 全角写法的同名
    ("M", {"wikidata": "Q1", "javdb": "x1", "avbase": "10"}, (), ()),
    ("N", {"javdb": 'it\'s "quoted"'}, (), ()),
    ("O", {"javdb": 'it\'s "quoted"'}, (), ()),
]


@pytest.mark.asyncio
async def test_kin_is_the_same_as_scanning_once_per_provider_id(repo: Repository) -> None:
    async with repo._write_session() as session:
        for name, provider_ids, aliases, site_ids in _PEOPLE:
            actor = Actor(name=name, provider_ids=provider_ids)
            session.add(actor)
            await session.flush()
            assert actor.id is not None
            session.add_all([ActorAlias(actor_id=actor.id, name=a) for a in aliases])
            session.add_all([ActorSiteId(actor_id=actor.id, site=s, site_person_id=p, name=name) for s, p in site_ids])
        await session.commit()

    async with repo._session() as session:
        actors = list((await session.exec(select(Actor).order_by(col(Actor.id)))).all())
        alias_rows = (await session.exec(select(ActorAlias.actor_id, ActorAlias.name))).all()
        whole = await _provider_kin(session, actors)
        seen: dict[str, tuple[str, ...]] = {}
        for actor in actors:
            names = (actor.name, *(n for i, n in alias_rows if i == actor.id))
            expected = await _one_scan_per_id(session, actor, names)
            assert await _kin(session, actor, names, whole) == expected, actor.name
            # 只为她一个人取时也一样
            assert await _kin(session, actor, names, await _provider_kin(session, [actor])) == expected, actor.name
            seen.setdefault(actor.name, expected)
    assert seen["A"] == ("B", "C", "D", "F", "H", "L", "M")
    assert seen["J"] == ("K",)
    assert seen["G"] == ()
    assert seen["N"] == ("O",)
