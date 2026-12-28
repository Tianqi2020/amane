"""(fork) 依据不成立的自动合并由程序撤回; 撤别名后靠它挂上的影片重新认人 (证据口径在 ``aggregate/merge_evidence.py``).

撤回条件 (三项都满足, 缺一不动): 合并是按 sougouwiki 页面作品表做的, 而算作重合的作品里来源署着被并那一位的不到
``min_films`` 部 (其余只署保留那一位的名字, 是错挂的片); 两边 DMM 女优编号不同; 资料站给两人各有独立条目.
撤回走现有的合并撤销 (按存档建回被并掉的一方), 审核行记「已撤销」(之后查重与艺名合并不再把这两个名字并起来), 同一事务里:

- 合并后重新刮削写进保留那一位的、属于对方的资料页、外部编号、头像与字段撤掉;
- 建回那一位名下来源只署保留那一位的影片改挂过来.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import delete as sqla_delete
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_basis import basis_key
from ...aggregate.actor_dup import normalize_id
from ...aggregate.actor_identity import fold_number, identity_key
from ...aggregate.actor_site_ids import person_credits
from ...aggregate.actor_split import is_mixed_page, page_mark
from ...aggregate.merge_evidence import misfiled, name_keys, separate_official_entries, written_names
from ...enums import ActorField
from ...lineage.guard import lineage_entry, note_changes
from ...utils.name_key import match_key
from ..actor_person import locked_fields_of
from ..actor_recheck import note_partner_recheck
from ..models import (
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorIdentityRecord,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    Metadata,
    MetadataActor,
)
from ..repo_types import ActorSourceArchive, FacetChange, FacetRename, MergeRecord, MetadataFacetChange
from .facet_dedup_reviews import FacetDedupReviewsRepoMixin
from .official_records import DMM_SITES

if TYPE_CHECKING:
    from ..repository import Repository

__all__ = ["UNMERGE_KIND", "ActorUnmergeRepoMixin", "MergeReversal"]

_WITHDRAWN_BY = "actor_scrape.withdraw"
"""与 ``handlers/actor_withdraw.APPLIED_BY`` 同值."""

UNMERGE_KIND = "unmerge"
"""``actor_corrections``: 撤回合并时从保留那一位撤下的对方资料页 (``mixed_pages``), 之后刮削不再采用; 还原这条即解除."""

_SCALARS = (
    "birthday",
    "birthplace",
    "height",
    "bust",
    "waist",
    "hip",
    "cup",
    "overview",
    "tagline",
)


@dataclass(frozen=True)
class MergeReversal:
    review_id: int
    restored_id: int
    change: FacetChange
    """影片署名从保留那一位改回建回那一位 (NFO 跟改用)."""
    moved_back: tuple[int, ...]
    """建回后因来源只署保留那一位而改挂回来的影片."""


async def _aliases(session: AsyncSession, actor_id: int) -> list[str]:
    rows = await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))
    return [str(n) for n in rows.all()]


async def _actor_named(session: AsyncSession, name: str) -> Actor | None:
    return (await session.exec(select(Actor).where(col(Actor.name) == name))).first()


def _locked_cast(film: Metadata) -> bool:
    return "actors" in (film.locked_fields or []) or "actors" in (film.user_locked_fields or [])


async def _move_film(session: AsyncSession, film: Metadata, source: Actor, target: Actor, old_names: set[str]) -> None:
    """一部片从 ``source`` 改挂到 ``target``, 署名跟着改 (改动记入溯源)."""
    assert film.id is not None and source.id is not None and target.id is not None
    links = (await session.exec(select(MetadataActor).where(col(MetadataActor.metadata_id) == film.id))).all()
    link = next((row for row in links if row.actor_id == source.id), None)
    if link is None:
        return
    position, there = link.position, any(row.actor_id == target.id for row in links)
    await session.delete(link)
    await session.flush()
    if not there:
        session.add(MetadataActor(metadata_id=film.id, actor_id=target.id, position=position))
    before = list(film.actors or [])
    after = list(dict.fromkeys(target.name if n in old_names else n for n in before))
    film.actors = after
    session.add(film)
    await note_changes(session, {film.id: None}, {film.id: {"actors": after}}, {film.id: {"actors": before}})


def _renamed(old: str, new: str, changes: list[MetadataFacetChange]) -> FacetChange:
    return FacetChange(renames=[FacetRename(kind=FacetKind.ACTOR, old=old, new=new)], changes=changes)


async def _films_of(session: AsyncSession, actor_id: int) -> list[Metadata]:
    mine = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == actor_id)
    stmt = select(Metadata).where(col(Metadata.id).in_(mine)).order_by(col(Metadata.id))
    return list((await session.exec(stmt)).all())


async def _stranded(session: AsyncSession, actor: Actor, names: Collection[str]) -> list[tuple[Metadata, Actor]]:
    assert actor.id is not None
    own = name_keys([actor.name, *await _aliases(session, actor.id)])
    gone = name_keys(names) - own
    found: list[tuple[Metadata, Actor]] = []
    if not gone:
        return found
    for film in await _films_of(session, actor.id):
        written = written_names(film.raw)
        keys = name_keys(written)
        if _locked_cast(film) or not keys & gone or keys & own:
            continue
        wanted = {match_key(n) for n in written if identity_key(n) in gone}
        owners = (
            await session.exec(select(Actor).where(col(Actor.match_key).in_(wanted), col(Actor.id) != actor.id))
        ).all()
        if len(owners) == 1:
            found.append((film, owners[0]))
    return found


def _pages_with_both(rows: Collection[dict[str, Any]], a: str, b: str) -> set[str]:
    """两条存档行的 sougouwiki 页里, 标题艺名同时列着两个名字的那些页的作品表."""
    found: set[str] = set()
    wanted = {identity_key(a), identity_key(b)}
    for row in rows:
        page = (row.get("raw") or {}).get("sougouwiki")
        if not isinstance(page, dict):
            continue
        names = [page.get("name"), page.get("current_name"), *(page.get("aliases") or [])]
        if wanted <= name_keys(n for n in names if isinstance(n, str)):
            found.update(fold_number(str(n)) for n in page.get("film_numbers") or [])
    return found


async def _misfiled_merge(
    session: AsyncSession, record: MergeRecord, entry: ActorSourceArchive, target: Actor, min_films: int
) -> str | None:
    """这次合并是不是靠错挂的片做成的、又是两条官方记录; 是则返回依据."""
    archive = record.actor_archive
    assert archive is not None and target.id is not None
    before = archive.target_row
    source_name = str(entry.row.get("name") or "")
    own = name_keys([source_name, *entry.aliases])
    theirs = name_keys([record.canonical, *(before.get("aliases") or [])]) - own
    moved = {c.metadata_id for c in record.changes}

    dmm_source = {
        str(row["site_person_id"]) for row in entry.site_ids if str(row.get("site", "")).split(":")[0] in DMM_SITES
    }
    dmm_target: set[str] = set()
    for film in await _films_of(session, target.id):
        if film.id not in moved:
            dmm_target |= {pid for _, name, pid in person_credits(film.raw) if name_keys([name]) & theirs}
    for found, row in ((dmm_source, entry.row), (dmm_target, before)):
        if value := normalize_id("fanza", (row.get("provider_ids") or {}).get("fanza")):
            found.add(value)
    apart = separate_official_entries(dmm_source, dmm_target, entry.row.get("provider_ids"), before.get("provider_ids"))
    if apart is None:
        return None

    listed = _pages_with_both((before, entry.row), record.canonical, source_name)
    solo = [
        film
        for i in sorted(moved)
        if (film := await session.get(Metadata, i)) is not None and fold_number(film.number) in listed
    ]
    wrong = [film.number for film in solo if misfiled(film.raw, own, theirs)]
    if len(solo) < min_films or len(solo) - len(wrong) >= min_films:
        return None
    return (
        f"合并依据的 {len(solo)} 部重合作品里 {len(wrong)} 部 ({'、'.join(wrong[:5])}) 来源只署「{record.canonical}」, "
        f"是挂错在「{source_name}」名下的片; {apart}"
    )


async def _strip_source_data(
    session: AsyncSession, record: MergeRecord, entry: ActorSourceArchive, target: Actor
) -> list[dict[str, Any]]:
    """合并之后重新刮削又写进保留那一位的对方资料撤掉; 返回撤下页面的记号.

    只撤与存档里对方那一页是同一页、且页面没写着保留那一位展示名的 (写着她的页面说的可能就是她)."""
    assert record.actor_archive is not None and target.id is not None
    before = record.actor_archive.target_row
    before_raw: dict[str, Any] = before.get("raw") or {}
    theirs: dict[str, Any] = entry.row.get("raw") or {}
    shown = identity_key(target.name)
    raw: dict[str, Any] = dict(target.raw or {})
    urls: dict[str, Any] = dict(target.source_urls or {})
    gone: set[str] = set()
    marks: list[dict[str, Any]] = []
    for site, page in list(raw.items()):
        source_page = theirs.get(site)
        if not isinstance(page, dict) or not isinstance(source_page, dict):
            continue
        mark = page_mark(site, source_page)
        old = before_raw.get(site)
        if not is_mixed_page([mark], site, page) or (isinstance(old, dict) and is_mixed_page([mark], site, old)):
            continue
        if shown in name_keys(n for n in (page.get("name"), *(page.get("aliases") or [])) if isinstance(n, str)):
            continue
        gone.add(site)
        marks.append(mark)
        if old is None:
            raw.pop(site)
        else:
            raw[site] = old
        old_url = (before.get("source_urls") or {}).get(site)
        if old_url is None:
            urls.pop(site, None)
        else:
            urls[site] = old_url

    ids = dict(target.provider_ids or {})
    old_ids = before.get("provider_ids") or {}
    # 对方的编号: 合并前她行里记的, 加上撤下的页面给的 (合并后重刮才写进来的)
    foreign_pages = [entry.row, *(theirs[site] for site in gone)]
    for key, value in list(ids.items()):
        norm = normalize_id(key, value)
        given = {normalize_id(key, (page.get("provider_ids") or {}).get(key)) for page in foreign_pages}
        if norm is None or norm not in given or norm == normalize_id(key, old_ids.get(key)):
            continue
        if any(
            isinstance(page, dict) and normalize_id(key, (page.get("provider_ids") or {}).get(key)) == norm
            for site, page in raw.items()
            if site not in gone
        ):
            continue
        if key in old_ids:
            ids[key] = old_ids[key]
        else:
            ids.pop(key)

    sources = dict(target.field_sources or {})
    old_sources = before.get("field_sources") or {}
    locked = locked_fields_of(target)
    for key in _SCALARS:
        if sources.get(key) not in gone or ActorField(key) in locked:
            continue
        setattr(target, key, before.get(key))
        for name in (key, basis_key(key)):
            if name in old_sources:
                sources[name] = old_sources[name]
            else:
                sources.pop(name, None)
    foreign = set(entry.row.get("image_urls") or []) - set(before.get("image_urls") or [])
    if ActorField.IMAGE_URLS not in locked:
        target.image_urls = [u for u in target.image_urls or [] if u not in foreign]

    target.raw, target.source_urls, target.provider_ids, target.field_sources = raw, urls, ids, sources
    target.updated_at = datetime.now(UTC)
    session.add(target)
    if gone:
        await session.exec(
            sqla_delete(ActorIdentityRecord).where(
                col(ActorIdentityRecord.actor_id) == target.id, col(ActorIdentityRecord.site).in_(sorted(gone))
            )
        )
    return marks


class ActorUnmergeRepoMixin(FacetDedupReviewsRepoMixin):
    async def misfiled_merges(self, actor_id: int, *, min_films: int = 2) -> list[tuple[int, str, str]]:
        """并进这位的自动合并里依据不成立的: ``(审核行 id, 被并的名字, 依据)``. 只读."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None or ActorField.ALIASES in locked_fields_of(actor):
                return []
            rows = (
                await session.exec(
                    select(FacetDedupReview)
                    .where(
                        col(FacetDedupReview.kind) == FacetKind.ACTOR,
                        col(FacetDedupReview.status) == FacetDedupStatus.AUTO_MERGED,
                        col(FacetDedupReview.source) == FacetDedupSource.SOUGOUWIKI,
                        func.json_extract(col(FacetDedupReview.affected), "$.canonical") == actor.name,
                    )
                    .order_by(col(FacetDedupReview.id).desc())
                )
            ).all()
            out: list[tuple[int, str, str]] = []
            for row in rows:
                record = MergeRecord.model_validate(row.affected)
                if record.actor_archive is None or len(record.actor_archive.sources) != 1:
                    continue
                entry = record.actor_archive.sources[0]
                name = str(entry.row.get("name") or "")
                if not name or await _actor_named(session, name) is not None:  # 同名条目已另建, 建不回
                    continue
                assert row.id is not None
                if why := await _misfiled_merge(session, record, entry, actor, min_films):
                    out.append((row.id, name, why))
            return out

    @lineage_entry("actor_split")
    async def reverse_misfiled_merge(self, review_id: int, why: str) -> MergeReversal | None:
        """撤回一次依据不成立的自动合并 (见模块说明); 撤不了 (状态变了、之后又被并走) 返回 ``None``."""
        found: dict[str, Any] = {}

        async def settle(session: AsyncSession, record: MergeRecord, review: FacetDedupReview) -> None:
            assert record.actor_archive is not None
            entry = record.actor_archive.sources[0]
            target = await _actor_named(session, record.canonical)
            source = await _actor_named(session, str(entry.row.get("name")))
            assert target is not None and target.id is not None and source is not None and source.id is not None
            marks = await _strip_source_data(session, record, entry, target)
            own = name_keys([source.name, *await _aliases(session, source.id)])
            theirs = name_keys([target.name, *await _aliases(session, target.id)]) - own
            back: list[int] = []
            for film in await _films_of(session, source.id):
                if not _locked_cast(film) and misfiled(film.raw, own, theirs):
                    await _move_film(session, film, source, target, {source.name})
                    assert film.id is not None
                    back.append(film.id)
            review.reason = f"程序撤销: {why} | {review.reason}"
            session.add(
                ActorCorrection(
                    batch_id=f"unmerge-{target.id}-{review.id}",
                    actor_id=target.id,
                    kind=UNMERGE_KIND,
                    target=source.name,
                    old_value=None,
                    new_value={"actor_id": source.id},
                    reason=why,
                    evidence={"review_id": review.id, "mixed_pages": marks, "films_moved_back": back},
                    applied_by="actor_scrape.unmerge",
                )
            )
            films = await session.exec(
                select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == source.id)
            )
            found.update(
                restored_id=source.id,
                back=tuple(back),
                change=_renamed(
                    target.name,
                    source.name,
                    [
                        MetadataFacetChange(metadata_id=i, before=[target.name], after=[source.name])
                        for i in films.all()
                    ],
                ),
            )

        try:
            undone = await self.undo_facet_group(review_id, then=settle)
        except ValueError:
            return None
        if undone is None or not found:
            return None
        return MergeReversal(review_id, found["restored_id"], found["change"], found["back"])

    async def films_naming_only(self, actor_id: int, theirs: Collection[str]) -> set[str]:
        """她名下来源只署 ``theirs`` (名字)、不署她任何名字的影片番号 (折叠后): 当不了两人重合的证据."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return set()
            own = name_keys([actor.name, *await _aliases(session, actor_id)])
            others = name_keys(theirs) - own
            return {fold_number(f.number) for f in await _films_of(session, actor_id) if misfiled(f.raw, own, others)}

    async def withdrawn_alias_names(self, actor_id: int) -> list[str]:
        """按身份回撤掉、没还原的别名 (``actor_scrape.withdraw``)."""
        async with self._session() as session:
            rows = await session.exec(
                select(ActorCorrection.target).where(
                    col(ActorCorrection.actor_id) == actor_id,
                    col(ActorCorrection.kind) == "alias",
                    col(ActorCorrection.applied_by) == _WITHDRAWN_BY,
                    col(ActorCorrection.reverted_at).is_(None),
                )
            )
            return list(dict.fromkeys(str(n) for n in rows.all()))

    async def stranded_films(self, actor_id: int, names: Collection[str]) -> list[tuple[int, str, int, str]]:
        """只靠撤掉的 ``names`` 挂在她名下、恰好认得出另一位的片: ``(影片 id, 番号, 那位 id, 那位展示名)``. 只读."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return []
            return [
                (film.id or 0, film.number, owner.id or 0, owner.name)
                for film, owner in await _stranded(session, actor, names)
            ]

    @lineage_entry("actor_split")
    async def relink_films_of_withdrawn_aliases(self, actor_id: int, names: Collection[str]) -> list[FacetChange]:
        """撤掉别名 ``names`` 之后: 只靠这些名字挂在她名下的片重新认人. 来源署的其它名字恰好是另一位演员的展示名时改挂过去;
        认不出唯一一位的不动. 用户锁了演员名单的片不动. 每个改挂去处一份变化 (NFO 跟改用)."""
        moved: dict[str, list[MetadataFacetChange]] = {}
        old = ""
        async with self._write_session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return []
            old = actor.name
            for film, owner in await _stranded(session, actor, names):
                before = list(film.actors or [])
                await _move_film(session, film, actor, owner, {actor.name})
                note_partner_recheck(session, [owner.id])
                assert film.id is not None
                change = MetadataFacetChange(metadata_id=film.id, before=before, after=list(film.actors or []))
                moved.setdefault(owner.name, []).append(change)
            await session.commit()
        return [_renamed(old, new, changes) for new, changes in moved.items()]

    async def actors_with_stranded_films(self, actor_ids: Collection[int]) -> set[int]:
        repo = cast("Repository", self)
        async with self._session() as session:
            rows = await session.exec(
                select(ActorCorrection.actor_id).where(
                    col(ActorCorrection.kind) == "alias",
                    col(ActorCorrection.applied_by) == _WITHDRAWN_BY,
                    col(ActorCorrection.reverted_at).is_(None),
                )
            )
            withdrawn = {int(i) for i in rows.all()}
        return {
            i for i in actor_ids if i in withdrawn and await repo.stranded_films(i, await repo.withdrawn_alias_names(i))
        }

    async def actors_with_misfiled_merges(self, actor_ids: Collection[int]) -> set[int]:
        repo = cast("Repository", self)
        async with self._session() as session:  # 先一次取出并过别人的条目名, 不逐位扫一遍审核行
            canonical = await session.exec(
                select(func.json_extract(col(FacetDedupReview.affected), "$.canonical")).where(
                    col(FacetDedupReview.kind) == FacetKind.ACTOR,
                    col(FacetDedupReview.status) == FacetDedupStatus.AUTO_MERGED,
                    col(FacetDedupReview.source) == FacetDedupSource.SOUGOUWIKI,
                )
            )
            names = {str(n) for n in canonical.all() if n}
            rows = await session.exec(select(Actor.id, Actor.name))
            merged = {int(i) for i, name in rows.all() if i is not None and name in names}
        return {i for i in actor_ids if i in merged and await repo.misfiled_merges(i)}
