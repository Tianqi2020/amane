"""(fork) 库里已有的片: 只靠别名认错人的改认给同名的另一位 (判定在 ``aggregate/alias_scope.py``), 定不下的进待审, 可撤销."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_identity import identity_key
from ...aggregate.alias_scope import Namesake, Verdict, judge
from ...lineage.guard import lineage_entry, note_changes
from ...utils.name_key import match_key
from ..actor_recheck import note_partner_recheck
from ..alias_films import (
    ALIAS_FILMS_KIND,
    ALIAS_REVIEW_PREFIX,
    alias_film,
    kept_together,
    load_holder,
    load_namesake,
    mark_apart,
)
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ActorSiteId,
    Metadata,
    MetadataActor,
)
from .actor_field_reviews import NO_LONGER_CONFLICT, ActorFieldReviewsRepoMixin
from .base import acquire_write_lock

__all__ = ["AliasPlan", "AliasReassignRepoMixin", "revert_alias_films_in_session"]


@dataclass(frozen=True)
class AliasPlan:
    holder_id: int
    holder_name: str
    alias: str
    move: dict[int, str] = field(default_factory=dict)
    """影片 id -> 依据."""
    review: dict[int, str] = field(default_factory=dict)
    numbers: dict[int, str] = field(default_factory=dict)
    person_ids: frozenset[str] = frozenset()
    """要跟着片走的官方女优编号 (不是她自己的)."""


class AliasReassignRepoMixin(ActorFieldReviewsRepoMixin):
    async def alias_holder_ids(self, actor_id: int) -> list[int]:
        """改认要看的几位: 她自己, 加把她的展示名当别名的."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return []
            others = (await session.exec(select(ActorAlias.actor_id).where(col(ActorAlias.name) == actor.name))).all()
        return sorted({actor_id, *(int(i) for i in others)})

    async def set_actor_alias_scopes(self, actor_id: int, scopes: Mapping[str, list[str]]) -> None:
        """把 minnano 页面写的别名适用范围记进她的 minnano 快照 (旧快照解析时没留)."""
        async with self._write_session() as session:
            actor = await session.get(Actor, actor_id)
            page = (actor.raw or {}).get("minnano") if actor is not None else None
            if actor is None or not isinstance(page, dict) or page.get("alias_scopes", {}) == dict(scopes):
                return
            updated = {k: v for k, v in page.items() if k != "alias_scopes"}
            if scopes:
                updated["alias_scopes"] = dict(scopes)
            actor.raw = {**(actor.raw or {}), "minnano": updated}
            session.add(actor)
            await session.commit()

    async def plan_alias_reassign(self, actor_id: int) -> list[AliasPlan]:
        """只读: 她自己按别名挂着的片, 以及别人把她展示名当别名挂着的片."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return []
            own = (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))).all()
            pairs = [(actor, name) for name in own]
            others = (
                await session.exec(
                    select(Actor)
                    .join(ActorAlias, col(ActorAlias.actor_id) == col(Actor.id))
                    .where(col(ActorAlias.name) == actor.name, col(Actor.id) != actor_id)
                )
            ).all()
            pairs += [(other, actor.name) for other in others]
            plans = [await self._plan_pair(session, holder, name) for holder, name in pairs]
        return [p for p in plans if p is not None]

    async def _plan_pair(self, session: AsyncSession, holder: Actor, name: str) -> AliasPlan | None:
        assert holder.id is not None
        key = identity_key(name)
        if not key or key == identity_key(holder.name) or await kept_together(session, holder, name):
            return None
        shown = (await session.exec(select(Actor).where(Actor.name == name))).first()
        namesake = await load_namesake(session, shown) if shown is not None else None
        side = await load_holder(session, holder, key)
        linked = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == holder.id)
        films = (
            await session.exec(select(Metadata).where(col(Metadata.id).in_(linked)).order_by(col(Metadata.id)))
        ).all()
        plan = AliasPlan(holder.id, holder.name, name)
        moved_ids: set[str] = set()
        for meta in films:
            assert meta.id is not None
            if holder.name not in (meta.actors or []):
                continue
            film = alias_film(meta, key)
            decision = judge(film, side, key, namesake)
            if decision.verdict is Verdict.STAY:
                continue
            (plan.move if decision.verdict is Verdict.MOVE else plan.review)[meta.id] = decision.reason
            plan.numbers[meta.id] = meta.number
            if decision.verdict is Verdict.MOVE:
                moved_ids |= film.person_ids - side.person_ids
        # 本次要建出展示名是这个别名的一位时, 待审的按「她已在库里」再判一次, 同一次重算归完 (与之后重刮一致)
        if namesake is None and plan.move and plan.review:
            created = Namesake(person_ids=frozenset(moved_ids))
            for meta in films:
                if meta.id not in plan.review:
                    continue
                decision = judge(alias_film(meta, key), side, key, created)
                if decision.verdict is Verdict.MOVE:
                    del plan.review[meta.id]
                    plan.move[meta.id] = decision.reason
        return AliasPlan(holder.id, holder.name, name, plan.move, plan.review, plan.numbers, frozenset(moved_ids))

    async def alias_reassign_candidates(self, actor_ids: Collection[int]) -> set[int]:
        """``actor_ids`` 里改认会动到 (挪片或进待审) 的几位."""
        async with self._session() as session:
            rows = (await session.exec(select(ActorAlias.actor_id, ActorAlias.name))).all()
            shown = set((await session.exec(select(Actor.name))).all())
            numbered: dict[int, set[str]] = {}
            for actor_id, pid in (await session.exec(select(ActorSiteId.actor_id, ActorSiteId.site_person_id))).all():
                numbered.setdefault(int(actor_id), set()).add(pid)
        wanted = set(actor_ids)
        found: set[int] = set()
        for actor_id, name in rows:
            holder_id = int(actor_id)
            # 只有另有一位叫这个名字、或名下有两个官方编号时才可能动; 先按这两条粗筛, 不逐位读片
            if holder_id not in wanted or holder_id in found:
                continue
            if name not in shown and len(numbered.get(holder_id, ())) < 2:
                continue
            async with self._session() as session:
                holder = await session.get(Actor, holder_id)
                plan = await self._plan_pair(session, holder, name) if holder is not None else None
            if plan is not None and (plan.move or plan.review):
                found.add(holder_id)
        return found

    @lineage_entry("actor_alias_reassign")
    async def apply_alias_reassign(self, plan: AliasPlan) -> int | None:
        """照计划挪片、记待审; 返回改认到的演员 id (没有要挪的为 ``None``). 库里没有叫这个名字的就新建 (提交时自动排资料刮削)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            holder = await session.get(Actor, plan.holder_id)
            if holder is None or holder.name != plan.holder_name:
                return None
            await self._save_alias_review(session, plan)
            if not plan.move:
                await session.commit()
                return None
            target = (await session.exec(select(Actor).where(Actor.name == plan.alias))).first()
            if target is None:
                target = Actor(name=plan.alias, gender=holder.gender, match_key=match_key(plan.alias))
                session.add(target)
                await session.flush()
            assert target.id is not None
            films: list[dict[str, Any]] = []
            for metadata_id in sorted(plan.move):
                film = await session.get(Metadata, metadata_id)
                link = (
                    await session.exec(
                        select(MetadataActor).where(
                            col(MetadataActor.metadata_id) == metadata_id,
                            col(MetadataActor.actor_id) == plan.holder_id,
                        )
                    )
                ).first()
                if film is None or link is None:
                    continue
                before = list(film.actors or [])
                after = list(dict.fromkeys(target.name if n == holder.name else n for n in before))
                there = (
                    await session.exec(
                        select(MetadataActor.actor_id).where(
                            col(MetadataActor.metadata_id) == metadata_id, col(MetadataActor.actor_id) == target.id
                        )
                    )
                ).first()
                films.append({"id": metadata_id, "actors": before, "position": link.position, "had": there is not None})
                position = link.position
                await session.delete(link)
                await session.flush()
                if there is None:
                    session.add(MetadataActor(metadata_id=metadata_id, actor_id=target.id, position=position))
                film.actors = after
                session.add(film)
                await note_changes(
                    session, {metadata_id: None}, {metadata_id: {"actors": after}}, {metadata_id: {"actors": before}}
                )
            moved_ids = []
            rows = (await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == plan.holder_id))).all()
            taken = {
                (r.site, r.site_person_id)
                for r in (await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == target.id))).all()
            }
            for row in rows:
                if row.site_person_id not in plan.person_ids:
                    continue
                moved_ids.append({"site": row.site, "pid": row.site_person_id, "name": row.name, "films": row.films})
                if (row.site, row.site_person_id) not in taken:
                    session.add(
                        ActorSiteId(
                            actor_id=target.id,
                            site=row.site,
                            site_person_id=row.site_person_id,
                            name=plan.alias,
                            films=row.films,
                        )
                    )
                await session.delete(row)
            await mark_apart(session, holder.name, target.name)
            session.add(
                ActorCorrection(
                    batch_id=f"{ALIAS_FILMS_KIND}-{plan.holder_id}-{uuid.uuid4().hex[:8]}",
                    actor_id=plan.holder_id,
                    kind=ALIAS_FILMS_KIND,
                    target=plan.alias,
                    old_value={"films": films, "ids": moved_ids},
                    new_value={"actor_id": target.id},
                    reason="; ".join(sorted(set(plan.move.values()))),
                    evidence={"numbers": sorted(plan.numbers[i] for i in plan.move)},
                    applied_by="actor_scrape.alias_reassign",
                )
            )
            note_partner_recheck(session, [plan.holder_id])
            await session.commit()
            return target.id

    @staticmethod
    async def _save_alias_review(session: AsyncSession, plan: AliasPlan) -> None:
        name = ALIAS_REVIEW_PREFIX + plan.alias
        row = (
            await session.exec(
                select(ActorFieldReview).where(
                    col(ActorFieldReview.actor_id) == plan.holder_id, col(ActorFieldReview.field) == name
                )
            )
        ).first()
        now = datetime.now(UTC)
        if not plan.review:
            if row is not None and row.status is ActorFieldReviewStatus.PENDING:
                row.status = ActorFieldReviewStatus.RESOLVED
                row.resolution = NO_LONGER_CONFLICT
                row.resolved_at = row.updated_at = now
                session.add(row)
            return
        if row is not None and row.resolution == "kept":
            return
        row = row or ActorFieldReview(
            actor_id=plan.holder_id,
            field=name,
            kind=ActorFieldReviewKind.CONFLICT,
            status=ActorFieldReviewStatus.PENDING,
        )
        row.status = ActorFieldReviewStatus.PENDING
        row.resolution = None
        row.resolved_at = None
        row.candidates = {plan.alias: sorted(plan.numbers[i] for i in plan.review)}
        row.reason = f"这些片可能不是她的: {'; '.join(sorted(set(plan.review.values())))}. 是她的就点保留"
        row.updated_at = now
        session.add(row)


@lineage_entry("actor_alias_reassign_revert", decided_by="user")
async def revert_alias_films_in_session(session: AsyncSession, row: ActorCorrection, actor: Actor) -> str | None:
    """撤销一次改认; 返回撤不了的原因. 新建出来的那一位留着 (没有片、没有资料的由孤儿清理删掉)."""
    old, new_value = row.old_value, row.new_value
    if not isinstance(old, dict) or not isinstance(new_value, dict) or actor.id is None:
        return "记录不完整"
    target = await session.get(Actor, new_value.get("actor_id"))
    if target is None or target.id is None:
        return "改认到的条目已不在"
    for item in old.get("films", []):
        metadata_id = int(item["id"])
        film = await session.get(Metadata, metadata_id)
        link = (
            await session.exec(
                select(MetadataActor).where(
                    col(MetadataActor.metadata_id) == metadata_id, col(MetadataActor.actor_id) == target.id
                )
            )
        ).first()
        if film is None or link is None:
            continue
        if not item.get("had"):
            await session.delete(link)
            await session.flush()
        there = (
            await session.exec(
                select(MetadataActor.actor_id).where(
                    col(MetadataActor.metadata_id) == metadata_id, col(MetadataActor.actor_id) == actor.id
                )
            )
        ).first()
        if there is None:
            session.add(MetadataActor(metadata_id=metadata_id, actor_id=actor.id, position=item["position"]))
        before = list(film.actors or [])
        after = list(dict.fromkeys(actor.name if n == target.name else n for n in before))
        film.actors = after
        session.add(film)
        await note_changes(
            session, {metadata_id: None}, {metadata_id: {"actors": after}}, {metadata_id: {"actors": before}}
        )
    for item in old.get("ids", []):
        moved = (
            await session.exec(
                select(ActorSiteId).where(
                    col(ActorSiteId.actor_id) == target.id,
                    col(ActorSiteId.site) == item["site"],
                    col(ActorSiteId.site_person_id) == item["pid"],
                )
            )
        ).first()
        if moved is not None:
            await session.delete(moved)
        session.add(
            ActorSiteId(
                actor_id=actor.id,
                site=item["site"],
                site_person_id=item["pid"],
                name=item["name"],
                films=item["films"],
            )
        )
    return None
