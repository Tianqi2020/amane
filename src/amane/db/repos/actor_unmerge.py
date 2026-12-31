"""(fork) 依据不成立的自动合并由程序撤回; 撤别名后靠它挂上的影片重新认人 (证据口径在 ``aggregate/merge_evidence.py``).

撤回条件 (三项都满足, 缺一不动): 合并是按 sougouwiki 页面作品表做的, 而算作重合的作品里来源署着被并那一位的不到
``min_films`` 部 (其余只署保留那一位的名字, 是错挂的片); 两边 DMM 女优编号不同; 资料站给两人各有独立条目.
撤回走现有的合并撤销 (按存档建回被并掉的一方), 审核行记「已撤销」(之后查重与艺名合并不再把这两个名字并起来), 同一事务里:

- 合并后重新刮削写进保留那一位的、属于对方的资料页、外部编号、头像与字段撤掉;
- 建回那一位名下来源只署保留那一位的影片改挂过来.
"""

from __future__ import annotations

import uuid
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
from ...aggregate.actor_id_vote import stored_form
from ...aggregate.actor_identity import fold_number, identity_key
from ...aggregate.actor_site_ids import person_credits
from ...aggregate.actor_split import is_mixed_page, page_mark
from ...aggregate.merge_evidence import (
    misfiled,
    name_keys,
    separate_official_entries,
    written_groups,
    written_names,
)
from ...enums import ActorField
from ...lineage.guard import annotate_cast_films, lineage_entry, note_cast_links, note_changes
from ...utils.name_key import match_key
from ..actor_person import locked_fields_of
from ..actor_recheck import note_partner_recheck
from ..actor_trust_models import ActorTrustedSite
from ..library_version import library_version
from ..models import (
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
    MetadataActor,
)
from ..repo_types import ActorSourceArchive, FacetChange, FacetRename, MergeRecord, MetadataFacetChange
from .actor_field_reviews import RESTORED_BY_TRUST_KEY, UNMERGE_REVIEW_PREFIX
from .actor_protections import MANUAL_ID_KIND, manual_ids_of
from .base import acquire_write_lock
from .facet_dedup_reviews import FacetDedupReviewsRepoMixin
from .official_records import DMM_SITES

if TYPE_CHECKING:
    from ..repository import Repository

__all__ = ["RELINK_KIND", "UNMERGE_KIND", "ActorUnmergeRepoMixin", "MergeReversal", "MergeStuck"]

RELINK_KIND = "relink"
"""``actor_corrections``: 撤别名后一部片改挂到别人名下 (``target`` 番号); 还原即挂回原处, 之后不再自动改挂."""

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


@dataclass(frozen=True)
class MergeStuck:
    """依据不成立、程序却撤不了的自动合并 (已提一条待审交用户)."""

    review_id: int
    reason: str


class _CannotUndo(ValueError):
    """撤回途中发现状态对不上 (整个事务回滚)."""


async def _aliases(session: AsyncSession, actor_id: int) -> list[str]:
    rows = await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))
    return [str(n) for n in rows.all()]


async def _actor_named(session: AsyncSession, name: str) -> Actor | None:
    return (await session.exec(select(Actor).where(col(Actor.name) == name))).first()


def _locked_cast(film: Metadata) -> bool:
    return "actors" in (film.locked_fields or []) or "actors" in (film.user_locked_fields or [])


async def _move_film(
    session: AsyncSession, film: Metadata, source: Actor, target: Actor, old_names: set[str]
) -> tuple[int, bool] | None:
    """一部片从 ``source`` 改挂到 ``target``, 署名跟着改 (改动记入溯源). 返回 ``(原座次, 原来就挂着 target)``."""
    assert film.id is not None and source.id is not None and target.id is not None
    links = (await session.exec(select(MetadataActor).where(col(MetadataActor.metadata_id) == film.id))).all()
    link = next((row for row in links if row.actor_id == source.id), None)
    if link is None:
        return None
    position, there = link.position, any(row.actor_id == target.id for row in links)
    await note_cast_links(session, [film.id], before=True)  # (fork, Q336)
    await session.delete(link)
    await session.flush()
    if not there:
        session.add(MetadataActor(metadata_id=film.id, actor_id=target.id, position=position))
    before = list(film.actors or [])
    after = list(dict.fromkeys(target.name if n in old_names else n for n in before))
    film.actors = after
    session.add(film)
    await note_changes(session, {film.id: None}, {film.id: {"actors": after}}, {film.id: {"actors": before}})
    await annotate_cast_films(  # (fork, Q336)
        session,
        {
            film.id: {
                "renames": {n: target.name for n in before if n in old_names},
                "refs": {
                    "actor_id": source.id,
                    "new_actor_id": target.id,
                    "old_name": source.name,
                    "new_name": target.name,
                },
            }
        },
    )
    await note_cast_links(session, [film.id], before=False)  # (fork, Q336)
    return position, there


async def _file_unmerge_review(session: AsyncSession, target_id: int, name: str, sites: list[str], reason: str) -> None:
    """提一条 ``identity:unmerge:<被并的名字>`` 待审并提交; 这条已经提过 (不论结没结) 就不动."""
    field = UNMERGE_REVIEW_PREFIX + name
    asked = await session.exec(
        select(ActorFieldReview.id).where(
            col(ActorFieldReview.actor_id) == target_id, col(ActorFieldReview.field) == field
        )
    )
    if asked.first() is not None:
        return
    session.add(
        ActorFieldReview(
            actor_id=target_id,
            field=field,
            kind=ActorFieldReviewKind.CONFLICT,
            status=ActorFieldReviewStatus.PENDING,
            candidates={name: sites},
            reason=reason,
        )
    )
    await session.commit()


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
    reverted = await session.exec(
        select(ActorCorrection).where(
            col(ActorCorrection.actor_id) == actor.id,
            col(ActorCorrection.kind) == RELINK_KIND,
            col(ActorCorrection.reverted_at).is_not(None),
        )
    )
    # 用户撤销过的改挂不再做一遍 (因采信某站而连带还原的不算: 取消采信后照规则走)
    undone = {int(r.old_value["film"]) for r in reverted.all() if RESTORED_BY_TRUST_KEY not in (r.evidence or {})}
    for film in await _films_of(session, actor.id):
        written = written_names(film.raw)
        keys = name_keys(written)
        if film.id in undone or _locked_cast(film) or not keys & gone or keys & own:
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


def _foreign_pages(record: MergeRecord, entry: ActorSourceArchive, target: Actor) -> dict[str, dict[str, object]]:
    """保留那一位现在的页里, 要随撤回撤下的 (站 -> 页面记号): 与存档里对方那一页是同一页、且页面没写着保留那一位展示名的
    (写着她的页面说的可能就是她)."""
    assert record.actor_archive is not None
    before_raw: dict[str, Any] = record.actor_archive.target_row.get("raw") or {}
    theirs: dict[str, Any] = entry.row.get("raw") or {}
    shown = identity_key(target.name)
    found: dict[str, dict[str, object]] = {}
    for site, page in (target.raw or {}).items():
        source_page = theirs.get(site)
        if not isinstance(page, dict) or not isinstance(source_page, dict):
            continue
        mark = page_mark(site, source_page)
        old = before_raw.get(site)
        if not is_mixed_page([mark], site, page) or (isinstance(old, dict) and is_mixed_page([mark], site, old)):
            continue
        if shown in name_keys(n for n in (page.get("name"), *(page.get("aliases") or [])) if isinstance(n, str)):
            continue
        found[site] = mark
    return found


async def _strip_source_data(
    session: AsyncSession, record: MergeRecord, entry: ActorSourceArchive, target: Actor
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """合并之后重新刮削又写进保留那一位的对方资料撤掉; 返回 ``(撤下页面的记号, 撤下的东西)``."""
    assert record.actor_archive is not None and target.id is not None
    before = record.actor_archive.target_row
    before_raw: dict[str, Any] = before.get("raw") or {}
    theirs: dict[str, Any] = entry.row.get("raw") or {}
    raw: dict[str, Any] = dict(target.raw or {})
    urls: dict[str, Any] = dict(target.source_urls or {})
    found = _foreign_pages(record, entry, target)
    gone, marks = set(found), list(found.values())
    removed: dict[str, Any] = {"pages": {}, "ids": {}, "fields": {}, "images": [], "records": []}
    for site in found:
        old = before_raw.get(site)
        removed["pages"][site] = {
            "page": raw[site],
            "left": old,
            "url": urls.get(site),
            "left_url": (before.get("source_urls") or {}).get(site),
        }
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
    manual = manual_ids_of(
        (
            await session.exec(
                select(ActorCorrection).where(
                    col(ActorCorrection.actor_id) == target.id, col(ActorCorrection.kind) == MANUAL_ID_KIND
                )
            )
        ).all()
    )
    # 对方的编号: 合并前她行里记的, 加上撤下的页面给的 (合并后重刮才写进来的)
    foreign_pages = [entry.row, *(theirs[site] for site in gone)]
    for key, value in list(ids.items()):
        norm = normalize_id(key, value)
        given = {normalize_id(key, (page.get("provider_ids") or {}).get(key)) for page in foreign_pages}
        if norm is None or norm not in given or norm == normalize_id(key, old_ids.get(key)):
            continue
        if norm == normalize_id(key, manual.get(key)):  # 用户手填的编号不动
            continue
        if any(
            isinstance(page, dict) and normalize_id(key, (page.get("provider_ids") or {}).get(key)) == norm
            for site, page in raw.items()
            if site not in gone
        ):
            continue
        removed["ids"][key] = {"value": value, "left": old_ids.get(key)}
        if key in old_ids:
            ids[key] = removed["ids"][key]["left"] = stored_form(key, old_ids[key])
        else:
            ids.pop(key)

    sources = dict(target.field_sources or {})
    old_sources = before.get("field_sources") or {}
    locked = locked_fields_of(target)
    for key in _SCALARS:
        if sources.get(key) not in gone or ActorField(key) in locked:
            continue
        removed["fields"][key] = {
            "value": getattr(target, key),
            "left": before.get(key),
            "sources": {n: sources[n] for n in (key, basis_key(key)) if n in sources},
        }
        setattr(target, key, before.get(key))
        for name in (key, basis_key(key)):
            if name in old_sources:
                sources[name] = old_sources[name]
            else:
                sources.pop(name, None)
    foreign = set(entry.row.get("image_urls") or []) - set(before.get("image_urls") or [])
    if ActorField.IMAGE_URLS not in locked:
        removed["images"] = [u for u in target.image_urls or [] if u in foreign]
        target.image_urls = [u for u in target.image_urls or [] if u not in foreign]

    target.raw, target.source_urls, target.provider_ids, target.field_sources = raw, urls, ids, sources
    target.updated_at = datetime.now(UTC)
    session.add(target)
    if gone:
        mine = (col(ActorIdentityRecord.actor_id) == target.id, col(ActorIdentityRecord.site).in_(sorted(gone)))
        dropped = await session.exec(select(ActorIdentityRecord).where(*mine))
        removed["records"] = [r.model_dump(mode="json", exclude={"id"}) for r in dropped.all()]
        await session.exec(sqla_delete(ActorIdentityRecord).where(*mine))
    return marks, removed


async def revert_unmerge_in_session(session: AsyncSession, row: ActorCorrection, actor: Actor) -> list[str]:
    """把撤回合并时撤下的页面、编号、字段、头像和身份记录 (含采用记录) 放回; 混页标记随这条纠正还原而失效.

    撤下之后又被改过或锁定的不覆盖, 返回这些项. 建回的那一位与改挂回去的影片不动 (那是合并撤销本身)."""
    removed = row.old_value
    if not isinstance(removed, dict) or actor.id is None:
        return []
    kept: list[str] = []
    raw: dict[str, Any] = dict(actor.raw or {})
    urls: dict[str, Any] = dict(actor.source_urls or {})
    for site, item in (removed.get("pages") or {}).items():
        if raw.get(site) != item.get("left"):
            kept.append(f"页面 {site}")
            continue
        raw[site] = item["page"]
        if item.get("url") is not None and urls.get(site) == item.get("left_url"):
            urls[site] = item["url"]
    ids = dict(actor.provider_ids or {})
    for key, item in (removed.get("ids") or {}).items():
        if ids.get(key) != item.get("left"):
            kept.append(f"编号 {key}")
            continue
        ids[key] = item["value"]
    sources = dict(actor.field_sources or {})
    locked = locked_fields_of(actor)
    for key, item in (removed.get("fields") or {}).items():
        if ActorField(key) in locked or getattr(actor, key) != item.get("left"):
            kept.append(key)
            continue
        setattr(actor, key, item["value"])
        sources.update(item.get("sources") or {})
    images = list(actor.image_urls or [])
    if ActorField.IMAGE_URLS not in locked:
        actor.image_urls = [*images, *(u for u in removed.get("images") or [] if u not in images)]
    actor.raw, actor.source_urls, actor.provider_ids, actor.field_sources = raw, urls, ids, sources
    actor.updated_at = datetime.now(UTC)
    session.add(actor)
    for data in removed.get("records") or []:
        have = await session.exec(
            select(ActorIdentityRecord.id).where(
                col(ActorIdentityRecord.actor_id) == actor.id, col(ActorIdentityRecord.site) == data["site"]
            )
        )
        if have.first() is None:
            session.add(ActorIdentityRecord.model_validate({**data, "actor_id": actor.id}))
    return kept


@lineage_entry("actor_split_revert", decided_by="user")
async def revert_relink_in_session(session: AsyncSession, row: ActorCorrection, actor: Actor) -> str | None:
    """撤销一部片的改挂 (``RELINK_KIND``), 返回撤不了的原因."""
    old, new = row.old_value, row.new_value
    if not isinstance(old, dict) or not isinstance(new, dict) or actor.id is None:
        return "记录不完整"
    film = await session.get(Metadata, int(old["film"]))
    owner = await session.get(Actor, new.get("actor_id"))
    if film is None or film.id is None or owner is None:
        return "影片或改挂到的条目已不在"
    if _locked_cast(film):
        return "演员名单已被用户锁定"
    links = (await session.exec(select(MetadataActor).where(col(MetadataActor.metadata_id) == film.id))).all()
    link = next((r for r in links if r.actor_id == owner.id), None)
    if link is None:
        return "影片已不在改挂到的那位名下"
    await note_cast_links(session, [film.id], before=True)  # (fork, Q336)
    if not old.get("had"):
        await session.delete(link)
        await session.flush()
    if all(r.actor_id != actor.id for r in links):
        session.add(MetadataActor(metadata_id=film.id, actor_id=actor.id, position=old["position"]))
    before = list(film.actors or [])
    if before == new.get("actors"):
        after = list(old.get("actors") or [])
    elif old.get("had"):
        after = list(dict.fromkeys([*before, actor.name]))
    else:
        after = list(dict.fromkeys(actor.name if n == owner.name else n for n in before))
    film.actors = after
    session.add(film)
    await note_changes(session, {film.id: None}, {film.id: {"actors": after}}, {film.id: {"actors": before}})
    await annotate_cast_films(  # (fork, Q336) 改挂回去: 原因是改连接, 不是拆分
        session,
        {
            film.id: {
                "reason": "relink",
                "renames": {owner.name: actor.name},
                "refs": {
                    "actor_id": owner.id,
                    "new_actor_id": actor.id,
                    "old_name": owner.name,
                    "new_name": actor.name,
                    "actor_correction_id": row.id,
                },
            }
        },
    )
    await note_cast_links(session, [film.id], before=False)  # (fork, Q336)
    note_partner_recheck(session, [owner.id])
    return None


class ActorUnmergeRepoMixin(FacetDedupReviewsRepoMixin):
    async def _ask_before_unmerge(self, review_id: int, why: str) -> bool:
        """撤回会撤下用户采用过的页面、或用户认定可信的站时: 不自动撤回, 提一条待审. 返回是否这样处理了."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(FacetDedupReview, review_id)
            if review is None or review.status is not FacetDedupStatus.AUTO_MERGED:
                return False
            record = MergeRecord.model_validate(review.affected)
            if record.actor_archive is None or len(record.actor_archive.sources) != 1:
                return False
            entry = record.actor_archive.sources[0]
            target = await _actor_named(session, record.canonical)
            if target is None or target.id is None:
                return False
            sites = set(_foreign_pages(record, entry, target))
            adopted = await session.exec(
                select(ActorIdentityRecord).where(col(ActorIdentityRecord.actor_id) == target.id)
            )
            vouched = {r.site for r in adopted.all() if r.detail.get("adopted")}
            trusted = await session.exec(
                select(ActorTrustedSite.site).where(col(ActorTrustedSite.actor_id) == target.id)
            )
            theirs = sorted(sites & (vouched | set(trusted.all())))
            if not theirs:
                return False
            await _file_unmerge_review(
                session,
                target.id,
                str(entry.row.get("name") or ""),
                theirs,
                f"这次自动合并依据不成立 ({why}), 但撤回会撤下您采用过或认定可信的页面, 没有自动撤回. "
                "点保留即维持合并; 要撤回请到分类查重记录里撤销这次合并",
            )
            return True

    async def _ask_stuck(self, review_id: int, why: str, cause: str) -> None:
        """依据不成立却撤不了时提一条待审: 之后刮这位不再每次重试. 合并已不是自动合并状态 (别处撤过、改过) 时不提."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(FacetDedupReview, review_id)
            if review is None or review.status is not FacetDedupStatus.AUTO_MERGED:
                return
            record = MergeRecord.model_validate(review.affected)
            if record.actor_archive is None or len(record.actor_archive.sources) != 1:
                return
            target = await _actor_named(session, record.canonical)
            if target is None or target.id is None:
                return
            await _file_unmerge_review(
                session,
                target.id,
                str(record.actor_archive.sources[0].row.get("name") or ""),
                [],
                f"这次自动合并依据不成立 ({why}), 但程序撤不了: {cause}. "
                "点保留即维持合并; 要撤回请到分类查重记录里撤销 (有更晚的合并时先撤那一次)",
            )

    async def misfiled_merges(self, actor_id: int, *, min_films: int | None = None) -> list[tuple[int, str, str]]:
        """并进这位的自动合并里依据不成立的: ``(审核行 id, 被并的名字, 依据)``. 只读.

        ``min_films`` 默认取设置 ``actor_scraping.misfiled_merge_min_films``."""
        if min_films is None:
            min_films = self.actor_rules().misfiled_merge_min_films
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
            asked = set(  # 已经提过待审的 (撤回要动用户认过的页面): 等用户定, 不再自动撤
                (
                    await session.exec(
                        select(ActorFieldReview.field).where(
                            col(ActorFieldReview.actor_id) == actor_id,
                            col(ActorFieldReview.field).startswith(UNMERGE_REVIEW_PREFIX),
                        )
                    )
                ).all()
            )
            for row in rows:
                record = MergeRecord.model_validate(row.affected)
                if record.actor_archive is None or len(record.actor_archive.sources) != 1:
                    continue
                entry = record.actor_archive.sources[0]
                name = str(entry.row.get("name") or "")
                if not name or await _actor_named(session, name) is not None:  # 同名条目已另建, 建不回
                    continue
                if UNMERGE_REVIEW_PREFIX + name in asked:
                    continue
                assert row.id is not None
                if why := await _misfiled_merge(session, record, entry, actor, min_films):
                    out.append((row.id, name, why))
            return out

    @lineage_entry("actor_split")
    async def reverse_misfiled_merge(self, review_id: int, why: str) -> MergeReversal | MergeStuck | None:
        """撤回一次依据不成立的自动合并 (见模块说明). 撤不了 (规则又改过、之后又被并走、标准名对不上) 时提一条待审, 返回 ``MergeStuck``;
        要先问用户的、记录已不在的返回 ``None``."""
        found: dict[str, Any] = {}
        if await self._ask_before_unmerge(review_id, why):
            return None

        async def settle(session: AsyncSession, record: MergeRecord, review: FacetDedupReview) -> None:
            assert record.actor_archive is not None
            entry = record.actor_archive.sources[0]
            target = await _actor_named(session, record.canonical)
            source = await _actor_named(session, str(entry.row.get("name")))
            if target is None or source is None:  # 如合并时带改名, 撤销后标准名不再存在
                missing = record.canonical if target is None else str(entry.row.get("name"))
                raise _CannotUndo(f"撤销后找不到「{missing}」")
            assert target.id is not None and source.id is not None
            marks, removed = await _strip_source_data(session, record, entry, target)
            own = name_keys([source.name, *await _aliases(session, source.id)])
            theirs = name_keys([target.name, *await _aliases(session, target.id)]) - own
            # 合并撤销只改回名单与当时一模一样的片, 之后重刮过 (座次 / 名单变了) 的漏在这边: 合并前是对方的、
            # 现在至少两个独立来源组署对方、没有来源署保留那一位的, 改挂回对方
            mine = {c.metadata_id for c in record.changes if source.name in c.before}
            for film in await _films_of(session, target.id):
                if (
                    film.id in mine
                    and not _locked_cast(film)
                    and len(written_groups(film.raw, own)) >= 2
                    and not written_groups(film.raw, theirs)
                ):
                    await _move_film(session, film, target, source, {target.name})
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
                    old_value=removed,  # 撤下的东西: 按批次还原时放回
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
        except ValueError as exc:
            await self._ask_stuck(review_id, why, str(exc))
            return MergeStuck(review_id, str(exc))
        if undone is None or not found:
            return None
        return MergeReversal(review_id, found["restored_id"], found["change"], found["back"])

    async def films_naming_only(self, actor_id: int, theirs: Collection[str]) -> set[str]:
        """她名下来源只署 ``theirs`` (名字)、不署她任何名字的影片番号 (折叠后): 当不了两人重合的证据.

        名下各片写着的名字按库版本记着: 一对一对地查时同一位的影片只读一次."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return set()
            own = name_keys([actor.name, *await _aliases(session, actor_id)])
            others = name_keys(theirs) - own
            if not others:
                return set()
            version = library_version()
            cache: tuple[int, dict[int, list[tuple[str, set[str]]]]] | None = getattr(self, "_written_films", None)
            if cache is None or cache[0] != version:
                cache = self._written_films = (version, {})
            if (films := cache[1].get(actor_id)) is None:
                films = cache[1][actor_id] = [
                    (fold_number(f.number), name_keys(written_names(f.raw))) for f in await _films_of(session, actor_id)
                ]
        return {number for number, written in films if written & others and not written & own}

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
    async def relink_films_of_withdrawn_aliases(
        self, actor_id: int, names: Collection[str], *, batch_id: str | None = None
    ) -> list[FacetChange]:
        """撤掉别名 ``names`` 之后: 只靠这些名字挂在她名下的片重新认人. 来源署的其它名字恰好是另一位演员的展示名时改挂过去;
        认不出唯一一位的不动. 用户锁了演员名单的片不动. 每个改挂去处一份变化 (NFO 跟改用).

        每部改挂记一条纠正 (``RELINK_KIND``), 按批次还原时片回到原处; ``batch_id`` 是撤回那一批的批次号, 不给 (补做以前没做的) 另开一批."""
        moved: dict[str, list[MetadataFacetChange]] = {}
        old = ""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return []
            old = actor.name
            batch = batch_id or f"relink-{actor_id}-{uuid.uuid4().hex[:8]}"
            sites: dict[str, list[str]] = {}
            withdrawn = await session.exec(
                select(ActorCorrection).where(
                    col(ActorCorrection.actor_id) == actor_id,
                    col(ActorCorrection.kind) == "alias",
                    col(ActorCorrection.applied_by) == _WITHDRAWN_BY,
                    col(ActorCorrection.reverted_at).is_(None),
                )
            )
            for row in withdrawn.all():
                sites.setdefault(identity_key(row.target), []).extend((row.evidence or {}).get("sites") or [])
            for film, owner in await _stranded(session, actor, names):
                before = list(film.actors or [])
                seat = await _move_film(session, film, actor, owner, {actor.name})
                if seat is None:
                    continue
                assert film.id is not None
                await annotate_cast_films(session, {film.id: {"reason": "relink"}})  # (fork, Q336)
                note_partner_recheck(session, [owner.id])
                assert film.id is not None and owner.id is not None
                after = list(film.actors or [])
                written = name_keys(written_names(film.raw))
                session.add(
                    ActorCorrection(
                        batch_id=batch,
                        actor_id=actor_id,
                        kind=RELINK_KIND,
                        target=film.number,
                        old_value={"film": film.id, "position": seat[0], "had": seat[1], "actors": before},
                        new_value={"actor_id": owner.id, "actors": after},
                        reason="只靠撤掉的别名挂在她名下, 改挂到来源署的那一位",
                        evidence={"sites": sorted({s for key in written for s in sites.get(key, [])})},
                        applied_by=_WITHDRAWN_BY,
                    )
                )
                change = MetadataFacetChange(metadata_id=film.id, before=before, after=after)
                moved.setdefault(owner.name, []).append(change)
            await session.commit()
        return [_renamed(old, new, changes) for new, changes in moved.items()]

    async def relink_correction_ids(
        self, *, batch_id: str | None = None, actor_id: int | None = None, site: str | None = None
    ) -> list[int]:
        """没还原的改挂纠正行 (按批次, 或按演员与来源站): 还原前先取, 还原后交给 ``relink_revert_changes``."""
        where = [col(ActorCorrection.kind) == RELINK_KIND, col(ActorCorrection.reverted_at).is_(None)]
        if batch_id is not None:
            where.append(col(ActorCorrection.batch_id) == batch_id)
        if actor_id is not None:
            where.append(col(ActorCorrection.actor_id) == actor_id)
        async with self._session() as session:
            rows = (await session.exec(select(ActorCorrection).where(*where))).all()
        return [
            r.id for r in rows if r.id is not None and (site is None or site in (r.evidence or {}).get("sites", []))
        ]

    async def relink_revert_changes(self, correction_ids: Collection[int]) -> list[FacetChange]:
        """``correction_ids`` 里这次确实还原了的改挂: NFO 里的名字要怎么改回."""
        if not correction_ids:
            return []
        moved: dict[tuple[int, int], list[int]] = {}
        out: list[FacetChange] = []
        async with self._session() as session:
            rows = await session.exec(
                select(ActorCorrection).where(
                    col(ActorCorrection.id).in_(list(correction_ids)), col(ActorCorrection.reverted_at).is_not(None)
                )
            )
            for row in rows.all():
                key = (int(row.new_value["actor_id"]), row.actor_id)
                moved.setdefault(key, []).append(int(row.old_value["film"]))
            for (owner_id, actor_id), films in moved.items():
                owner, actor = await session.get(Actor, owner_id), await session.get(Actor, actor_id)
                if owner is None or actor is None:
                    continue
                changes = [MetadataFacetChange(metadata_id=i, before=[owner.name], after=[actor.name]) for i in films]
                out.append(_renamed(owner.name, actor.name, changes))
        return out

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
