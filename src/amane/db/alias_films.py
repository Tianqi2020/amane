"""(fork) 把库里的影片与演员行整理成 ``aggregate/alias_scope.py`` 的输入, 以及写库时的别名改认 (``alias_owner``).

读写两处共用: 写库时的署名规整 (``db/repos/facet_helpers.py``) 与改认库里已有的片 (``db/repos/alias_reassign.py``).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import exists, func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..aggregate.actor_dup import normalize_id
from ..aggregate.actor_identity import fold_number, identity_key
from ..aggregate.actor_site_ids import credit_parts, person_credits
from ..aggregate.actor_split import is_mixed_page
from ..aggregate.alias_scope import AliasFilm, AliasHolder, Namesake, Verdict, in_scope, judge
from ..aggregate.stale import current_sources
from ..enums import ActorField, SiteName
from .actor_person import locked_fields_of
from .models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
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
    "DECLINE_PREFIX",
    "AliasReviews",
    "adopted_pages",
    "alias_film",
    "alias_holders_by_name",
    "alias_owner",
    "alias_reviews",
    "kept_together",
    "load_holder",
    "load_namesake",
    "mark_apart",
    "review_alias",
    "scopes_of",
]

ALIAS_FILMS_KIND = "alias_films"
"""``actor_corrections.kind``: 把按别名认错的片改认给同名的另一位 (可按批次撤销)."""

ALIAS_REVIEW_PREFIX = "alias:"
"""``actor_field_reviews.field``: ``alias:<别名>``, 定不下是不是她的片. 用户结过案之后又有新片时另开 ``alias:<别名>#2`` (``#3`` ...):
用户的决定只管他看过的那些片."""
_ROUND = re.compile(r"#(\d+)$")

DECLINE_PREFIX = "按现行规则记为不是同一人: "
"""程序记的「不是同一个」行的理由前缀 (与用户判定的行区分开; ``Repository.withdraw_program_decline`` 撤回的就是这类)."""

_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NAME_AND_WORKS_SITES = frozenset({SiteName.SOUGOUWIKI.value, SiteName.AVWIKI_PERFECT.value})
_NOT_HER_NAME = frozenset({SiteName.GFRIENDS.value, SiteName.LOCAL_NFO.value})


def scopes_of(pages: Mapping[str, Mapping[str, object]]) -> dict[str, tuple[str, ...]]:
    """别名的身份比对键 -> 适用范围 (已采用的 minnano 页面, ``adopted_pages``)."""
    found = pages.get(SiteName.MINNANO.value, {}).get("alias_scopes")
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
        release=day if _DAY_RE.fullmatch(day := str(meta.release or "")[:10]) else "",
    )


async def _pages(
    session: AsyncSession, actor: Actor
) -> tuple[dict[str, Mapping[str, object]], dict[str, Mapping[str, object]]]:
    """``(偏保守判定用的页面, 已采用的页面)``. 前者只去掉身份核对认定不是她 / 疑似的, 只用来找「这部片是她的」的理由; 后者还要求
    身份核对采用 (状态 ``accepted`` 或没有记录)、不是拆分认定的混页, 能当改认依据 (作品表完整、官方编号、适用范围)."""
    from .repos.actor_split import _mixed_marks  # 延迟导入: repos 依赖本模块

    assert actor.id is not None
    status = dict(
        (
            await session.exec(
                select(ActorIdentityRecord.site, ActorIdentityRecord.status).where(
                    col(ActorIdentityRecord.actor_id) == actor.id
                )
            )
        ).all()
    )
    pages: dict[str, Mapping[str, object]] = {
        site: page
        for site, page in (actor.raw or {}).items()
        if isinstance(page, Mapping)
        and status.get(site) not in ("foreign", "suspect")
        and site != SiteName.LOCAL_NFO.value
    }
    marks = await _mixed_marks(session, actor.id)
    adopted: dict[str, Mapping[str, object]] = {
        site: page
        for site, page in pages.items()
        if status.get(site, "accepted") == "accepted" and not is_mixed_page(marks, site, page)
    }
    return pages, adopted


async def adopted_pages(session: AsyncSession, actor: Actor) -> dict[str, Mapping[str, object]]:
    return (await _pages(session, actor))[1]


def _person_ids(actor: Actor, pages: Mapping[str, Mapping[str, object]]) -> frozenset[str]:
    out: set[str] = set()
    for ids in [actor.provider_ids or {}, *(page.get("provider_ids") or {} for page in pages.values())]:
        if isinstance(ids, Mapping):
            out.update(v for key in ("fanza", "dmm") if ids.get(key) and (v := normalize_id("fanza", ids[key])))
    return frozenset(out)


def _works(pages: Mapping[str, Mapping[str, object]]) -> frozenset[str]:
    lists = (page.get("film_numbers") for page in pages.values())
    return frozenset(fold_number(str(n)) for numbers in lists if isinstance(numbers, list) for n in numbers)


def _listed_until(page: Mapping[str, object]) -> str:
    """这份作品表覆盖到哪一天: 取得时间; 没记的用页面列出的最晚日期; 都没有为空."""
    if found := _DAY_RE.match(str(page.get("fetched_at") or "")):
        return found.group()
    days: list[str] = []
    for key in ("film_entries", "film_dates"):
        entries = page.get(key)
        if isinstance(entries, Mapping):
            days += [m.group() for value in entries.values() if (m := _DAY_RE.match(str(value)))]
    return max(days, default="")


async def load_holder(session: AsyncSession, actor: Actor, alias: str) -> AliasHolder:
    pages, adopted = await _pages(session, actor)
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
        scopes=scopes_of(adopted).get(alias, ()),
        works=_works(pages),
        complete_until=max(
            (_listed_until(p) for p in adopted.values() if p.get("films_complete") and p.get("film_numbers")),
            default="",
        ),
        person_ids=_person_ids(actor, adopted),
        claimed=frozenset(claimed),
    )


async def load_namesake(session: AsyncSession, actor: Actor) -> Namesake:
    adopted = await adopted_pages(session, actor)
    return Namesake(works=_works(adopted), person_ids=_person_ids(actor, adopted))


def review_alias(field: str) -> str:
    """别名待审行说的是哪个别名."""
    return _ROUND.sub("", field.removeprefix(ALIAS_REVIEW_PREFIX))


@dataclass
class AliasReviews:
    """一位演员一个别名的待审历史."""

    judged: dict[str, str]
    """用户结过案的片 (番号折叠后) -> 他的结论 (``kept`` 是她的 / ``rejected`` 不是她的). 这些片程序不再动."""
    open: ActorFieldReview | None
    """还能改的那一行 (待审中, 或程序结掉的); 没有时按 ``next_field`` 新开."""
    next_field: str

    @property
    def decided(self) -> bool:
        """用户点过「保留」(程序在这个别名上判错过): 之后新出现的可疑片一律进审核问他, 不自动挪.
        只点过「不是她的」是同意程序的判断, 程序能确定的新片照常挪."""
        return "kept" in self.judged.values()


async def alias_reviews(session: AsyncSession, holder_id: int, alias: str) -> AliasReviews:
    rows = (
        await session.exec(
            select(ActorFieldReview).where(
                col(ActorFieldReview.actor_id) == holder_id,
                col(ActorFieldReview.field).startswith(ALIAS_REVIEW_PREFIX + alias, autoescape=True),
            )
        )
    ).all()
    rounds: list[tuple[int, ActorFieldReview]] = []
    for row in rows:
        if review_alias(row.field) == alias:
            found = _ROUND.search(row.field)
            rounds.append((int(found[1]) if found else 1, row))
    judged: dict[str, str] = {}
    open_row: ActorFieldReview | None = None
    for _, row in sorted(rounds, key=lambda pair: pair[0]):
        resolution = row.resolution or ""
        by_user = resolution and not resolution.startswith(("auto_", "rejudge_"))
        if row.status is ActorFieldReviewStatus.RESOLVED and by_user:
            judged.update(dict.fromkeys((fold_number(n) for n in row.candidates.get(alias, [])), resolution))
        else:
            open_row = row
    last = max((n for n, _ in rounds), default=0)
    suffix = f"#{last + 1}" if last else ""
    return AliasReviews(judged, open_row, ALIAS_REVIEW_PREFIX + alias + suffix)


async def kept_together(session: AsyncSession, holder: Actor, alias_name: str) -> bool:
    """这个别名整个不动: 别名锁着、或撤销过改认. 审核里结过案的只管那几部片 (``alias_reviews``)."""
    if ActorField.ALIASES in locked_fields_of(holder):
        return True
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
    return undone is not None


async def mark_apart(session: AsyncSession, holder: str, other: str) -> int | None:
    """改认时记一行「这两位不是同一个」, 查重与艺名合并不再把她们并回去; 返回新记的行 id (已有这样的行为 ``None``).
    理由带 ``DECLINE_PREFIX``: 是程序记的, 撤销改认时撤回."""
    pair = [holder, other]
    listed = []
    for name in pair:
        entries = func.json_each(col(FacetDedupReview.names)).table_valued("value")
        listed.append(exists().where(entries.c.value == name).correlate(FacetDedupReview))
    found = await session.exec(
        select(FacetDedupReview.id).where(
            col(FacetDedupReview.kind) == FacetKind.ACTOR,
            col(FacetDedupReview.status) == FacetDedupStatus.REJECTED,
            *listed,
        )
    )
    if found.first() is not None:
        return None
    row = FacetDedupReview(
        kind=FacetKind.ACTOR,
        names=pair,
        suggested_canonical=None,
        reason=f"{DECLINE_PREFIX}同名的两个人: 「{other}」只是「{holder}」的一个别名, 有另一位叫这个名字",
        source=FacetDedupSource.SITE_ID,
        status=FacetDedupStatus.REJECTED,
        decided_at=datetime.now(UTC),
    )
    session.add(row)
    await session.flush()
    return row.id


async def alias_holders_by_name(session: AsyncSession, names: Collection[str]) -> dict[str, list[Actor]]:
    """``names`` 里每个写法: 把它当别名、展示名不是它的演员. 一部片一次取齐, 不逐个署名查."""
    out: dict[str, list[Actor]] = {}
    if names:
        rows = await session.exec(
            select(ActorAlias.name, Actor)
            .join(Actor, col(Actor.id) == col(ActorAlias.actor_id))
            .where(col(ActorAlias.name).in_(sorted(names)), col(Actor.name) != col(ActorAlias.name))
        )
        for name, actor in rows.all():
            out.setdefault(name, []).append(actor)
    return out


async def _note_review(session: AsyncSession, holder: Actor, alias: str, number: str, reason: str) -> None:
    """写库时定不下的一部: 当场记进她这个别名的待审 (之后的改认重算整组替换)."""
    assert holder.id is not None
    key = identity_key(alias)
    stored = (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == holder.id))).all()
    alias = next((n for n in stored if identity_key(n) == key), alias)
    history = await alias_reviews(session, holder.id, alias)
    row = history.open
    pending = row is not None and row.status is ActorFieldReviewStatus.PENDING
    listed = list(row.candidates.get(alias, [])) if row is not None and pending else []
    if fold_number(number) in history.judged or number in listed:
        return
    row = row or ActorFieldReview(
        actor_id=holder.id,
        field=history.next_field,
        kind=ActorFieldReviewKind.CONFLICT,
        status=ActorFieldReviewStatus.PENDING,
    )
    row.status = ActorFieldReviewStatus.PENDING
    row.resolution = None
    row.resolved_at = None
    row.candidates = {alias: sorted({*listed, number})}
    row.reason = f"这些片可能不是她的: {reason}. 是她的就点保留"
    row.updated_at = datetime.now(UTC)
    session.add(row)


async def alias_owner(
    session: AsyncSession,
    meta: Metadata,
    name: str,
    actor: Actor | None,
    co_names: Collection[str] = (),
    *,
    holders: Mapping[str, Sequence[Actor]] | None = None,
    record_review: bool = False,
) -> tuple[Actor | None, Actor | None]:
    """写库时这个署名到底归谁. ``actor``: 按名字解析到的一位. 返回 ``(归谁, 被排除的那一位)``; 归谁为 ``None`` 且排除了一位时,
    调用方以署名本身建新演员. ``holders``: ``alias_holders_by_name`` 预取的结果. ``record_review``: 定不下时记待审.

    - 署名命中的是展示名, 另有一位把它当带范围的别名、而这部片在范围内: 归那一位 (素人企划里的化名);
    - 只靠别名认到一位, 而按 ``judge`` 这部片不是她的 (或别名带范围、片在范围外且两边都没有依据): 不归她.
    """
    key = identity_key(name)
    if not key or co_names:  # 署名括号里另给了写法: 由那个写法定人, 不在这里改
        return actor, None
    if actor is None or identity_key(actor.name) == key:
        if holders is None:
            holders = await alias_holders_by_name(session, [name])
        if not holders.get(name):
            return actor, None
        film = alias_film(meta, key)
        inside = [
            h
            for h in holders[name]
            if in_scope(scopes_of(await adopted_pages(session, h)).get(key, ()), film.number, film.labels)
        ]
        return (inside[0], None) if len(inside) == 1 else (actor, None)
    film = alias_film(meta, key)
    # ``judge`` 不读库就能定「不动」的, 不往下查
    if key not in film.names or film.locked or identity_key(actor.name) in film.names:
        return actor, None
    if await kept_together(session, actor, name):
        return actor, None
    assert actor.id is not None
    stored = (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor.id))).all()
    history = await alias_reviews(session, actor.id, next((n for n in stored if identity_key(n) == key), name))
    if judged := history.judged.get(fold_number(meta.number)):  # 用户看过这一部: 照他的结论
        if judged == "kept":
            return actor, None
        return (await session.exec(select(Actor).where(Actor.name == name))).first(), actor
    holder = await load_holder(session, actor, key)
    shown = (await session.exec(select(Actor).where(Actor.name == name))).first()
    namesake = await load_namesake(session, shown) if shown is not None else None
    decision = judge(film, holder, key, namesake)
    moves = decision.verdict is Verdict.MOVE or (decision.verdict is Verdict.REVIEW and holder.scopes)
    if moves and not history.decided:
        return shown, actor
    if decision.verdict is not Verdict.STAY and record_review:
        await _note_review(session, actor, name, meta.number, decision.reason)
    return actor, None
