"""(fork) 库里已有的片: 只靠别名认错人的改认给同名的另一位 (判定在 ``aggregate/alias_scope.py``), 定不下的进待审, 可撤销."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_identity import fold_number, identity_key
from ...aggregate.alias_scope import Namesake, Verdict, judge
from ...lineage.guard import annotate_cast_films, lineage_entry, note_cast_links, note_changes
from ...utils.name_key import match_key
from ..actor_recheck import note_partner_recheck
from ..alias_films import (
    ALIAS_FILMS_KIND,
    ALIAS_REVIEW_PREFIX,
    DECLINE_PREFIX,
    alias_film,
    alias_reviews,
    kept_together,
    load_holder,
    load_namesake,
    mark_apart,
    review_alias,
)
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ActorSiteId,
    FacetDedupReview,
    FacetDedupStatus,
    FacetKind,
    Metadata,
    MetadataActor,
)
from ..repo_types import FacetChange, FacetRename, MetadataFacetChange
from .actor_field_reviews import NO_LONGER_CONFLICT, ActorFieldReviewsRepoMixin
from .base import acquire_write_lock
from .unresolved import ActorFieldAlreadyResolved

__all__ = [
    "REJECTED_RESOLUTION",
    "AliasPlan",
    "AliasReassignRepoMixin",
    "new_alias_batch",
    "revert_alias_films_in_session",
]

REJECTED_RESOLUTION = "rejected"
"""别名待审的结论「不是她的」(用户点的)."""


def new_alias_batch(actor_id: int) -> str:
    """一次改认的纠正批次号 (按批次还原用)."""
    return f"{ALIAS_FILMS_KIND}-{actor_id}-{uuid.uuid4().hex[:8]}"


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
            await acquire_write_lock(session)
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
            films = await self._linked_films(session, actor)
            plans = [
                await self._plan_pair(session, holder, name, films if holder.id == actor_id else None)
                for holder, name in pairs
            ]
        return [p for p in plans if p is not None]

    @staticmethod
    async def _linked_films(session: AsyncSession, actor: Actor) -> Sequence[Metadata]:
        linked = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == actor.id)
        return (
            await session.exec(select(Metadata).where(col(Metadata.id).in_(linked)).order_by(col(Metadata.id)))
        ).all()

    async def _plan_pair(
        self, session: AsyncSession, holder: Actor, name: str, films: Sequence[Metadata] | None = None
    ) -> AliasPlan | None:
        """``films``: ``holder`` 名下的片, 同一位的几个别名只读一次."""
        assert holder.id is not None
        key = identity_key(name)
        if not key or key == identity_key(holder.name) or await kept_together(session, holder, name):
            return None
        shown = (await session.exec(select(Actor).where(Actor.name == name))).first()
        namesake = await load_namesake(session, shown) if shown is not None else None
        side = await load_holder(session, holder, key)
        if films is None:
            films = await self._linked_films(session, holder)
        history = await alias_reviews(session, holder.id, name)
        films = [meta for meta in films if fold_number(meta.number) not in history.judged]  # 用户看过的片不再动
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
        if history.decided:  # 用户点过「保留」: 新的可疑片问他, 不自动挪
            plan.review.update(plan.move)
            plan.move.clear()
            moved_ids.clear()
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
        aliases: dict[int, list[str]] = {}
        for actor_id, name in rows:
            holder_id = int(actor_id)
            # 只有另有一位叫这个名字、或名下有两个官方编号时才可能动; 先按这两条粗筛, 不逐位读片
            if holder_id in wanted and (name in shown or len(numbered.get(holder_id, ())) > 1):
                aliases.setdefault(holder_id, []).append(name)
        found: set[int] = set()
        async with self._session() as session:
            for holder_id, names in aliases.items():
                holder = await session.get(Actor, holder_id)
                if holder is None:
                    continue
                films = await self._linked_films(session, holder)
                for name in names:
                    plan = await self._plan_pair(session, holder, name, films)
                    if plan is not None and (plan.move or plan.review):
                        found.add(holder_id)
                        break
        return found

    @lineage_entry("actor_alias_reassign")
    async def apply_alias_reassign(
        self, plan: AliasPlan, *, batch_id: str | None = None, rejected_review: int | None = None
    ) -> tuple[int, tuple[int, ...]] | None:
        """照计划挪片、记待审; 返回 ``(改认到的演员 id, 实际挪成的片)`` (没有要挪的为 ``None``). 库里没有叫这个名字的就新建 (提交时自动排资料刮削).

        计划是在写锁外算的: 之后用户确认过「是她的」(或锁了别名、撤销过改认) 的, 什么都不做; 待审里用户结过的案不重开.

        ``rejected_review``: 用户在这条待审上点了「不是她的」(``reject_alias_review``): 结的是这一条, 它已不是待审时什么都不写."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            holder = await session.get(Actor, plan.holder_id)
            if holder is None or holder.name != plan.holder_name:
                return None
            if rejected_review is None:
                if await kept_together(session, holder, plan.alias):
                    return None
                plan = await self._without_judged(session, plan)
                await self._save_alias_review(session, plan)
            else:
                review = await session.get(ActorFieldReview, rejected_review)
                if review is None or review.status is not ActorFieldReviewStatus.PENDING:
                    return None
                review.status = ActorFieldReviewStatus.RESOLVED
                review.resolution = REJECTED_RESOLUTION
                review.resolved_at = review.updated_at = datetime.now(UTC)
                session.add(review)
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
            await note_cast_links(session, plan.move, before=True)  # (fork, Q336)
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
            await note_cast_links(session, plan.move, before=False)  # (fork, Q336)
            moved_ids = []
            rows = (await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == plan.holder_id))).all()
            taken = {
                (r.site, r.site_person_id)
                for r in (await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == target.id))).all()
            }
            for row in rows:
                if row.site_person_id not in plan.person_ids:
                    continue
                had = (row.site, row.site_person_id) in taken
                moved_ids.append(
                    {"site": row.site, "pid": row.site_person_id, "name": row.name, "films": row.films, "had": had}
                )
                if not had:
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
            apart = await mark_apart(session, holder.name, target.name)
            correction = ActorCorrection(
                batch_id=batch_id or new_alias_batch(plan.holder_id),
                actor_id=plan.holder_id,
                kind=ALIAS_FILMS_KIND,
                target=plan.alias,
                old_value={"films": films, "ids": moved_ids, "apart": apart},
                new_value={"actor_id": target.id},
                reason="; ".join(sorted(set(plan.move.values()))),
                evidence={"numbers": sorted(plan.numbers[i] for i in plan.move)},
                applied_by="actor_scrape.alias_reassign" if rejected_review is None else "user",
            )
            session.add(correction)
            await session.flush()
            note = {  # (fork, Q336)
                "renames": {holder.name: target.name},
                "refs": {
                    "actor_id": plan.holder_id,
                    "new_actor_id": target.id,
                    "alias": plan.alias,
                    "old_name": holder.name,
                    "new_name": target.name,
                    "actor_correction_id": correction.id,
                },
            }
            await annotate_cast_films(session, {int(item["id"]): note for item in films})
            note_partner_recheck(session, [plan.holder_id])
            await session.commit()
            return target.id, tuple(item["id"] for item in films)

    @lineage_entry("actor_alias_reassign", decided_by="user")
    async def reject_alias_review(self, review_id: int, batch_id: str) -> tuple[AliasPlan, int] | None:
        """用户判定「不是她的」: 待审里的片照改认的路径挪给展示名是这个别名的那一位 (可按 ``batch_id`` 撤销). 返回 ``(挪了什么, 改认到谁)``.

        不存在返回 ``None``; 已处理抛 ``ActorFieldAlreadyResolved``; 不是别名待审、片已不在她名下抛 ``ValueError``."""
        async with self._session() as session:
            review = await session.get(ActorFieldReview, review_id)
            if review is None:
                return None
            if not review.field.startswith(ALIAS_REVIEW_PREFIX):
                raise ValueError("这条待审不是按别名认的片")
            if review.status is not ActorFieldReviewStatus.PENDING:
                raise ActorFieldAlreadyResolved(review_id)
            holder = await session.get(Actor, review.actor_id)
            if holder is None or holder.id is None:
                return None
            alias = review_alias(review.field)
            key = identity_key(alias)
            side = await load_holder(session, holder, key)
            wanted = set(review.candidates.get(alias, []))
            plan = AliasPlan(holder.id, holder.name, alias)
            person_ids: set[str] = set()
            for meta in await self._linked_films(session, holder):
                if meta.id is None or meta.number not in wanted or holder.name not in (meta.actors or []):
                    continue
                film = alias_film(meta, key)
                if key not in film.names:
                    continue
                plan.move[meta.id] = "用户判定不是她的"
                plan.numbers[meta.id] = meta.number
                person_ids |= film.person_ids - side.person_ids
        if not plan.move:
            raise ValueError("待审里的片已经不在她名下")
        plan = AliasPlan(
            plan.holder_id, plan.holder_name, alias, plan.move, numbers=plan.numbers, person_ids=frozenset(person_ids)
        )
        done = await self.apply_alias_reassign(plan, batch_id=batch_id, rejected_review=review_id)
        if done is None:
            raise ActorFieldAlreadyResolved(review_id)
        target, moved = done
        return replace(plan, move={i: plan.move[i] for i in moved}), target

    async def alias_revert_names(self, batch_id: str) -> FacetChange | None:
        """撤销改认要跟着改回的 NFO 名字 (撤销之前取); 不是改认批次、已撤过返回 ``None``."""
        async with self._session() as session:
            row = (
                await session.exec(
                    select(ActorCorrection).where(
                        col(ActorCorrection.batch_id) == batch_id,
                        col(ActorCorrection.kind) == ALIAS_FILMS_KIND,
                        col(ActorCorrection.reverted_at).is_(None),
                    )
                )
            ).first()
            if row is None or not isinstance(row.old_value, dict) or not isinstance(row.new_value, dict):
                return None
            holder = await session.get(Actor, row.actor_id)
            target = await session.get(Actor, row.new_value.get("actor_id"))
        if holder is None or target is None:
            return None
        return FacetChange(
            renames=[FacetRename(kind=FacetKind.ACTOR, old=target.name, new=holder.name)],
            changes=[
                MetadataFacetChange(metadata_id=int(item["id"]), before=[target.name], after=[holder.name])
                for item in row.old_value.get("films", [])
            ],
        )

    @staticmethod
    async def _without_judged(session: AsyncSession, plan: AliasPlan) -> AliasPlan:
        """计划是在写锁外算的: 之后用户结过案的片拿掉, 其余要挪的改进审核."""
        history = await alias_reviews(session, plan.holder_id, plan.alias)

        def new(films: dict[int, str]) -> dict[int, str]:
            return {i: why for i, why in films.items() if fold_number(plan.numbers[i]) not in history.judged}

        move, review = new(plan.move), new(plan.review)
        if history.decided:
            move, review = {}, {**review, **move}
        return replace(plan, move=move, review=review)

    @staticmethod
    async def _save_alias_review(session: AsyncSession, plan: AliasPlan) -> None:
        history = await alias_reviews(session, plan.holder_id, plan.alias)
        row = history.open
        now = datetime.now(UTC)
        if not plan.review:
            if row is not None and row.status is ActorFieldReviewStatus.PENDING:
                row.status = ActorFieldReviewStatus.RESOLVED
                row.resolution = NO_LONGER_CONFLICT
                row.resolved_at = row.updated_at = now
                session.add(row)
            return
        row = row or ActorFieldReview(
            actor_id=plan.holder_id,
            field=history.next_field,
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
async def revert_alias_films_in_session(
    session: AsyncSession, row: ActorCorrection, actor: Actor
) -> tuple[str | None, list[str]]:
    """撤销一次改认; 返回 ``(整批撤不了的原因, 没放回的番号)``. 新建出来的那一位留着 (没有片、没有资料的由孤儿清理删掉)."""
    old, new_value = row.old_value, row.new_value
    if not isinstance(old, dict) or not isinstance(new_value, dict) or actor.id is None:
        return "记录不完整", []
    target = await session.get(Actor, new_value.get("actor_id"))
    if target is None or target.id is None:
        return "改认到的条目已不在", []
    missed: list[str] = []
    note = {  # (fork, Q336)
        "renames": {target.name: actor.name},
        "refs": {
            "actor_id": target.id,
            "new_actor_id": actor.id,
            "old_name": target.name,
            "new_name": actor.name,
            "actor_correction_id": row.id,
        },
    }
    await annotate_cast_films(session, {int(item["id"]): note for item in old.get("films", [])})
    back_films = [int(item["id"]) for item in old.get("films", [])]
    await note_cast_links(session, back_films, before=True)  # (fork, Q336)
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
        if film is None:
            missed.append(f"影片 {metadata_id} (已删除)")
            continue
        if link is None:
            if actor.name not in (film.actors or []):
                missed.append(film.number)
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
    await note_cast_links(session, back_films, before=False)  # (fork, Q336)
    for item in old.get("ids", []):
        same = [col(ActorSiteId.site) == item["site"], col(ActorSiteId.site_person_id) == item["pid"]]
        # 改认前那一位已经有这个编号的, 她那一行不是改认写的, 留着
        if not item.get("had"):
            moved = (
                await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == target.id, *same))
            ).first()
            if moved is not None:
                await session.delete(moved)
        # 之后的刮削可能又给她记过这个编号: 合并次数, 不插第二行 (唯一约束)
        back = (await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == actor.id, *same))).first()
        if back is not None:
            back.films = min(back.films + item["films"], 9999)
        else:
            back = ActorSiteId(
                actor_id=actor.id,
                site=item["site"],
                site_person_id=item["pid"],
                name=item["name"],
                films=item["films"],
            )
        session.add(back)
    if apart := old.get("apart"):
        marked = await session.get(FacetDedupReview, apart)
        if (
            marked is not None
            and marked.status is FacetDedupStatus.REJECTED
            and marked.reason.startswith(DECLINE_PREFIX)
        ):
            marked.status = FacetDedupStatus.WITHDRAWN
            marked.reason = f"改认已撤销 | {marked.reason}"
            marked.decided_at = datetime.now(UTC)
            session.add(marked)
    # (fork, Q592) 在待审上点「不是她的」挪的 (记的是操作者, 不一定是 "user"): 那条待审退回待处理
    if row.applied_by != "actor_scrape.alias_reassign":
        await _reopen_rejected(session, actor.id, row)
    return None, missed


async def _reopen_rejected(session: AsyncSession, actor_id: int, correction: ActorCorrection) -> None:
    numbers = set((correction.evidence or {}).get("numbers") or [])
    stmt = (
        select(ActorFieldReview)
        .where(
            col(ActorFieldReview.actor_id) == actor_id,
            col(ActorFieldReview.field).startswith(ALIAS_REVIEW_PREFIX),
            col(ActorFieldReview.status) == ActorFieldReviewStatus.RESOLVED,
            col(ActorFieldReview.resolution) == REJECTED_RESOLUTION,
        )
        .order_by(col(ActorFieldReview.resolved_at).desc())
    )
    for review in (await session.exec(stmt)).all():
        if numbers and numbers <= set(review.candidates.get(correction.target, [])):
            review.status = ActorFieldReviewStatus.PENDING
            review.resolution = review.resolved_at = None
            review.updated_at = datetime.now(UTC)
            session.add(review)
            return
