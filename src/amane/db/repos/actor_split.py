"""(fork) 把混了两个人的演员条目拆开 (判定在 ``aggregate/actor_split.py``), 记依据, 可撤销.

拆分记成一条 ``actor_corrections`` (``kind=split``, 挂在原条目上), 撤销走现有的按批次还原; 同时记一条「两人不是同一个」的审核行
(``rejected``), 查重与艺名合并不再把她们并回去.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_basis import basis_key
from ...aggregate.actor_dup import normalize_id
from ...aggregate.actor_identity import fold_number, identity_key
from ...aggregate.actor_site_ids import credit_parts, person_credits
from ...aggregate.actor_split import SplitFilm, SplitPage, SplitPlan, plan_split
from ...enums import ActorField
from ...lineage.guard import lineage_entry, note_changes
from ..actor_lookup import CREATED_ACTORS_KEY
from ..actor_person import locked_fields_of
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ActorIdentityRecord,
    ActorSiteId,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Metadata,
    MetadataActor,
)
from .actor_field_reviews import ActorCorrectionDraft, ActorFieldReviewsRepoMixin
from .base import acquire_write_lock

__all__ = ["SPLIT_KIND", "SPLIT_REVIEW_FIELD", "ActorSplitRepoMixin", "revert_split_in_session"]

SPLIT_KIND = "split"
SPLIT_REVIEW_FIELD = "identity:split"
_SCALARS = ("birthday", "birthplace", "height", "bust", "waist", "hip", "cup", "overview", "tagline")
_SAVED = (*_SCALARS, "image_urls", "raw", "source_urls", "provider_ids", "field_sources")


def _page(site: str, payload: object) -> SplitPage | None:
    if not isinstance(payload, dict):
        return None
    ids = payload.get("provider_ids") or {}
    born = str(payload.get("birthday") or "")
    names = [payload.get("current_name"), *(payload.get("aliases") or [])]
    return SplitPage(
        site=site,
        name=str(payload.get("name") or ""),
        other_names=tuple(n for n in names if isinstance(n, str) and n),
        fanza=normalize_id("fanza", ids.get("fanza")) or "",
        films=frozenset(fold_number(str(n)) for n in payload.get("film_numbers") or []),
        birth_year=int(born[:4]) if born[:4].isdigit() and born[:4] != "0000" else None,
    )


async def _split_films(session: AsyncSession, actor: Actor) -> list[SplitFilm]:
    assert actor.id is not None
    names = {
        actor.name,
        *(await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor.id))).all(),
    }
    mine = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == actor.id)
    films = (await session.exec(select(Metadata).where(col(Metadata.id).in_(mine)).order_by(col(Metadata.id)))).all()
    others = (
        await session.exec(
            select(MetadataActor.metadata_id, Actor.name)
            .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
            .where(col(MetadataActor.metadata_id).in_(mine), col(Actor.id) != actor.id)
        )
    ).all()
    costars: dict[int, set[str]] = {}
    for metadata_id, name in others:
        costars.setdefault(int(metadata_id), set()).add(name)
    out: list[SplitFilm] = []
    for film in films:
        assert film.id is not None
        found = {
            (pid, name)
            for _site, name, pid in person_credits(film.raw)
            if names & set(credit_parts(name)) and credit_parts(name)[0] not in costars.get(film.id, set())
        }
        out.append(
            SplitFilm(
                metadata_id=film.id,
                number=film.number,
                release=str(film.release or "") or None,
                credits=tuple(sorted(found)),
                locked="actors" in (film.locked_fields or []) or "actors" in (film.user_locked_fields or []),
            )
        )
    return out


class ActorSplitRepoMixin(ActorFieldReviewsRepoMixin):
    async def get_film_cast_names(self, metadata_id: int) -> dict[str, set[str]]:
        """一部片挂着的演员: 展示名 -> 别名."""
        async with self._session() as session:
            linked = select(MetadataActor.actor_id).where(col(MetadataActor.metadata_id) == metadata_id)
            people = (await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(linked)))).all()
            rows = (
                await session.exec(
                    select(ActorAlias.actor_id, ActorAlias.name).where(col(ActorAlias.actor_id).in_(linked))
                )
            ).all()
        aliases: dict[int, set[str]] = {}
        for actor_id, name in rows:
            aliases.setdefault(int(actor_id), set()).add(name)
        return {name: aliases.get(int(actor_id or 0), set()) for actor_id, name in people}

    async def provider_id_evidence(self, actor_id: int, key: str, norm: str) -> int:
        """给出这个外部编号的页面, 对这位演员的作品证据有多少 (重合部数; 核对通过但没有番号的算 1)."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return 0
            rows = (
                await session.exec(
                    select(ActorIdentityRecord).where(
                        col(ActorIdentityRecord.actor_id) == actor_id, col(ActorIdentityRecord.status) == "accepted"
                    )
                )
            ).all()
            total = 0
            for row in rows:
                page = (actor.raw or {}).get(row.site)
                ids = page.get("provider_ids") if isinstance(page, dict) else None
                if isinstance(ids, dict) and normalize_id(key, ids.get(key)) == norm:
                    total += row.common_films or int(row.evidence == "confirmed")
            return total

    async def drop_provider_id(self, actor_id: int, key: str, norm: str, *, taken_by: int) -> None:
        """这个编号归别人了 (或两边都没证据): 从这位演员身上撤掉, 记纠正行可还原."""
        actor = await self.get_actor_row(actor_id)
        value = (actor.provider_ids or {}).get(key) if actor is not None else None
        if value is None or normalize_id(key, value) != norm:
            return
        await self.apply_actor_corrections(
            f"shared-id-{actor_id}-{uuid.uuid4().hex[:8]}",
            [
                ActorCorrectionDraft(
                    kind="provider_id",
                    actor_id=actor_id,
                    target=key,
                    new_value=None,
                    reason="同一个外部编号只能属于一位",
                    evidence={"value": value, "taken_by": taken_by},
                )
            ],
            applied_by="actor_scrape.shared_id",
        )

    async def get_actor_row(self, actor_id: int) -> Actor | None:
        async with self._session() as session:
            return await session.get(Actor, actor_id)

    async def plan_actor_split(self, actor_id: int) -> SplitPlan:
        """只读; 撤销过拆分的条目不再拆."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None or ActorField.ALIASES in locked_fields_of(actor):
                return SplitPlan("none", "演员不存在或别名已锁")
            undone = (
                await session.exec(
                    select(ActorCorrection.id).where(
                        col(ActorCorrection.actor_id) == actor_id,
                        col(ActorCorrection.kind) == SPLIT_KIND,
                        col(ActorCorrection.reverted_at).is_not(None),
                    )
                )
            ).first()
            if undone is not None:
                return SplitPlan("none", "用户撤销过拆分")
            films = await _split_films(session, actor)
            if len({pid for f in films for pid, _ in f.credits}) < 2:
                return SplitPlan("none", "名下署名只有一个官方编号")
            pages = [p for site, raw in (actor.raw or {}).items() if (p := _page(site, raw)) is not None]
            taken = (await session.exec(select(Actor.name).where(col(Actor.id) != actor_id))).all()
            return plan_split(actor.name, films, pages, taken_names=taken)

    @lineage_entry("actor_split")
    async def split_actor(self, actor_id: int, plan: SplitPlan, *, applied_by: str = "actor_split") -> int | None:
        """照计划拆; 返回新条目 id (计划过时、展示名已被占用时返回 ``None``, 什么都不写)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if plan.action != "split" or actor is None:
                return None
            if (await session.exec(select(Actor.id).where(Actor.name == plan.new_name))).first() is not None:
                return None
            aliases = (
                await session.exec(
                    select(ActorAlias).where(col(ActorAlias.actor_id) == actor_id).order_by(col(ActorAlias.position))
                )
            ).all()
            saved = {key: getattr(actor, key) for key in _SAVED}
            saved_aliases = [(a.name, a.position) for a in aliases]
            moved_raw = {s: v for s, v in (actor.raw or {}).items() if s in plan.move_sites}
            urls = {s: v for s, v in (actor.source_urls or {}).items() if s in plan.move_sites}
            new = Actor(name=plan.new_name, gender=actor.gender, raw=moved_raw, source_urls=urls)
            session.add(new)
            await session.flush()
            assert new.id is not None
            if moved_raw:  # 带着快照过去的, 调用方当场离线重核, 不排联网刮削
                session.info.get(CREATED_ACTORS_KEY, set()).discard(new.id)

            old_names = {actor.name, *(a.name for a in aliases)}
            films: list[dict[str, Any]] = []
            for metadata_id in plan.move_films:
                film = await session.get(Metadata, metadata_id)
                link = (
                    await session.exec(
                        select(MetadataActor).where(
                            col(MetadataActor.metadata_id) == metadata_id, col(MetadataActor.actor_id) == actor_id
                        )
                    )
                ).first()
                if film is None or link is None:
                    continue
                before = list(film.actors or [])
                after = list(dict.fromkeys(new.name if n in old_names else n for n in before))
                films.append({"id": metadata_id, "actors": before, "position": link.position})
                position = link.position
                await session.delete(link)
                await session.flush()
                session.add(MetadataActor(metadata_id=metadata_id, actor_id=new.id, position=position))
                film.actors = after
                session.add(film)
                await note_changes(
                    session, {metadata_id: None}, {metadata_id: {"actors": after}}, {metadata_id: {"actors": before}}
                )

            new_aliases: list[str] = []
            for row in aliases:
                if identity_key(row.name) in plan.move_names:
                    if identity_key(row.name) != identity_key(new.name):
                        new_aliases.append(row.name)
                    await session.delete(row)
            # 分出去那一位署名用过原名: 记进别名, 以后按编号和括号写法认她
            new_aliases.append(actor.name)
            for position, name in enumerate(dict.fromkeys(new_aliases)):
                session.add(ActorAlias(actor_id=new.id, name=name, position=position))

            # 原条目里出自分走页面的值撤掉, 之后用剩下的快照重算
            kept_raw = {s: v for s, v in (actor.raw or {}).items() if s not in plan.move_sites}
            sources = dict(actor.field_sources or {})
            for key in (*_SCALARS, "image_urls"):
                if sources.get(key) in plan.move_sites and ActorField(key) not in locked_fields_of(actor):
                    setattr(actor, key, [] if key == "image_urls" else None)
                    sources.pop(key, None)
                    sources.pop(basis_key(key), None)
            ids = dict(actor.provider_ids or {})
            new_ids: dict[str, str] = {}
            for key, value in list(ids.items()):
                norm = normalize_id(key, value)
                given = {
                    s
                    for s, v in (actor.raw or {}).items()
                    if isinstance(v, dict) and normalize_id(key, (v.get("provider_ids") or {}).get(key)) == norm
                }
                if given and given <= set(plan.move_sites):
                    new_ids[key] = ids.pop(key)
            if normalize_id("fanza", ids.get("fanza")) == plan.move_id:
                ids.pop("fanza")
            new_ids["fanza"] = plan.move_id
            actor.raw = kept_raw
            actor.source_urls = {s: v for s, v in (actor.source_urls or {}).items() if s not in plan.move_sites}
            actor.provider_ids = ids
            actor.field_sources = sources
            actor.updated_at = datetime.now(UTC)
            new.provider_ids = new_ids
            session.add(actor)
            session.add(new)
            await session.exec(
                sqla_delete(ActorIdentityRecord).where(
                    col(ActorIdentityRecord.actor_id) == actor_id,
                    col(ActorIdentityRecord.site).in_(list(plan.move_sites)),
                )
            )

            id_rows = (await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == actor_id))).all()
            moved_ids = []
            for row in id_rows:
                if row.site_person_id == plan.move_id:
                    moved_ids.append(
                        {"site": row.site, "pid": row.site_person_id, "name": row.name, "films": row.films}
                    )
                    await session.delete(row)
            for row in moved_ids or [{"site": "r18dev", "pid": plan.move_id, "name": new.name, "films": len(films)}]:
                session.add(
                    ActorSiteId(
                        actor_id=new.id,
                        site=str(row["site"]),
                        site_person_id=str(row["pid"]),
                        name=str(row["name"]),
                        films=row["films"],
                    )
                )

            review = FacetDedupReview(
                kind=FacetKind.ACTOR,
                names=[actor.name, new.name],
                suggested_canonical=None,
                reason=f"名下混了两个人, 已按官方编号拆开 ({plan.keep_id} / {plan.move_id}): {plan.reason}",
                source=FacetDedupSource.SITE_ID,
                status=FacetDedupStatus.REJECTED,
                decided_at=datetime.now(UTC),
            )
            session.add(review)
            await session.flush()
            session.add(
                ActorCorrection(
                    batch_id=f"split-{actor_id}-{uuid.uuid4().hex[:8]}",
                    actor_id=actor_id,
                    kind=SPLIT_KIND,
                    target=new.name,
                    old_value={"actor": saved, "aliases": saved_aliases, "films": films, "ids": moved_ids},
                    new_value={"actor_id": new.id, "person_id": plan.move_id},
                    reason=plan.reason,
                    evidence={**plan.evidence, "review_id": review.id, "sites": list(plan.move_sites)},
                    applied_by=applied_by,
                )
            )
            await session.commit()
            return new.id

    async def save_actor_split_review(self, actor_id: int, plan: SplitPlan) -> None:
        """拆不了但像两个人: 记一行演员待审 (不开的话重刮会清掉, 每次刮削后重记)."""
        ids = plan.evidence.get("ids")
        candidates = {str(k): [str(n) for n in v] for k, v in ids.items()} if isinstance(ids, dict) else {}
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (
                await session.exec(
                    select(ActorFieldReview).where(
                        col(ActorFieldReview.actor_id) == actor_id, col(ActorFieldReview.field) == SPLIT_REVIEW_FIELD
                    )
                )
            ).first()
            if row is not None and row.status is ActorFieldReviewStatus.RESOLVED:
                return
            row = row or ActorFieldReview(
                actor_id=actor_id,
                field=SPLIT_REVIEW_FIELD,
                kind=ActorFieldReviewKind.UNVERIFIED,
                status=ActorFieldReviewStatus.PENDING,
            )
            row.candidates = candidates
            row.reason = f"名下有两个以上官方女优编号, 可能混了两个人, 不自动拆: {plan.reason}"
            row.updated_at = datetime.now(UTC)
            session.add(row)
            await session.commit()


@lineage_entry("actor_split_revert", decided_by="user")
async def revert_split_in_session(session: AsyncSession, row: ActorCorrection, actor: Actor) -> str | None:
    """撤销一次拆分; 返回撤不了的原因."""
    old, new_value = row.old_value, row.new_value
    if not isinstance(old, dict) or not isinstance(new_value, dict) or actor.id is None:
        return "记录不完整"
    new = await session.get(Actor, new_value.get("actor_id"))
    if new is None or new.id is None:
        return "分出去的条目已不在"
    links = (await session.exec(select(MetadataActor).where(col(MetadataActor.actor_id) == new.id))).all()
    before = {int(f["id"]): f for f in old.get("films", [])}
    for link in links:
        metadata_id = int(link.metadata_id)
        film = await session.get(Metadata, metadata_id)
        await session.delete(link)
        await session.flush()
        kept = (
            await session.exec(
                select(MetadataActor.metadata_id).where(
                    col(MetadataActor.metadata_id) == metadata_id, col(MetadataActor.actor_id) == actor.id
                )
            )
        ).first()
        if kept is None:
            session.add(MetadataActor(metadata_id=metadata_id, actor_id=actor.id, position=link.position))
        if film is not None:
            film.actors = (
                before[metadata_id]["actors"]
                if metadata_id in before
                else list(dict.fromkeys(actor.name if n == new.name else n for n in film.actors or []))
            )
            session.add(film)
    for key, value in (old.get("actor") or {}).items():
        setattr(actor, key, value)
    session.add(actor)
    await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id) == actor.id))
    await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id) == new.id))
    await session.flush()
    for name, position in old.get("aliases", []):
        session.add(ActorAlias(actor_id=actor.id, name=name, position=position))
    for item in old.get("ids", []):
        session.add(
            ActorSiteId(
                actor_id=actor.id, site=item["site"], site_person_id=item["pid"], name=item["name"], films=item["films"]
            )
        )
    if (review_id := (row.evidence or {}).get("review_id")) is not None:
        await session.exec(sqla_delete(FacetDedupReview).where(col(FacetDedupReview.id) == review_id))
    await session.delete(new)
    await session.flush()
    return None
