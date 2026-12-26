"""(fork) 库里别的演员是否采用着同一个外部页 (规则见 ``aggregate/actor_identity._apply_page_claims``)."""

from __future__ import annotations

from collections.abc import Collection, Mapping

from sqlalchemy import ColumnElement, func, or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_dup import normalize_id
from ...aggregate.actor_identity import FILL_ONLY, PAGE_ID_OWNER, PageClaim
from ..actor_page_index import MERGED, actor_page_index
from ..models import Actor, ActorIdentityRecord, MetadataActor
from .base import RepositoryMixinBase

__all__ = ["ActorPageClaimsRepoMixin", "not_fill_only"]


def not_fill_only() -> ColumnElement[bool]:
    """(fork) 身份记录不是只填空采用的 (``FILL_ONLY``): 那种页只补空字段, 不当独立来源."""
    return func.coalesce(func.json_extract(col(ActorIdentityRecord.detail), f"$.{FILL_ONLY}"), 0) == 0


async def _adopting(session: AsyncSession, actor_ids: set[int], key: str, norm: str) -> set[int]:
    """``actor_ids`` 里, 给出这个编号的快照确实被采用的那些."""
    if not actor_ids:
        return set()
    rows = await session.exec(
        select(ActorIdentityRecord.actor_id, ActorIdentityRecord.site, Actor.raw)
        .join(Actor, col(Actor.id) == col(ActorIdentityRecord.actor_id))
        .where(col(ActorIdentityRecord.actor_id).in_(sorted(actor_ids)), col(ActorIdentityRecord.status) == "accepted")
    )
    found: set[int] = set()
    for owner, site, raw in rows.all():
        page = (raw or {}).get(site)
        ids = page.get("provider_ids") if isinstance(page, dict) else None
        if isinstance(ids, dict) and normalize_id(key, ids.get(key)) == norm:
            found.add(int(owner))
    return found


async def _disowning(session: AsyncSession, actor_ids: Collection[int], ids: Mapping[str, str]) -> set[tuple[int, str]]:
    """(fork) ``actor_ids`` 里认出「带这些编号的页面不是自己的」(``PAGE_ID_OWNER``) 的: ``(演员, 页面的站)``."""
    if not actor_ids or not ids:
        return set()
    detail = col(ActorIdentityRecord.detail)
    rows = await session.exec(
        select(ActorIdentityRecord.actor_id, ActorIdentityRecord.site).where(
            col(ActorIdentityRecord.actor_id).in_(sorted(actor_ids)),
            func.json_extract(detail, f"$.{PAGE_ID_OWNER}") == 1,
            or_(*(func.json_extract(detail, f'$.page_ids."{key}"') == value for key, value in ids.items())),
        )
    )
    return {(int(owner), str(site)) for owner, site in rows.all()}


class ActorPageClaimsRepoMixin(RepositoryMixinBase):
    async def actors_with_contested_ids(self) -> set[int]:
        """(fork) 有编号与别的演员相同的演员."""
        async with self._session() as session:
            return await actor_page_index(session).contested(session)

    async def taken_provider_ids(self, actor_id: int, ids: Mapping[str, str]) -> dict[str, list[int]]:
        """(fork, 审计 P4) 外部编号 ``ids`` (键 -> 值) 里已被库里别的演员占着的: 键 -> 那些演员的 id. 写入前查, 已被别人采用的不写.

        占着 = 写在她的 ``provider_ids`` 里, 或她被采用 (身份记录 ``accepted``) 的站点快照给着这个编号: 只看前者的话,
        编号归谁随两人谁后计算而变."""
        wanted = {key: norm for key, value in ids.items() if (norm := normalize_id(key, value)) is not None}
        if not wanted:
            return {}
        out: dict[str, list[int]] = {}
        async with self._session() as session:
            index = actor_page_index(session)
            for key, norm in wanted.items():
                merged = await index.owners(session, MERGED, {key: norm}) - {actor_id}
                listed = await index.owners_anywhere(session, key, norm) - merged - {actor_id}
                adopting = await _adopting(session, listed, key, norm)
                # (fork) 认出那一页不是自己的 (``PAGE_ID_OWNER``): 别的页面写着这个编号不算她占着
                others = merged | (adopting - {owner for owner, _ in await _disowning(session, adopting, {key: norm})})
                if others:  # 再查一遍人还在不在: 整批清空条目不经 ORM, 索引里可能还留着
                    alive = (await session.exec(select(Actor.id).where(col(Actor.id).in_(sorted(others))))).all()
                    if ids_left := sorted(int(i) for i in alive if i is not None):
                        out[key] = ids_left
        return out

    async def find_page_claims(
        self, actor_id: int, page_ids: Mapping[str, Mapping[str, str]]
    ) -> dict[str, list[PageClaim]]:
        """站 -> 库里也采用着这一页的别的演员 (有影片的才算; 没影片的多半是重复建的空壳, 交查重).

        「采用着」: 合并后的 ``Actor.provider_ids`` 里有同一个编号 (以前采用时写进去的), 或这个站的身份记录 ``detail.page_ids``
        有同一个编号. (fork, 用户 12-21 第 2 轮) 不看对方上次的判定状态, 并直接在演员的站点快照里找同一个编号 (旧记录没记 ``page_ids`` 的也找得到):
        否则结果随谁先处理变. 对方对这一页有没有证据、是不是已判定不是她, 由调用方当场核对. ``page_ids`` 的值已归一 (``own_page_ids``)."""
        wanted = {site: ids for site, ids in page_ids.items() if ids}
        if not wanted:
            return {}
        found: dict[str, set[int]] = {}
        async with self._session() as session:
            index = actor_page_index(session)  # 整表的编号只建一次索引, 之后只重读改过的演员
            for site, mine in wanted.items():
                found[site] = await index.owners(session, MERGED, mine) | await index.owners(session, site, mine)
                # 记录里的 ``page_ids`` 写入时已归一 (``own_page_ids``): 在库里直接比, 不必把每条依据都读出来解析
                adopted = select(ActorIdentityRecord.actor_id).where(
                    col(ActorIdentityRecord.site) == site,
                    or_(
                        *(
                            func.json_extract(col(ActorIdentityRecord.detail), f'$.page_ids."{key}"') == value
                            for key, value in mine.items()
                        )
                    ),
                )
                found[site] |= {int(i) for i in (await session.exec(adopted)).all()}
                found[site].discard(actor_id)
            found = {site: owners for site, owners in found.items() if owners}
            others = sorted({pid for by_site in found.values() for pid in by_site})
            if not others:
                return {}
            with_films = set(
                (
                    await session.exec(
                        select(MetadataActor.actor_id).where(col(MetadataActor.actor_id).in_(others)).distinct()
                    )
                ).all()
            )
            names = {
                int(pid): str(name)
                for pid, name in (
                    await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(others)))
                ).all()
                if pid is not None
            }
            confirmed = {
                (int(other), str(site))
                for other, site in (
                    await session.exec(
                        select(ActorIdentityRecord.actor_id, ActorIdentityRecord.site).where(
                            col(ActorIdentityRecord.actor_id).in_(others),
                            col(ActorIdentityRecord.site).in_(sorted(found)),
                            col(ActorIdentityRecord.evidence) == "confirmed",
                        )
                    )
                ).all()
            }
            disowned = {
                (owner, site)
                for site in found
                for owner, record_site in await _disowning(session, found[site], wanted[site])
                if record_site == site
            }
        return {
            site: [
                PageClaim(pid, names.get(pid, ""), (pid, site) in confirmed, (pid, site) in disowned)
                for pid in sorted(by_site)
                if pid in with_films and pid in names
            ]
            for site, by_site in found.items()
        }
