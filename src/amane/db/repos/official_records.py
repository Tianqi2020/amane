"""(fork) 两个演员条目是不是两条官方记录 (口径见 ``aggregate/merge_evidence.separate_official_entries``): 是的话任何自动合并都不做.

单独成模块: 分类查重仓库 (合并的入口) 与撤回合并 (``actor_unmerge``) 都要用.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import combinations

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_dup import normalize_id
from ...aggregate.merge_evidence import separate_official_entries
from ..models import Actor, ActorSiteId

__all__ = ["DMM_SITES", "official_conflict"]

DMM_SITES = frozenset({"dmm", "r18dev"})


async def _official_ids(session: AsyncSession, actor: Actor) -> set[str]:
    """她的 DMM 女优编号: 影片署名给的 (``dmm`` / ``r18dev``) 加档案里的 ``fanza``."""
    rows = await session.exec(
        select(ActorSiteId.site, ActorSiteId.site_person_id).where(col(ActorSiteId.actor_id) == actor.id)
    )
    found = {str(pid) for site, pid in rows.all() if str(site).split(":")[0] in DMM_SITES}
    if value := normalize_id("fanza", (actor.provider_ids or {}).get("fanza")):
        found.add(value)
    return found


async def official_conflict(session: AsyncSession, names: Sequence[str]) -> str | None:
    """``names`` (展示名) 里任两位是两条官方记录时返回说明."""
    people = (await session.exec(select(Actor).where(col(Actor.name).in_(list(names))).order_by(col(Actor.id)))).all()
    ids = [await _official_ids(session, person) for person in people]
    for (a, dmm_a), (b, dmm_b) in combinations(zip(people, ids, strict=True), 2):
        if why := separate_official_entries(dmm_a, dmm_b, a.provider_ids, b.provider_ids):
            return f"{a.name} / {b.name}: {why}"
    return None
