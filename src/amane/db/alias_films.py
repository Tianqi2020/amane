"""(fork) 把库里的影片与演员行整理成 ``aggregate/alias_scope.py`` 的输入, 以及写库时的别名改认 (``alias_owner``).

读写两处共用: 写库时的署名规整 (``db/repos/facet_helpers.py``) 与改认库里已有的片 (``db/repos/alias_reassign.py``).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import UTC, datetime

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.actor_dup import normalize_id
from ..aggregate.actor_identity import fold_number, identity_key
from ..aggregate.actor_site_ids import credit_parts, person_credits
from ..aggregate.alias_scope import AliasFilm, AliasHolder, Namesake, Verdict, in_scope, judge
from ..aggregate.stale import current_sources
from ..enums import ActorField, SiteName
from .actor_person import locked_fields_of
from .models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorIdentityRecord,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Metadata,
)

__all__ = [
    "ALIAS_FILMS_KIND",
    "ALIAS_REVIEW_PREFIX",
    "alias_film",
    "alias_owner",
    "kept_together",
    "load_holder",
    "load_namesake",
    "mark_apart",
    "scopes_of",
]

ALIAS_FILMS_KIND = "alias_films"
"""``actor_corrections.kind``: 把按别名认错的片改认给同名的另一位 (可按批次撤销)."""

ALIAS_REVIEW_PREFIX = "alias:"
"""``actor_field_reviews.field``: ``alias:<别名>``, 定不下是不是她的片."""

_NAME_AND_WORKS_SITES = frozenset({SiteName.SOUGOUWIKI.value, SiteName.AVWIKI_PERFECT.value})
_NOT_HER_NAME = frozenset({SiteName.GFRIENDS.value, SiteName.LOCAL_NFO.value})


def scopes_of(actor: Actor) -> dict[str, tuple[str, ...]]:
    """别名的身份比对键 -> 适用范围 (minnano 快照)."""
    page = (actor.raw or {}).get(SiteName.MINNANO.value)
    found = page.get("alias_scopes") if isinstance(page, Mapping) else None
    if not isinstance(found, Mapping):
        return {}
    return {key: tuple(str(s) for s in scopes) for name, scopes in found.items() if (key := identity_key(str(name)))}


def alias_film(meta: Metadata, alias: str) -> AliasFilm:
    """``alias``: 身份比对键. 只看网上来源 (不含旧 NFO、过期与身份未放行的)."""
    sources = {
        key: snap
        for key, snap in current_sources(meta.raw).items()
        if key.split(":", 1)[0] != SiteName.LOCAL_NFO.value and isinstance(snap, Mapping)
    }
    names: set[str] = set()
    labels = [meta.studio, meta.publisher, meta.series]
    for snap in sources.values():
        labels += [snap.get(f) for f in ("studio", "publisher", "series")]
        entries = snap.get("actors")
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str):
                names.update(k for part in credit_parts(entry["name"]) if (k := identity_key(part)))
    ids = {
        pid
        for _site, name, pid in person_credits(sources)
        if alias in {identity_key(part) for part in credit_parts(name)}
    }
    return AliasFilm(
        number=meta.number,
        names=frozenset(names),
        person_ids=frozenset(ids),
        labels=tuple(t for t in labels if isinstance(t, str) and t),
        locked="actors" in (meta.locked_fields or []) or "actors" in (meta.user_locked_fields or []),
    )


async def _pages(session: AsyncSession, actor: Actor) -> dict[str, Mapping[str, object]]:
    bad = set(
        (
            await session.exec(
                select(ActorIdentityRecord.site).where(
                    col(ActorIdentityRecord.actor_id) == actor.id,
                    col(ActorIdentityRecord.status).in_(["foreign", "suspect"]),
                )
            )
        ).all()
    )
    return {
        site: page
        for site, page in (actor.raw or {}).items()
        if isinstance(page, Mapping) and site not in bad and site != SiteName.LOCAL_NFO.value
    }


def _person_ids(actor: Actor, pages: Mapping[str, Mapping[str, object]]) -> frozenset[str]:
    out: set[str] = set()
    for ids in [actor.provider_ids or {}, *(page.get("provider_ids") or {} for page in pages.values())]:
        if isinstance(ids, Mapping):
            out.update(v for key in ("fanza", "dmm") if ids.get(key) and (v := normalize_id("fanza", ids[key])))
    return frozenset(out)


def _works(pages: Mapping[str, Mapping[str, object]]) -> frozenset[str]:
    lists = (page.get("film_numbers") for page in pages.values())
    return frozenset(fold_number(str(n)) for numbers in lists if isinstance(numbers, list) for n in numbers)


async def load_holder(session: AsyncSession, actor: Actor, alias: str) -> AliasHolder:
    pages = await _pages(session, actor)
    claimed: set[str] = set()
    for site, page in pages.items():
        if site in _NOT_HER_NAME:
            continue
        names = [page.get("name"), page.get("current_name")]
        aliases_listed = page.get("aliases")
        if site in _NAME_AND_WORKS_SITES and isinstance(aliases_listed, list):
            names += aliases_listed
        claimed.update(k for n in names if isinstance(n, str) and (k := identity_key(n)))
    aliases = (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor.id))).all()
    return AliasHolder(
        name=actor.name,
        other_names=frozenset(k for n in aliases if (k := identity_key(n)) and k != alias),
        scopes=scopes_of(actor).get(alias, ()),
        works=_works(pages),
        complete=any(page.get("films_complete") and page.get("film_numbers") for page in pages.values()),
        person_ids=_person_ids(actor, pages),
        claimed=frozenset(claimed),
    )


async def load_namesake(session: AsyncSession, actor: Actor) -> Namesake:
    pages = await _pages(session, actor)
    return Namesake(works=_works(pages), person_ids=_person_ids(actor, pages))


async def kept_together(session: AsyncSession, holder: Actor, alias_name: str) -> bool:
    """用户定过了: 别名锁着、审核里确认保留、或撤销过改认."""
    if ActorField.ALIASES in locked_fields_of(holder):
        return True
    kept = (
        await session.exec(
            select(ActorFieldReview.id).where(
                col(ActorFieldReview.actor_id) == holder.id,
                col(ActorFieldReview.field) == ALIAS_REVIEW_PREFIX + alias_name,
                col(ActorFieldReview.resolution) == "kept",
            )
        )
    ).first()
    undone = (
        await session.exec(
            select(ActorCorrection.id).where(
                col(ActorCorrection.actor_id) == holder.id,
                col(ActorCorrection.kind) == ALIAS_FILMS_KIND,
                col(ActorCorrection.target) == alias_name,
                col(ActorCorrection.reverted_at).is_not(None),
            )
        )
    ).first()
    return kept is not None or undone is not None


async def mark_apart(session: AsyncSession, holder: str, other: str) -> None:
    """记一行「这两位不是同一个」, 查重与艺名合并不再把她们并回去."""
    pair = [holder, other]
    rows = (
        await session.exec(
            select(FacetDedupReview.names).where(
                col(FacetDedupReview.kind) == FacetKind.ACTOR,
                col(FacetDedupReview.status) == FacetDedupStatus.REJECTED,
            )
        )
    ).all()
    if any(set(pair) <= set(names) for names in rows):
        return
    session.add(
        FacetDedupReview(
            kind=FacetKind.ACTOR,
            names=pair,
            suggested_canonical=None,
            reason=f"同名的两个人: 「{other}」只是「{holder}」的一个别名, 有另一位叫这个名字",
            source=FacetDedupSource.SITE_ID,
            status=FacetDedupStatus.REJECTED,
            decided_at=datetime.now(UTC),
        )
    )


async def alias_owner(
    session: AsyncSession, meta: Metadata, name: str, actor: Actor | None, co_names: Collection[str] = ()
) -> tuple[Actor | None, Actor | None]:
    """写库时这个署名到底归谁. ``actor``: 按名字解析到的一位. 返回 ``(归谁, 被排除的那一位)``; 归谁为 ``None`` 且排除了一位时,
    调用方以署名本身建新演员.

    - 署名命中的是展示名, 另有一位把它当带范围的别名、而这部片在范围内: 归那一位 (素人企划里的化名);
    - 只靠别名认到一位, 而按 ``judge`` 这部片不是她的 (或别名带范围、片在范围外且两边都没有依据): 不归她.
    """
    key = identity_key(name)
    if not key or co_names:  # 署名括号里另给了写法: 由那个写法定人, 不在这里改
        return actor, None
    film = alias_film(meta, key)
    if actor is None or identity_key(actor.name) == key:
        holders = (
            await session.exec(
                select(Actor)
                .join(ActorAlias, col(ActorAlias.actor_id) == col(Actor.id))
                .where(col(ActorAlias.name) == name, col(Actor.name) != name)
            )
        ).all()
        inside = [h for h in holders if in_scope(scopes_of(h).get(key, ()), film.number, film.labels)]
        return (inside[0], None) if len(inside) == 1 else (actor, None)
    if await kept_together(session, actor, name):
        return actor, None
    holder = await load_holder(session, actor, key)
    shown = (await session.exec(select(Actor).where(Actor.name == name))).first()
    namesake = await load_namesake(session, shown) if shown is not None else None
    verdict = judge(film, holder, key, namesake).verdict
    if verdict is Verdict.MOVE or (verdict is Verdict.REVIEW and holder.scopes):
        return shown, actor
    return actor, None
