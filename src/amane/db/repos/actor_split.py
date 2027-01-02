"""(fork) 把混了两个人的演员条目拆开 (判定在 ``aggregate/actor_split.py``), 记依据, 可撤销.

拆分记成一条 ``actor_corrections`` (``kind=split``, 挂在原条目上), 撤销走现有的按批次还原; 同时记一条「两人不是同一个」的审核行
(``rejected``), 查重与艺名合并不再把她们并回去.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete as sqla_delete
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor import PROFILE_FIELDS  # (fork)
from ...aggregate.actor_basis import basis_key
from ...aggregate.actor_dup import normalize_id
from ...aggregate.actor_id_vote import stored_form
from ...aggregate.actor_identity import fold_number, identity_key, source_group
from ...aggregate.actor_merge import NON_INDEPENDENT_SITES
from ...aggregate.actor_site_ids import credit_parts, person_credits
from ...aggregate.actor_split import SplitFilm, SplitPage, SplitPlan, page_mark, plan_split
from ...aggregate.stale import current_sources
from ...enums import ActorField
from ...lineage.guard import annotate_cast_films, lineage_entry, note_cast_links, note_changes
from ..actor_film_index import actor_film_index
from ..actor_lookup import CREATED_ACTORS_KEY, resolve_actor_by_name
from ..actor_person import locked_fields_of
from ..alias_films import ALIAS_FILMS_KIND, ALIAS_REVIEW_PREFIX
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
from ..raw_archive import archive_raw_changes
from ..removal_log import record_entity
from ..repo_types import FacetChange, FacetRename, MetadataFacetChange
from .actor_field_reviews import (
    NO_LONGER_CONFLICT,
    SPLIT_REVIEW_FIELD,
    ActorCorrectionDraft,
    ActorFieldReviewsRepoMixin,
    reopen_review,
)
from .actor_unmerge import UNMERGE_KIND
from .base import acquire_write_lock

__all__ = ["SPLIT_KIND", "SPLIT_REVIEW_FIELD", "ActorSplitRepoMixin", "revert_split_in_session"]

SPLIT_KIND = "split"
_SAVED = (*PROFILE_FIELDS, "image_urls", "raw", "source_urls", "provider_ids", "field_sources")


def _page(site: str, payload: object, *, adopted: bool = True) -> SplitPage | None:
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
        adopted=adopted,
    )


def _written(raw: dict[str, Any] | None) -> tuple[tuple[str, str], ...]:
    """网上各来源 (``NON_INDEPENDENT_SITES`` 不算) 写着的 ``(来源组, 名字比对键)``."""
    found: set[tuple[str, str]] = set()
    for site, snapshot in current_sources(raw).items():
        base = site.split(":", 1)[0]
        actors = snapshot.get("actors") if isinstance(snapshot, dict) else None
        if base in NON_INDEPENDENT_SITES or not isinstance(actors, list):
            continue
        group = source_group(base.removesuffix("_film"))
        for item in actors:
            if isinstance(item, dict) and isinstance(name := item.get("name"), str):
                found.update((group, k) for part in credit_parts(name) if (k := identity_key(part)))
    return tuple(sorted(found))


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
    # (fork) 按别名认、还在待审的片 (是不是她的没定): 不计编号、不参与分片, 免得连人带编号拆走
    doubted: set[str] = set()
    for candidates in (
        await session.exec(
            select(ActorFieldReview.candidates).where(
                col(ActorFieldReview.actor_id) == actor.id,
                col(ActorFieldReview.field).startswith(ALIAS_REVIEW_PREFIX),
                col(ActorFieldReview.status) == ActorFieldReviewStatus.PENDING,
            )
        )
    ).all():
        doubted.update(fold_number(n) for numbers in candidates.values() for n in numbers)
    out: list[SplitFilm] = []
    for film in films:
        assert film.id is not None
        if fold_number(film.number) in doubted:
            continue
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
                written=() if found else _written(film.raw),
            )
        )
    return out


async def _mixed_marks(session: AsyncSession, actor_id: int) -> list[dict[str, Any]]:
    rows = (
        await session.exec(
            select(ActorCorrection).where(
                col(ActorCorrection.kind).in_([SPLIT_KIND, UNMERGE_KIND]), col(ActorCorrection.reverted_at).is_(None)
            )
        )
    ).all()
    return [
        mark
        for r in rows
        if r.actor_id == actor_id
        or (r.kind == SPLIT_KIND and isinstance(r.new_value, dict) and r.new_value.get("actor_id") == actor_id)
        for mark in (r.evidence or {}).get("mixed_pages", [])
    ]


async def _substituted_seats(session: AsyncSession, metadata_id: int | None) -> dict[str, frozenset[str]]:
    """(fork, Q334) 身份核对认定某站的资料页混着两个人 (记录的 ``two_people``: 页在甲名下、页面主名是乙的) 时, 那个站在片页上
    会拿乙顶甲的位置: 本片该站只写乙、没写甲, 别的独立来源写着甲 → 乙的名字不能只凭这个站认 (别的站也写乙时照常认)."""
    metadata = None if metadata_id is None else await session.get(Metadata, metadata_id)
    if metadata is None:
        return {}
    written: dict[str, set[str]] = {}
    spelled: set[str] = set()
    for key, snap in current_sources(metadata.raw).items():
        site = key.split(":", 1)[0]
        if site in NON_INDEPENDENT_SITES or not isinstance(snap, dict):
            continue
        for actor in snap.get("actors") or ():
            name = actor.get("name") if isinstance(actor, dict) else actor
            if isinstance(name, str) and name and (found := identity_key(credit_parts(name)[0])):
                written.setdefault(site, set()).add(found)
                spelled.update(part for part in credit_parts(name) if part)
                spelled.add(found)
    if not written:
        return {}

    async def keys(actor_id: int, name: str) -> set[str]:
        aliases = await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))
        return {k for n in (name, *aliases.all()) if (k := identity_key(n))}

    # 被顶掉的那一位要么挂在本片上, 要么别的站署着她: 只查这几位的身份记录, 不扫整张表
    names = sorted(spelled)
    people: set[int] = set()
    for query in (
        select(col(MetadataActor.actor_id)).where(col(MetadataActor.metadata_id) == metadata_id),
        select(col(Actor.id)).where(col(Actor.name).in_(names)),
        select(col(ActorAlias.actor_id)).where(col(ActorAlias.name).in_(names)),
    ):
        people.update(int(i) for i in (await session.exec(query)).all() if i is not None)
    stmt = (
        select(ActorIdentityRecord, Actor)
        .join(Actor, col(Actor.id) == col(ActorIdentityRecord.actor_id))
        .where(
            col(ActorIdentityRecord.actor_id).in_(people),
            col(ActorIdentityRecord.site).in_(sorted(written)),
            col(ActorIdentityRecord.detail).like("%two_people%"),
        )
    )
    out: dict[str, frozenset[str]] = {}
    for record, actor in (await session.exec(stmt)).all():
        other_name = (record.detail or {}).get("two_people")
        other = (await session.exec(select(Actor).where(col(Actor.name) == other_name))).first()
        if other is None or other.id is None:
            continue
        hers = await keys(record.actor_id, actor.name)
        theirs = await keys(other.id, other.name) - hers
        here = written[record.site]
        if here & hers or not any(names & hers for site, names in written.items() if site != record.site):
            continue
        for key in here & theirs:
            out[key] = out.get(key, frozenset()) | {record.site}
    return out


def _revert_change(old: str, new: str, metadata_ids: Collection[int]) -> FacetChange:
    return FacetChange(
        renames=[FacetRename(kind=FacetKind.ACTOR, old=old, new=new)],
        changes=[MetadataFacetChange(metadata_id=i, before=[old], after=[new]) for i in metadata_ids],
    )


def new_split_batch(actor_id: int) -> str:
    """一次拆分的纠正批次号 (按批次还原用)."""
    return f"split-{actor_id}-{uuid.uuid4().hex[:8]}"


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

    async def films_listed_by_many(self, numbers: Collection[str], *, actors: int) -> set[str]:
        """``numbers`` (折叠番号) 里被至少 ``actors`` 位演员的资料页作品表列着的 (合集)."""
        found: set[str] = set()
        async with self._session() as session:
            index = actor_film_index(session)
            for number in {fold_number(n) for n in numbers}:
                owners = {
                    i for i, _, written in await index.listings(session, number) if fold_number(written) == number
                }
                if len(owners) >= actors:
                    found.add(number)
        return found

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
        if (key, norm) in (await self.restored_actor_values(actor_id)).provider_ids:  # 手填 / 用户还原过的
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

    async def actors_with_two_official_ids(self, actor_ids: Collection[int]) -> set[int]:
        """``actor_ids`` 里名下影片署名带着两个以上官方女优编号的 (与 ``plan_actor_split`` 同一口径)."""
        found: set[int] = set()
        async with self._session() as session:
            # (fork) 记录的署名编号只有一个的不可能有两个, 不用读她的全部影片; 一个都没记的照旧逐片看
            single = set(
                (
                    await session.exec(
                        select(ActorSiteId.actor_id)
                        .group_by(col(ActorSiteId.actor_id))
                        .having(func.count(col(ActorSiteId.site_person_id).distinct()) == 1)
                    )
                ).all()
            )
            for actor_id in (i for i in actor_ids if i not in single):
                actor = await session.get(Actor, actor_id)
                if actor is not None and len({p for f in await _split_films(session, actor) for p, _ in f.credits}) > 1:
                    found.add(actor_id)
        return found

    async def split_partner_ids(self, actor_id: int) -> set[int]:
        """和这位分开的另一方: 同一次拆分, 或撤回合并建回的 (都没撤销)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ActorCorrection).where(
                        col(ActorCorrection.kind).in_([SPLIT_KIND, UNMERGE_KIND]),
                        col(ActorCorrection.reverted_at).is_(None),
                    )
                )
            ).all()
        pairs = [(r.actor_id, int(r.new_value["actor_id"])) for r in rows if isinstance(r.new_value, dict)]
        return {b for a, b in pairs if a == actor_id} | {a for a, b in pairs if b == actor_id}

    async def films_of_split_actors(self) -> set[int]:
        """拆分过 (没撤销) 的两位名下的影片: 署名要按现在的演员条目重算."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ActorCorrection).where(
                        col(ActorCorrection.kind) == SPLIT_KIND, col(ActorCorrection.reverted_at).is_(None)
                    )
                )
            ).all()
            people = {r.actor_id for r in rows}
            people |= {int(r.new_value["actor_id"]) for r in rows if isinstance(r.new_value, dict)}
            stmt = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id).in_(sorted(people)))
            return {int(i) for i in (await session.exec(stmt)).all()}

    async def mixed_actor_pages(self, actor_id: int) -> list[dict[str, Any]]:
        """拆分时认定混了两个人的资料页 (``page_mark``): 拆开的两位都不再采用; 撤销拆分后失效.
        撤回合并时撤下的对方资料页 (``actor_unmerge``) 同样不再采用."""
        async with self._session() as session:
            return await _mixed_marks(session, actor_id)

    async def get_blocked_mixed_credits(self, metadata_id: int | None) -> dict[str, frozenset[str]]:
        """这部片上不能只凭混页署名来认的名字: 身份比对键 → 混页所在的站. 只列两种: 库里没有这个名字的演员 (不凭它新建);
        片上已挂着那次拆分的某一位, 而这个名字指向没挂在片上的人 (不凭它添人)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ActorCorrection).where(
                        col(ActorCorrection.kind).in_([SPLIT_KIND, UNMERGE_KIND]),
                        col(ActorCorrection.reverted_at).is_(None),
                    )
                )
            ).all()
            marked = [r for r in rows if (r.evidence or {}).get("mixed_pages")]
            substituted = await _substituted_seats(session, metadata_id)  # (fork, Q334)
            if not marked:
                return substituted
            linked: set[int] = set()
            if metadata_id is not None:
                stmt = select(MetadataActor.actor_id).where(col(MetadataActor.metadata_id) == metadata_id)
                linked = set((await session.exec(stmt)).all())
            out: dict[str, frozenset[str]] = dict(substituted)
            for row in marked:
                new = row.new_value.get("actor_id") if isinstance(row.new_value, dict) else None
                on_a_half = row.kind == SPLIT_KIND and bool(linked & {row.actor_id, new})
                for mark in (row.evidence or {}).get("mixed_pages", []):
                    key, site = str(mark.get("name") or ""), str(mark.get("site") or "")
                    if not key or not site or key.startswith("~"):  # 纯罗马字的键反查不了演员, 不挡
                        continue
                    found = await resolve_actor_by_name(session, key, by_key=True, create=False)
                    if found is None or (on_a_half and found.id not in linked):
                        out[key] = out.get(key, frozenset()) | {site}
            return out

    async def substituted_seat_films(self) -> set[int]:
        """(fork, Q334) 挂着「被顶替进来的那一位」、且片页确实顶了位置的片. 只看认定混页的记录名下那些片, 不扫全库."""
        async with self._session() as session:
            stmt = select(ActorIdentityRecord).where(col(ActorIdentityRecord.detail).like("%two_people%"))
            names = {str(x) for r in (await session.exec(stmt)).all() if (x := (r.detail or {}).get("two_people"))}
            linked = (
                select(MetadataActor.metadata_id)
                .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
                .where(col(Actor.name).in_(sorted(names)))
            )
            return {i for i in (await session.exec(linked)).all() if await _substituted_seats(session, i)}

    async def get_split_pairs(self, metadata_id: int | None) -> list[tuple[frozenset[str], frozenset[str]]]:
        """这部片挂着其中一位的拆分 (没撤销的): (原条目, 新条目) 各自名字与别名的身份比对键."""
        if metadata_id is None:
            return []
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(ActorCorrection).where(
                        col(ActorCorrection.kind) == SPLIT_KIND, col(ActorCorrection.reverted_at).is_(None)
                    )
                )
            ).all()
            if not rows:
                return []
            stmt = select(MetadataActor.actor_id).where(col(MetadataActor.metadata_id) == metadata_id)
            linked = set((await session.exec(stmt)).all())

            async def keys(actor_id: int) -> frozenset[str]:
                actor = await session.get(Actor, actor_id)
                if actor is None:
                    return frozenset()
                aliases = await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))
                return frozenset(k for n in (actor.name, *aliases.all()) if (k := identity_key(n)))

            out: list[tuple[frozenset[str], frozenset[str]]] = []
            for row in rows:
                new = row.new_value.get("actor_id") if isinstance(row.new_value, dict) else None
                if new is not None and linked & {row.actor_id, new}:
                    old, moved = await keys(row.actor_id), await keys(int(new))
                    out.append((old - moved, moved - old))  # 两位都有的写法 (多为罗马字键) 认不出是谁
            return out

    async def get_actor_row(self, actor_id: int) -> Actor | None:
        async with self._session() as session:
            return await session.get(Actor, actor_id)

    async def plan_actor_split(self, actor_id: int, *, forced: bool = False) -> SplitPlan:
        """只读; 撤销过拆分、或用户说过就是一个人的条目不再拆. ``forced``: 用户点了「拆开」, 不要求独立证据."""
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
            if undone is not None and not forced:
                return SplitPlan("none", "用户撤销过拆分")
            kept = (
                await session.exec(
                    select(ActorFieldReview.id).where(
                        col(ActorFieldReview.actor_id) == actor_id,
                        col(ActorFieldReview.field) == SPLIT_REVIEW_FIELD,
                        col(ActorFieldReview.resolution) == "kept",
                    )
                )
            ).first()
            if kept is not None and not forced:
                return SplitPlan("none", "用户确认就是一个人")
            films = await _split_films(session, actor)
            if len({pid for f in films for pid, _ in f.credits}) < 2:
                return SplitPlan("none", "名下署名只有一个官方编号")
            unused = set(
                (
                    await session.exec(
                        select(ActorIdentityRecord.site).where(
                            col(ActorIdentityRecord.actor_id) == actor_id,
                            col(ActorIdentityRecord.status) != "accepted",
                        )
                    )
                ).all()
            )
            pages = [
                p
                for site, raw in (actor.raw or {}).items()
                if (p := _page(site, raw, adopted=site not in unused)) is not None
            ]
            taken = (await session.exec(select(Actor.name).where(col(Actor.id) != actor_id))).all()
            return plan_split(actor.name, films, pages, taken_names=taken, forced=forced)

    @lineage_entry("actor_split")
    async def split_actor(
        self, actor_id: int, plan: SplitPlan, *, applied_by: str = "actor_split", batch_id: str | None = None
    ) -> int | None:
        """照计划拆; 返回新条目 id (计划过时、展示名已被占用时返回 ``None``, 什么都不写).

        ``batch_id``: 调用方要拿着批次号撤销时用 ``new_split_batch`` 先取好传进来."""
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
            await note_cast_links(session, plan.move_films, before=True)  # (fork, Q336)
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
            await note_cast_links(session, plan.move_films, before=False)  # (fork, Q336)

            new_aliases: list[str] = []
            for row in aliases:
                key = identity_key(row.name)
                if key in plan.move_names or key in plan.drop_names:
                    # 只有混页给过的 (drop_names) 两边都不记; 其余跟着分出去那一位
                    if key in plan.move_names and key != identity_key(new.name):
                        new_aliases.append(row.name)
                    await session.delete(row)
            # 分出去那一位署名用过原名才记进别名, 以后按编号和括号写法认她
            if plan.move_used_shown:
                new_aliases.append(actor.name)
            for position, name in enumerate(dict.fromkeys(new_aliases)):
                session.add(ActorAlias(actor_id=new.id, name=name, position=position))

            # 原条目里出自分走页面与混页的值撤掉, 之后用剩下的快照重算
            gone = {*plan.move_sites, *plan.drop_sites}
            kept_raw = {s: v for s, v in (actor.raw or {}).items() if s not in gone}
            sources = dict(actor.field_sources or {})
            for key in (*PROFILE_FIELDS, "image_urls"):
                if sources.get(key) in gone and ActorField(key) not in locked_fields_of(actor):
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
                if given and given <= gone:
                    value = ids.pop(key)
                    if given & set(plan.move_sites):
                        new_ids[key] = value
            if normalize_id("fanza", ids.get("fanza")) == plan.move_id:
                ids.pop("fanza")
            new_ids["fanza"] = plan.move_id
            new_ids = {key: stored_form(key, value) for key, value in new_ids.items()}
            had = set(saved["provider_ids"] or {})
            removed_ids = sorted((new_ids.keys() | (had - ids.keys())) & had)
            actor.raw = kept_raw
            actor.source_urls = {s: v for s, v in (actor.source_urls or {}).items() if s not in gone}
            actor.provider_ids = ids
            actor.field_sources = sources
            actor.updated_at = datetime.now(UTC)
            new.provider_ids = new_ids
            session.add(actor)
            session.add(new)
            await session.exec(
                sqla_delete(ActorIdentityRecord).where(
                    col(ActorIdentityRecord.actor_id) == actor_id,
                    col(ActorIdentityRecord.site).in_(sorted(gone)),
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
            correction = ActorCorrection(
                batch_id=batch_id or new_split_batch(actor_id),
                actor_id=actor_id,
                kind=SPLIT_KIND,
                target=new.name,
                old_value={
                    "actor": saved,
                    "aliases": saved_aliases,
                    "films": films,
                    "ids": moved_ids,
                    "removed_ids": removed_ids,
                },
                new_value={"actor_id": new.id, "person_id": plan.move_id},
                reason=plan.reason,
                evidence={
                    **plan.evidence,
                    "review_id": review.id,
                    "sites": sorted(gone),  # 撤销时按这些站放回
                    "mixed_pages": [
                        page_mark(s, v)
                        for s, v in (saved["raw"] or {}).items()
                        if s in plan.drop_sites and isinstance(v, dict)
                    ],
                },
                applied_by=applied_by,
            )
            session.add(correction)
            await session.flush()
            note = {  # (fork, Q336)
                "renames": dict.fromkeys(old_names - {new.name}, new.name),
                "refs": {
                    "actor_id": actor_id,
                    "new_actor_id": new.id,
                    "old_name": actor.name,
                    "new_name": new.name,
                    "split_plan": {"keep_id": plan.keep_id, "move_id": plan.move_id},
                    "actor_correction_id": correction.id,
                },
            }
            await annotate_cast_films(session, {int(item["id"]): note for item in films})
            await session.commit()
            return new.id

    async def split_revert_names(self, batch_id: str) -> FacetChange | None:
        """撤销这一批拆分时 NFO 里的名字要怎么改回; 须在撤销之前取 (撤完新条目就没了). 不是拆分批次返回 ``None``."""
        async with self._session() as session:
            row = (
                await session.exec(
                    select(ActorCorrection).where(
                        col(ActorCorrection.batch_id) == batch_id,
                        col(ActorCorrection.kind).in_([SPLIT_KIND, ALIAS_FILMS_KIND]),  # (fork)
                        col(ActorCorrection.reverted_at).is_(None),
                    )
                )
            ).first()
            if row is None or not isinstance(row.new_value, dict):
                return None
            actor = await session.get(Actor, row.actor_id)
            new = await session.get(Actor, row.new_value.get("actor_id"))
            if actor is None or new is None:
                return None
            if row.kind == ALIAS_FILMS_KIND:  # 只改回挪过的那几部, 那一位别的片不动
                moved = [int(item["id"]) for item in (row.old_value or {}).get("films", [])]
                return _revert_change(new.name, actor.name, moved)
            films = await session.exec(select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == new.id))
            return _revert_change(new.name, actor.name, [int(i) for i in films.all()])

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
                if row.resolution != NO_LONGER_CONFLICT:
                    return
                row.status = ActorFieldReviewStatus.PENDING  # 程序结过、现在又像两个人: 重开
                row.resolution = None
                row.resolved_at = None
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

    async def close_actor_split_review(self, actor_id: int, why: str) -> None:
        """拆开了、或按规则认定是同一人: 还挂着的待审行由程序结案 (写重审日志, 可撤销; 撤销过的不再结)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (
                await session.exec(
                    select(ActorFieldReview).where(
                        col(ActorFieldReview.actor_id) == actor_id,
                        col(ActorFieldReview.field) == SPLIT_REVIEW_FIELD,
                        col(ActorFieldReview.status) == ActorFieldReviewStatus.PENDING,
                    )
                )
            ).first()
            if row is None:
                return
            await self._close_gone(session, row, why=why)
            await session.commit()


def _restore_values(actor: Actor, old: dict[str, Any], sites: set[str], new: Actor) -> list[str]:
    """撤销拆分时原条目的资料: 只放回拆分自己撤掉的; 拆分之后改过、锁住的不动. 返回没放回的项."""
    saved = old.get("actor") or {}
    locked = locked_fields_of(actor)
    kept: list[str] = []
    old_sources = saved.get("field_sources") or {}
    sources = dict(actor.field_sources or {})
    for key in (*PROFILE_FIELDS, "image_urls"):
        if old_sources.get(key) not in sites or saved.get(key) in (None, "", []):
            continue
        if ActorField(key) in locked or getattr(actor, key) not in (None, "", []):
            if getattr(actor, key) != saved.get(key):
                kept.append(key)
            continue
        setattr(actor, key, saved[key])
        for name in (key, basis_key(key)):
            if name in old_sources:
                sources[name] = old_sources[name]
    actor.field_sources = sources
    ids = dict(actor.provider_ids or {})
    for key in old.get("removed_ids", []):
        value = (saved.get("provider_ids") or {}).get(key)
        if key not in ids and value is not None:
            ids[key] = value
        elif ids.get(key) != value:
            kept.append(f"编号 {key}")
    actor.provider_ids = ids
    urls: dict[str, Any] = dict(actor.source_urls or {})
    raw: dict[str, Any] = dict(actor.raw or {})
    for site in sites:
        for target, previous, current in (
            (urls, saved.get("source_urls"), new.source_urls),
            (raw, saved.get("raw"), new.raw),
        ):
            value = (current or {}).get(site, (previous or {}).get(site))
            if site not in target and value is not None:
                target[site] = value
    actor.source_urls, actor.raw = urls, raw
    actor.updated_at = datetime.now(UTC)
    return kept


@lineage_entry("actor_split_revert", decided_by="user")
async def revert_split_in_session(
    session: AsyncSession, row: ActorCorrection, actor: Actor
) -> tuple[str | None, list[str]]:
    """撤销一次拆分; 返回 ``(撤不了的原因, 没放回的项)``."""
    old, new_value = row.old_value, row.new_value
    if not isinstance(old, dict) or not isinstance(new_value, dict) or actor.id is None:
        return "记录不完整", []
    new = await session.get(Actor, new_value.get("actor_id"))
    if new is None or new.id is None:
        return "分出去的条目已不在", []
    new_aliases = (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == new.id))).all()
    # 覆盖与删除之前先留档 (写不进就抛错, 整个事务回滚)
    archive_raw_changes(kind="actor", subject_id=new.id, subject=new.name, old=new.raw, new={}, reason="split_revert")
    row.evidence = {
        **(row.evidence or {}),
        "removed_entry": {
            "name": new.name,
            "aliases": list(new_aliases),
            **{key: getattr(new, key) for key in _SAVED if key != "raw"},
            "locked_fields": list(new.locked_fields or []),
        },
    }
    links = (await session.exec(select(MetadataActor).where(col(MetadataActor.actor_id) == new.id))).all()
    note = {  # (fork, Q336)
        "renames": {new.name: actor.name},
        "refs": {
            "actor_id": actor.id,
            "new_actor_id": new.id,
            "old_name": new.name,
            "new_name": actor.name,
            "actor_correction_id": row.id,
        },
    }
    await annotate_cast_films(session, {int(link.metadata_id): note for link in links})
    moved = [int(link.metadata_id) for link in links]
    await note_cast_links(session, moved, before=True)  # (fork, Q336)
    for link in links:
        metadata_id = int(link.metadata_id)
        film = await session.get(Metadata, metadata_id)
        await session.delete(link)
        await session.flush()
        there = (
            await session.exec(
                select(MetadataActor.metadata_id).where(
                    col(MetadataActor.metadata_id) == metadata_id, col(MetadataActor.actor_id) == actor.id
                )
            )
        ).first()
        if there is None:
            session.add(MetadataActor(metadata_id=metadata_id, actor_id=actor.id, position=link.position))
        if film is not None:  # 只把新名字换回原名: 之后补进来的共演、人工改过的名单都留着
            before = list(film.actors or [])
            after = list(dict.fromkeys(actor.name if n == new.name else n for n in before))
            film.actors = after
            session.add(film)
            await note_changes(
                session, {metadata_id: None}, {metadata_id: {"actors": after}}, {metadata_id: {"actors": before}}
            )
    await note_cast_links(session, moved, before=False)  # (fork, Q336)
    kept = _restore_values(actor, old, set((row.evidence or {}).get("sites") or []), new)
    session.add(actor)

    have = (
        await session.exec(
            select(ActorAlias).where(col(ActorAlias.actor_id) == actor.id).order_by(col(ActorAlias.position))
        )
    ).all()
    names = {a.name for a in have}
    position = max((a.position for a in have), default=-1)
    await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id) == new.id))
    for name, _ in old.get("aliases", []):
        if name not in names and name != actor.name:
            position += 1
            session.add(ActorAlias(actor_id=actor.id, name=name, position=position))
    known = (await session.exec(select(ActorSiteId).where(col(ActorSiteId.actor_id) == actor.id))).all()
    pairs = {(r.site, r.site_person_id) for r in known}
    for item in old.get("ids", []):
        if (item["site"], item["pid"]) not in pairs:
            session.add(
                ActorSiteId(
                    actor_id=actor.id,
                    site=item["site"],
                    site_person_id=item["pid"],
                    name=item["name"],
                    films=item["films"],
                )
            )
    review_id = (row.evidence or {}).get("review_id")
    review = None if review_id is None else await session.get(FacetDedupReview, review_id)
    if review is not None:  # (fork) 不删: 记撤回
        review.status = FacetDedupStatus.WITHDRAWN
        review.reason = f"{review.reason}; 拆分已撤销 ({datetime.now(UTC):%Y-%m-%d %H:%M} UTC)"
        session.add(review)
    # (fork, Q592) 在待审上点「拆开」拆的 (记的是操作者, 程序拆的以 actor_ 开头): 那条待审退回待处理
    if not row.applied_by.startswith("actor_"):
        stmt = select(ActorFieldReview).where(
            col(ActorFieldReview.actor_id) == actor.id,
            col(ActorFieldReview.field) == SPLIT_REVIEW_FIELD,
            col(ActorFieldReview.resolution) == "split",
        )
        if (decided := (await session.exec(stmt)).first()) is not None:
            decided.status = ActorFieldReviewStatus.PENDING
            decided.resolution = decided.resolved_at = None
            decided.updated_at = datetime.now(UTC)
            session.add(decided)
    record_entity(new)  # (fork)
    await session.delete(new)
    await session.flush()
    # (fork) 不是程序按规则拆的 (用户在「可能混了两个人」上点「拆开」; 这一列记的是操作者名): 撤销后那条待审回到待审
    if row.applied_by not in ("actor_split", "actor_scrape.shared_id"):
        split_review = (
            await session.exec(
                select(ActorFieldReview).where(
                    col(ActorFieldReview.actor_id) == actor.id,
                    col(ActorFieldReview.field) == SPLIT_REVIEW_FIELD,
                    col(ActorFieldReview.status) == ActorFieldReviewStatus.RESOLVED,
                    col(ActorFieldReview.resolution) == "split",
                )
            )
        ).first()
        if split_review is not None:
            reopen_review(session, split_review)
    return None, kept
