import contextlib
import json
import unicodedata
from collections.abc import AsyncGenerator, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, Unpack, cast

from sqlalchemy import String, asc, exists, func, or_, text
from sqlalchemy import cast as sa_cast
from sqlalchemy import delete as sqla_delete
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import Select

from ...aggregate.actor_identity import (
    FilmCast,
    FilmRefs,
    build_film_refs,
    cast_list_keys,
    identity_key,
    listed_apart,
    source_group,
)
from ...aggregate.actor_merge import (
    FEMALE_ONLY_ACTOR_SITES,
    GenderEvidence,
    film_gender_labels,
    name_keys,
    site_group,
)
from ...aggregate.actor_second_evidence import PairCast
from ...aggregate.rescue import ESTABLISHED_MIN_FILMS, NOT_ENOUGH_ALONE_GROUPS, CostarReason
from ...aggregate.stale import current_sources
from ...crawlers.parsing import fold_number
from ...enums import ActorField, ActorGender, SiteName
from ...parsing.actor_name import split_actor_aliases
from ...parsing.placeholder import is_placeholder
from ...undo import BATCH_SIZE, Recorder, new_batch, recording, referencing, staged  # (fork)
from ...utils.collections import unique_ids
from ...utils.name_key import match_key
from ...utils.name_variants import has_kana, kana_key
from ...utils.text import normalize_long_text
from ..actor_lookup import (
    build_actor_lookup_names,
    find_actors_like_name,
    holders_are_one_person,
    list_actor_aliases,
    lookup_actors_by_name,
    same_person_by_site_ids,
)
from ..actor_person import (
    actor_to_aggregated,
    apply_aggregated_to_actor,
    filter_locked_person_data,
    locked_fields_of,
)
from ..models import (
    FAVORITE_FACET_ENTITIES,
    SCRAPE_FACET_KINDS,
    Actor,
    ActorAlias,
    ActorCorrection,
    ActorIdentityRecord,
    ActorSortField,
    ActorUserTag,
    Comment,
    CostarRecord,
    CostarStatus,
    Director,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleOrigin,
    FacetSortField,
    Metadata,
    MetadataActor,
    MetadataUserTag,
    Publisher,
    Series,
    SortOrder,
    Studio,
    Tag,
    Task,
    TaskStatus,
    TaskType,
    UserTag,
    metadata_not_discarded,
)
from ..orphan_requests import request_orphan_sweep  # (fork)
from ..raw_archive import REASON_ACTOR_CLEARED, archive_raw_changes
from ..repo_types import (
    ActorBrowseItem,
    ActorBrowseParams,
    ActorPersonFields,
    CommentUpdates,
    FacetBatchResult,
    FacetChange,
    FacetGroupDraft,
    FacetItem,
    FacetRename,
    MetadataFacetChange,
    UserTagLinkAction,
    UserTagLinkResult,
    UserTagScope,
    UserTagUpdates,
    WriteMode,
    _utcnow,
)
from .actor_browse import browse_actors
from .actor_field_reviews import (
    ActorCorrectionDraft,
    ActorCorrectionResult,
    apply_corrections_in_session,
    record_manual_ids,
)
from .actor_overview import delete_overview_records
from .actor_page_claims import not_fill_only
from .actor_protections import MANUAL_ID_KIND
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .costars import NFO_SOURCE, actor_has_profile, is_among, page_added_names

if TYPE_CHECKING:  # (fork)
    from ..repository import Repository
from .facet_helpers import (
    LINK_FACETS,
    SCALAR_FACETS,
    _load_facet_values_by_ids,
    _load_named_sources,
    add_one_actor_alias,
    any_entity_exists,
    apply_user_tags_to_actors,
    apply_user_tags_to_metadata,
    delete_link_facets,
    delete_scalar_facets,
    film_ids_with_unlinked_actor_names,
    gender_source_confirmed,
    get_facet,
    list_facets,
    list_user_tag_marked_ids,
    merge_link_facets,
    merge_scalar_facets,
    normalize_names,
    purge_user_tag_links,
    relink_unlinked_actor_films,
    remove_one_actor_alias,
    rename_link_facet,
    rename_scalar_facet,
    replace_actor_aliases,
    set_facets_favorite,
)
from .facet_link_check import FacetLinkMismatch, find_facet_link_mismatches
from .facet_rename_record import (  # (fork)
    FACET_TABLES,
    RENAME_KIND,
    RenameScope,
    add_changes,
    add_translation_follow,
    entity_name,
    films_of,
    roll_back,
)
from .facet_rename_record import (
    snapshot as rename_snapshot,
)
from .review_record import ALIASES_ACTION, REVIEW_ACTOR, open_adoption, reviewing  # (fork)
from .undoable import capture_links, in_recorded_batches, note_new_links


def _snapshot_stale(raw: Mapping[str, object] | None, site: str, stale_before: datetime) -> bool:
    snapshot = (raw or {}).get(site)
    stamp = snapshot.get("fetched_at") if isinstance(snapshot, dict) else None
    if not isinstance(stamp, str):
        return True
    try:
        taken = datetime.fromisoformat(stamp)
    except ValueError:
        return True
    return taken.replace(tzinfo=taken.tzinfo or stale_before.tzinfo) < stale_before


async def _rows_by_names[T: Actor | Director | Tag | Studio | Publisher | Series](
    session: AsyncSession, model: type[T], names: Sequence[str]
) -> list[T]:
    """按 UNIQUE 展示名批量取回; 空名单不发 ``IN ()``."""
    unique = list(dict.fromkeys(n for n in names if n))
    if not unique:
        return []
    return list((await session.exec(select(model).where(col(model.name).in_(unique)))).all())


async def _ensure_user_tags_once(session: AsyncSession, names: Sequence[str]) -> tuple[list[UserTag], int]:
    """一次尝试: 按名称取回已存在的行, 其余插入; 撞唯一索引由调用方回滚重试. 不提交."""
    existing = {
        row.name: row for row in (await session.exec(select(UserTag).where(col(UserTag.name).in_(names)))).all()
    }
    created = 0
    for name in names:
        if name in existing:
            continue
        tag = UserTag(name=name)
        session.add(tag)
        existing[name] = tag
        created += 1
    await session.flush()
    tags = [existing[name] for name in names]
    return tags, created


_CAST_HIT_FILMS = 60
"""影片侧证据最多读这位演员的几部影片 (按发行日倒序): 每部要读一份 ``raw``; 更多的影片作品重合本来就够核对."""
_ACTOR_FIELD_NAMES = frozenset(str(field) for field in ActorField)


class _CastEvidence(NamedTuple):
    """(fork) ``_film_cast_hits`` 的结果, 各项见 ``FilmRefs`` 的同名字段."""

    hits: tuple[tuple[str, tuple[str, ...]], ...] = ()
    candidates: tuple[tuple[str, tuple[str, ...]], ...] = ()
    together: frozenset[str] = frozenset()
    official: frozenset[str] = frozenset()
    listed: tuple[tuple[str, tuple[str, ...]], ...] = ()


LINKED_CAST_SITES = frozenset({"dmm", "r18dev", "wayback_dmm", "mgstage", "wayback_mgstage"})
"""(fork) 出演栏里每个名字都链到那位演员的站 (解析器只取链接文字 / 女优条目), 点进去看得出名字代表谁 (用户 12-28)."""


def _linked_costars(site: str, entries: Sequence[object], own: Collection[str]) -> set[str]:
    """(fork) 一份名单里与她并列、且两边都带演员链接 (``LINKED_CAST_SITES``) 或站内演员编号的别的名字 (身份比对键). 她那一格没有
    链接时为空; 与她同一个编号的是她本人的另一种写法."""
    mine_ids: set[object] = set()
    others: list[tuple[str, object]] = []
    listed_her = False
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str):
            continue
        person_id = entry.get("source_person_id")
        if not person_id and site not in LINKED_CAST_SITES:
            continue
        head, aliases = split_actor_aliases(entry["name"])
        key = identity_key(entry["name"])
        if key in own or (aliases and any(identity_key(n) in own for n in (head, *aliases))):
            listed_her = True
            mine_ids.add(person_id)
        elif key:
            others.append((key, person_id))
    if not listed_her:
        return set()
    return {key for key, person_id in others if not person_id or person_id not in mine_ids}


def _sorted_hits(hits: Mapping[str, Collection[str]]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple((key, tuple(sorted(numbers))) for key, numbers in sorted(hits.items()))


_EVIDENCE_FETCH_SIZE = 200
GENDER_AWARE_SITES = frozenset({"javdb", "avbase", "r18dev", "avwiki_perfect", "minnano_film", "theporndb"})
"""(fork) 影片名单里分得出性别的来源 (能分别标男 / 女); 其余来源 (wayback_dmm 等) 名单一律默认标女, 它们的「女」不当证据."""


def _merge_written_locks(locked: set[ActorField], field_names: Collection[str]) -> list[str]:
    """MANUAL 写入: 把本次写入的可锁字段并入锁定集, 按枚举声明序输出."""
    written = {ActorField(name) for name in field_names if name in _ACTOR_FIELD_NAMES}
    return [str(field) for field in ActorField if field in locked | written]


async def _apply_actor_updates(
    session: AsyncSession, actor: Actor, updates: ActorPersonFields, *, mode: WriteMode
) -> None:
    """就地应用人物字段; ``MANUAL`` 时把写入字段并入锁定集. 提交由调用方负责."""
    if "aliases" in updates:
        await replace_actor_aliases(session, actor, updates["aliases"])
    if "gender" in updates:
        actor.gender = updates["gender"]
    if "birthday" in updates:
        actor.birthday = updates["birthday"]
    if "birthplace" in updates:
        actor.birthplace = updates["birthplace"]
    if "height" in updates:
        actor.height = updates["height"]
    if "bust" in updates:
        actor.bust = updates["bust"]
    if "waist" in updates:
        actor.waist = updates["waist"]
    if "hip" in updates:
        actor.hip = updates["hip"]
    if "cup" in updates:
        actor.cup = updates["cup"]
    if "overview" in updates:
        actor.overview = normalize_long_text(updates["overview"])
    if "tagline" in updates:
        actor.tagline = updates["tagline"]
    if "image_urls" in updates:
        actor.image_urls = updates["image_urls"]
    if "provider_ids" in updates:
        if mode is WriteMode.MANUAL:
            record_manual_ids(session, actor, updates["provider_ids"])
        actor.provider_ids = updates["provider_ids"] or {}
    if "source_urls" in updates:
        actor.source_urls = updates["source_urls"]
    if "field_sources" in updates:
        actor.field_sources = updates["field_sources"]
    if "raw" in updates:
        archive_raw_changes(kind="actor", subject_id=actor.id, subject=actor.name, old=actor.raw, new=updates["raw"])
        actor.raw = updates["raw"]
    if mode is WriteMode.MANUAL:
        actor.locked_fields = _merge_written_locks(locked_fields_of(actor), updates.keys())
    actor.updated_at = _utcnow()
    session.add(actor)


async def _delete_identity_records(session: AsyncSession, actor_ids: Sequence[int]) -> None:
    """清空人物档案时一并删掉这些演员第二层的身份判定: 对应的快照已清空, 留着会在之后合并进别的演员、该站不在场时被当成锚
    (也影响共演判定). 一条 ``DELETE ... WHERE actor_id IN (...)``, 批量清空不逐条删."""
    if actor_ids:
        await session.exec(sqla_delete(ActorIdentityRecord).where(col(ActorIdentityRecord.actor_id).in_(actor_ids)))
        # 手工写的编号也一起清空了: 以后站点写进来的同一个值不再算手填的
        await session.exec(
            sqla_delete(ActorCorrection).where(
                col(ActorCorrection.actor_id).in_(actor_ids), col(ActorCorrection.kind) == MANUAL_ID_KIND
            )
        )


async def _clear_person_fields(session: AsyncSession, actor: Actor) -> None:
    """就地清空人物档案并解除全部锁 (保留 ``name`` / ``gender``); 提交由调用方负责.

    ``field_sources`` 与 ``raw`` 一并清空: 残留来源指向空值, 而旧快照会在下次刮削被原样写回.
    """
    await replace_actor_aliases(session, actor, [])
    actor.birthday = None
    actor.birthplace = None
    actor.height = None
    actor.bust = None
    actor.waist = None
    actor.hip = None
    actor.cup = None
    actor.overview = None
    await delete_overview_records(session, [actor.id] if actor.id is not None else [])
    actor.tagline = None
    actor.image_urls = []
    actor.provider_ids = {}
    actor.source_urls = {}
    actor.field_sources = {}
    # 清空前先把各站快照归档: 重刮拿不回已下架来源的资料.
    archive_raw_changes(
        kind="actor", subject_id=actor.id, subject=actor.name, old=actor.raw, new={}, reason=REASON_ACTOR_CLEARED
    )
    actor.raw = {}
    actor.locked_fields = []
    actor.updated_at = _utcnow()
    session.add(actor)


async def _film_names(session: AsyncSession, kind: FacetKind, films: Sequence[int]) -> dict[int, list[str]]:
    """(fork) 这些影片里本类分类现在的取值."""
    values = await _load_facet_values_by_ids(session, films)
    return {film: values[film].names(kind) for film in films if film in values}


def _clear_record(actors: Sequence[Actor], batch: str | None) -> dict[str, Any]:
    """(fork) 清空人物资料的撤销记录抬头."""
    names = [a.name for a in actors]
    title = (
        f"清空演员资料: {names[0]}"
        if len(names) == 1
        else f"批量清空演员资料 {len(names)} 人 ({'、'.join(names[:3])} 等)"
    )
    return {
        "kind": "actor_clear",
        "title": title,
        "action": "clear_actor_person",
        "entity": "actors",
        "entity_id": actors[0].id if len(actors) == 1 else None,
        "batch": batch,
    }


@asynccontextmanager
async def _recording_aliases(session: AsyncSession, actor_id: int, record: bool) -> AsyncGenerator[None]:
    """(fork) 正常走完才提交. ``record`` 且这位演员还有没放回的「是同一人」确认 (``open_adoption``) 时, 别名行的变化记进修改记录
    (批次同那次确认); 撤销确认时, 确认之后各次记下的别名变化按时间倒序一起退回 (``UndoRepoMixin._restore_adoption``).

    要不要记按演员在修改记录里查, 不靠任务载荷带批次号: 哪条任务 (确认排的、并进去的、派生的) 来写都一样记,
    确认放回之后就查不到, 不用去清排着的任务. 调用方须已取得写锁: 查询与放回都在写锁下, 放回提交之后写的一定查不到."""
    adoption = await open_adoption(session, actor_id) if record else None
    if adoption is None:
        yield
        await session.commit()
        return
    async with reviewing(session, REVIEW_ACTOR, batch=adoption.batch, action=ALIASES_ACTION) as keep:
        await keep.watch_aliases(actor_id)
        yield
        await keep.commit(f"确认同一人之后并进的别名: 演员 {actor_id}", "actors", actor_id)


async def _write_actor_person(session: AsyncSession, actor: Actor) -> Actor | None:
    """``save_actor`` 的字段部分: 锁定字段保留库内值, 原始快照变化归档; 演员不存在返回 ``None``."""
    db = await session.get(Actor, actor.id)
    if db is None:
        return None
    data = actor_to_aggregated(actor)
    locked = locked_fields_of(db)
    if locked:
        data = filter_locked_person_data(data, locked=locked, current=actor_to_aggregated(db))
    archive_raw_changes(kind="actor", subject_id=db.id, subject=db.name, old=db.raw, new=data.raw)
    apply_aggregated_to_actor(db, data)
    db.updated_at = _utcnow()
    session.add(db)
    return db


_FACET_LABELS = {
    FacetKind.ACTOR: "演员",
    FacetKind.DIRECTOR: "导演",
    FacetKind.TAG: "标签",
    FacetKind.USER_TAG: "用户标签",
    FacetKind.STUDIO: "片商",
    FacetKind.PUBLISHER: "发行商",
    FacetKind.SERIES: "系列",
}


class FacetsRepoMixin(RepositoryMixinBase):
    async def resolve_metadata_facet_ids(
        self, meta: Metadata
    ) -> tuple[
        dict[str, int],
        dict[str, ActorGender],
        dict[str, int],
        dict[str, int],
        int | None,
        int | None,
        int | None,
    ]:
        """名称 → 分类实体 id; 演员额外带已装入行上的 gender. 未投影的名称不出现."""
        async with self._session() as session:
            actor_ids: dict[str, int] = {}
            actor_genders: dict[str, ActorGender] = {}
            for row in await _rows_by_names(session, Actor, normalize_names(meta.actors)):
                if row.id is not None:
                    actor_ids[row.name] = row.id
                    actor_genders[row.name] = row.gender
            director_ids = {
                row.name: row.id
                for row in await _rows_by_names(session, Director, normalize_names(meta.directors))
                if row.id is not None
            }
            tag_ids = {
                row.name: row.id
                for row in await _rows_by_names(session, Tag, normalize_names(meta.tags))
                if row.id is not None
            }
            studio = (await _rows_by_names(session, Studio, [meta.studio] if meta.studio else []))[:1]
            publisher = (await _rows_by_names(session, Publisher, [meta.publisher] if meta.publisher else []))[:1]
            series = (await _rows_by_names(session, Series, [meta.series] if meta.series else []))[:1]
            return (
                actor_ids,
                actor_genders,
                director_ids,
                tag_ids,
                studio[0].id if studio else None,
                publisher[0].id if publisher else None,
                series[0].id if series else None,
            )

    async def list_facets(
        self,
        kind: FacetKind,
        search: str | None = None,
        favorite: bool | None = None,
        offset: int = 0,
        limit: int = 50,
        sort_by: FacetSortField = FacetSortField.NAME,
        order: SortOrder = SortOrder.ASC,
    ) -> tuple[list[FacetItem], int]:
        async with self._session() as session:
            return await list_facets(
                session,
                kind,
                search=search,
                favorite=favorite,
                offset=offset,
                limit=limit,
                sort_by=sort_by,
                order=order,
            )

    async def set_facets_favorite(
        self, kind: FacetKind, facet_ids: Sequence[int], is_favorite: bool, *, batch: str | None = None
    ) -> FacetBatchResult:
        """整体赋值一批分类的收藏位; 分类不支持收藏抛 ``ValueError``. (fork) 只记改了的行, 可整批放回."""
        entity = FAVORITE_FACET_ENTITIES.get(kind)
        ids = unique_ids(facet_ids)
        if entity is None or not ids:
            async with self._write_session() as session:
                return await set_facets_favorite(session, kind, ids, is_favorite)

        async def change(session: AsyncSession, rec: Recorder, part: Sequence[int]) -> FacetBatchResult:
            await rec.capture(str(entity.__tablename__), part)
            return await set_facets_favorite(session, kind, part, is_favorite)

        results = await in_recorded_batches(
            self._write_session,
            ids,
            change,
            kind="facet_favorite",
            title="批量收藏分类" if is_favorite else "批量取消收藏分类",
            action="favorite" if is_favorite else "unfavorite",
            entity=FACET_TABLES[kind],
            batch=batch,
        )
        return FacetBatchResult(*(sum(column) for column in zip(*results, strict=True)))

    async def get_facet(self, kind: FacetKind, facet_id: int) -> FacetItem | None:
        async with self._session() as session:
            return await get_facet(session, kind, facet_id)

    async def get_actor(self, actor_id: int) -> Actor | None:
        async with self._session() as session:
            return await session.get(Actor, actor_id)

    async def get_actor_names(self, actor_ids: Sequence[int]) -> dict[int, str]:
        """不存在的 id 不出现在结果中."""
        ids = list(dict.fromkeys(int(i) for i in actor_ids if i))
        if not ids:
            return {}
        async with self._session() as session:
            rows = (await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(ids)))).all()
            return {int(i): str(n) for i, n in rows if i is not None}

    async def list_actor_ids_needing_scrape(
        self, *, failed_retry_after: timedelta, now: datetime, scraped_within: timedelta
    ) -> list[int]:
        """没有任何资料站快照 (sougouwiki 的艺名核对快照不算) 且没有「已安排过」的 ACTOR_SCRAPE 任务的演员 id.

        启动兜底扫描用: 新建演员的入队若曾失败 / 被开关挡住, 这类演员永远没人补排. 「已安排过」指有 QUEUED、RUNNING、
        DONE 的任务 (任务状态里没有 CANCELLED, 取消的任务被删除); 只有 FAILED 任务的演员, 最后一次失败距今超过
        ``failed_retry_after`` 才重排. 这样所有站都没资料的演员 (任务 DONE) 不会每次启动都重排.
        (fork) 一条任务记录都没有 (清掉了) 时看 ``last_scraped_at``: 不满 ``scraped_within`` 的不排.
        """
        async with self._session() as session:
            actor_id = func.json_extract(col(Task.payload), "$.actor_id")
            task_rows = (
                await session.exec(
                    select(actor_id, col(Task.status), col(Task.finished_at)).where(
                        col(Task.type) == TaskType.ACTOR_SCRAPE, actor_id.is_not(None)
                    )
                )
            ).all()
            blocked: set[int] = set()
            last_failure: dict[int, datetime] = {}
            for raw_id, status, finished_at in task_rows:
                if not isinstance(raw_id, int):
                    continue
                if status is TaskStatus.FAILED:
                    if finished_at is not None:
                        last_failure[raw_id] = max(finished_at, last_failure.get(raw_id, finished_at))
                    else:
                        blocked.add(raw_id)
                else:
                    blocked.add(raw_id)
            for failed_id, at in last_failure.items():
                if now.replace(tzinfo=None) - at.replace(tzinfo=None) <= failed_retry_after:
                    blocked.add(failed_id)
            rows = (
                await session.exec(select(Actor.id, Actor.name, Actor.last_scraped_at).order_by(col(Actor.id)))
            ).all()
            candidates = [
                int(i)
                for i, name, scraped_at in rows
                if i is not None
                and i not in blocked
                and not (  # (fork) 任务记录清掉了, 但近期刮过
                    i not in last_failure
                    and scraped_at is not None
                    and now.replace(tzinfo=None) - scraped_at.replace(tzinfo=None) < scraped_within
                )
                and not is_placeholder(name)  # (Q236) 占位名 (``-`` 等) 不是人, 不排
            ]
            # (fork) 快照在库里判, 不把全部演员的 raw 读进来; 只查过了上面条件的.
            no_profile = text("NOT EXISTS (SELECT 1 FROM json_each(actors.raw) WHERE key != 'sougouwiki')")
            found: set[int] = set()
            for batch in chunks(candidates):
                ids = await session.exec(select(Actor.id).where(col(Actor.id).in_(batch), no_profile))
                found.update(int(i) for i in ids.all() if i is not None)
        return [i for i in candidates if i in found]

    async def get_actors(self, actor_ids: Sequence[int]) -> list[Actor]:
        """按 ID 保序批量查; 不存在的 id 不出现."""
        ids = unique_ids(actor_ids)
        if not ids:
            return []
        by_id: dict[int, Actor] = {}
        async with self._session() as session:
            for start in range(0, len(ids), 500):
                chunk = ids[start : start + 500]
                rows = (await session.exec(select(Actor).where(col(Actor.id).in_(chunk)))).all()
                by_id.update({int(actor.id): actor for actor in rows if actor.id is not None})
        return [by_id[actor_id] for actor_id in ids if actor_id in by_id]

    async def get_actor_aliases_map(self, actor_ids: Sequence[int] | None = None) -> dict[int, list[str]]:
        """按 actor_id 分组的别名; ``None`` 取全表, 否则按 500 个 id 分批查."""
        rows: list[tuple[int, str]] = []
        async with self._session() as session:
            if actor_ids is None:
                stmt = select(ActorAlias.actor_id, ActorAlias.name).order_by(
                    col(ActorAlias.actor_id), col(ActorAlias.position), col(ActorAlias.id)
                )
                rows = [(int(actor_id), str(name)) for actor_id, name in (await session.exec(stmt)).all()]
            else:
                ids = unique_ids(actor_ids)
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    stmt = (
                        select(ActorAlias.actor_id, ActorAlias.name)
                        .where(col(ActorAlias.actor_id).in_(chunk))
                        .order_by(col(ActorAlias.actor_id), col(ActorAlias.position), col(ActorAlias.id))
                    )
                    rows.extend((int(actor_id), str(name)) for actor_id, name in (await session.exec(stmt)).all())
        out: dict[int, list[str]] = {}
        for actor_id, name in rows:
            out.setdefault(actor_id, []).append(name)
        return out

    async def list_protected_names(self) -> tuple[list[str], list[str], list[str]]:
        """翻译时要原样保留的库内名字 ``(演员展示名, 片商 / 发行商 / 系列名, 演员别名)``. 去重, 不保证顺序;
        后两组与前面重复的名字只留在靠前的一组."""
        async with self._session() as session:
            actors = {str(n) for n in (await session.exec(select(col(Actor.name)))).all() if n}
            orgs: set[str] = set()
            for stmt in (select(col(Studio.name)), select(col(Publisher.name)), select(col(Series.name))):
                orgs.update(str(n) for n in (await session.exec(stmt)).all() if n)
            aliases = {str(n) for n in (await session.exec(select(col(ActorAlias.name)))).all() if n}
        orgs -= actors
        return list(actors), list(orgs), list(aliases - actors - orgs)

    async def get_actors_by_names(self, names: Sequence[str]) -> list[Actor]:
        """按展示名批量查; 不存在的名字不出现."""
        unique = list(dict.fromkeys(n for n in names if n))
        if not unique:
            return []
        async with self._session() as session:
            stmt = select(Actor).where(col(Actor.name).in_(unique))
            return list((await session.exec(stmt)).all())

    async def get_actor_genders(self, names: Sequence[str]) -> dict[str, ActorGender]:
        """写 NFO 用的名字 → 性别: 展示名命中且性别已知取该值; 否则按别名找, 命中的实体性别全是男才记为男.

        只给「能确定」的结果 (别名重名且性别不一致、没有命中时不出现), 调用方对缺失的名字照旧保留.
        """
        unique = list(dict.fromkeys(n for n in names if n))
        if not unique:
            return {}
        out: dict[str, ActorGender] = {}
        async with self._session() as session:
            for name in unique:
                found = await lookup_actors_by_name(session, name)
                if not found:
                    continue
                if found[0].name == name and found[0].gender != ActorGender.UNKNOWN:
                    out[name] = found[0].gender
                elif found[0].name == name and len(found) == 1:
                    out[name] = ActorGender.UNKNOWN
                elif all(actor.gender == ActorGender.MALE for actor in found):
                    out[name] = ActorGender.MALE
        return out

    async def get_film_actor_genders(self, metadata: Metadata) -> dict[str, ActorGender]:
        """写 NFO 与渲染路径模板用的性别表 (「只收女演员」): 演员库的性别, 再把演员库里性别未定、但有正面男性证据的人记为男.

        判断只用于写出, 不写回演员库. 证据口径见 ``actor_gender_evidence``: 没有证据的人照写.
        """
        return (await self.get_films_actor_genders([metadata]))[metadata.id or 0]

    async def actor_male_names(self, names: Sequence[str]) -> set[str]:
        """名字里有男性证据的 (只读; 口径同 ``get_films_actor_genders``): 演员库性别为男, 或性别未定而来源明确标男且没有任何女性证据.

        旧 NFO 导入的最终演员名单「只收女演员」用; 没有证据的名字不在结果里 (照留).
        """
        unique = list(dict.fromkeys(n for n in names if n))
        base = await self.get_actor_genders(unique)
        undecided = [n for n in unique if base.get(n) not in (ActorGender.MALE, ActorGender.FEMALE)]
        evidence = await self.actor_gender_evidence(undecided)
        return {n for n in unique if base.get(n) == ActorGender.MALE} | {
            n for n, found in evidence.items() if found.is_male
        }

    async def costar_male_names(self, names: Sequence[str]) -> set[str]:
        """(fork) 共演候选里按跨影片证据判为男优的名字 (只读): ``actor_male_names`` 判男的, 加上这一种 ——
        别的影片里分得出性别的来源 (``GENDER_AWARE_SITES``) 明确标男、没有分得出性别的来源标过女, 只有不分性别的来源 (wayback_dmm 等, 名单一律标女)
        标女的 (``大沢真司（中沢真）``: javdb 在 4 部片里标男, wayback_dmm 只是默认标女). 库里实体已是女性的不算."""
        unique = list(dict.fromkeys(n for n in names if n))
        if not unique:
            return set()
        males = await self.actor_male_names(unique)
        base = await self.get_actor_genders(unique)
        rest = [n for n in unique if n not in males and base.get(n) != ActorGender.FEMALE]
        if not rest:
            return males
        index: dict[str, set[str]] = {}
        for name in rest:
            for key in name_keys(name):
                index.setdefault(key, set()).add(name)
        aware_male: dict[str, int] = {}
        aware_female: set[str] = set()
        terms = {p for n in rest for p in (n, *split_actor_aliases(n)[0:1], *split_actor_aliases(n)[1])}
        async with contextlib.aclosing(self._films_mentioning(terms)) as films:
            async for _number, raw in films:
                for site, label, gender in film_gender_labels(raw):
                    if site.split(":", 1)[0] not in GENDER_AWARE_SITES:
                        continue
                    for name in {n for key in name_keys(label) for n in index.get(key, ())}:
                        if gender == ActorGender.MALE:
                            aware_male[name] = aware_male.get(name, 0) + 1
                        elif gender == ActorGender.FEMALE:
                            aware_female.add(name)
        return males | {n for n in rest if aware_male.get(n) and n not in aware_female}

    async def get_films_actor_genders(self, metas: Sequence[Metadata]) -> dict[int, dict[str, ActorGender]]:
        """``get_film_actor_genders`` 的批量版: metadata id → 名字 → 性别; 整批一起查证据."""
        names = list(dict.fromkeys(n for meta in metas for n in meta.actors if n))
        base = await self.get_actor_genders(names)
        undecided = [n for n in names if base.get(n) not in (ActorGender.MALE, ActorGender.FEMALE)]
        evidence = await self.actor_gender_evidence(undecided)
        males = {name for name, found in evidence.items() if found.is_male}
        out: dict[int, dict[str, ActorGender]] = {}
        for meta in metas:
            genders = {n: base[n] for n in meta.actors if n in base}
            genders.update({n: ActorGender.MALE for n in meta.actors if n in males})
            out[meta.id or 0] = genders
        return out

    async def actor_gender_evidence(self, names: Sequence[str]) -> dict[str, GenderEvidence]:
        """名字 → 性别证据 (只读). 只认来源明确说出的性别, 不从「没被列出」推断.

        - 演员库实体 (展示名或别名命中的全部实体, 歧义也算): 任一实体性别为女、有三围 / 罩杯、有只收女优站的快照,
          或资料快照标女 → 女性证据; 命中的实体全都标男 (性别为男或资料快照标男) → 男性证据.
        - 全库影片的站点快照 (不含旧 NFO): 按名字写法对上 (规范名与括号别名, 全半角不计) 且标男 → 男性证据;
          名字本身或命中实体的任一展示名 / 别名被标女 → 女性证据.
        调用方按 ``GenderEvidence.is_male`` 判男: 有男性证据且没有任何女性证据. 演员库里已有女性证据的名字不再查影片快照
        (结论已定), 其证据只列演员库部分.
        """
        unique = list(dict.fromkeys(n for n in names if n))
        evidence = {n: GenderEvidence() for n in unique}
        if not unique:
            return evidence
        hits: dict[str, set[int]] = {n: set() for n in unique}
        actors: dict[int, Actor] = {}
        async with self._session() as session:
            for batch in chunks(unique):
                for actor in (await session.exec(select(Actor).where(col(Actor.name).in_(batch)))).all():
                    assert actor.id is not None
                    hits[actor.name].add(actor.id)
                    actors[actor.id] = actor
                rows = await session.exec(
                    select(ActorAlias.name, ActorAlias.actor_id).where(col(ActorAlias.name).in_(batch))
                )
                for alias, actor_id in rows.all():
                    hits[alias].add(int(actor_id))
            pending = [i for found in hits.values() for i in found if i not in actors]
            for batch in chunks(unique_ids(pending)):
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    assert actor.id is not None
                    actors[actor.id] = actor
        aliases = await self.get_actor_aliases_map(list(actors))

        female_of: dict[int, list[str]] = {}
        male_of: dict[int, list[str]] = {}
        for actor_id, actor in actors.items():
            female, male = female_of.setdefault(actor_id, []), male_of.setdefault(actor_id, [])
            tag = f"actor#{actor_id}"
            if actor.gender == ActorGender.FEMALE:
                female.append(f"{tag}:gender")
            elif actor.gender == ActorGender.MALE:
                male.append(f"{tag}:gender")
            if any(v is not None for v in (actor.cup, actor.bust, actor.waist, actor.hip)):
                female.append(f"{tag}:body")
            for site, snapshot in current_sources(actor.raw).items():  # 旧快照不当性别证据
                gender = snapshot.get("gender") if isinstance(snapshot, Mapping) else None
                if site in FEMALE_ONLY_ACTOR_SITES or gender == ActorGender.FEMALE.value:
                    female.append(f"{tag}:{site}")
                elif gender == ActorGender.MALE.value:
                    male.append(f"{tag}:{site}")

        for name in unique:
            found = hits[name]
            ev = evidence[name]
            for actor_id in found:
                ev.female.update(female_of[actor_id])
            if found and all(male_of[i] for i in found):
                ev.male.update(s for i in found for s in male_of[i])

        # 影片快照分两轮查, 已有女性证据的名字不再查 (结论已定, 也省得每部片都扫全库):
        # 第一轮按名字本身找男、女标注; 第二轮只给有男性证据的人, 按命中实体的其余展示名 / 别名找女性标注.
        own = [name for name in unique if not evidence[name].female]
        await self._collect_film_labels(evidence, {name: {name} for name in own}, male=True)
        entity_names = {
            name: {n for i in hits[name] for n in (actors[i].name, *aliases.get(i, []))} - {name}
            for name in own
            if evidence[name].is_male
        }
        await self._collect_film_labels(evidence, {n: names for n, names in entity_names.items() if names}, male=False)
        return evidence

    async def _collect_film_labels(
        self, evidence: Mapping[str, GenderEvidence], names_of: Mapping[str, Collection[str]], *, male: bool
    ) -> None:
        """全库影片快照里, 名字写法对上 ``names_of[问的名字]`` 任一名字的标注记进该名字的证据; ``male`` 为假时只收女性标注."""
        if not names_of:
            return
        index: dict[str, set[str]] = {}
        for name, names in names_of.items():
            for key in (k for n in names for k in name_keys(n)):
                index.setdefault(key, set()).add(name)
        terms = {t for names in names_of.values() for t in names}
        async with contextlib.aclosing(self._films_mentioning(terms)) as films:
            async for number, raw in films:
                for site, label, gender in film_gender_labels(raw):
                    if gender == ActorGender.MALE and not male:
                        continue
                    for name in {n for key in name_keys(label) for n in index.get(key, ())}:
                        target = evidence[name].male if gender == ActorGender.MALE else evidence[name].female
                        target.add(f"{site}@{number}")

    async def _films_mentioning(self, terms: Collection[str]) -> AsyncGenerator[tuple[str, Mapping[str, object]]]:
        """站点快照可能提到这些名字的影片 (番号, raw).

        先按子串粗筛 (库里的 JSON 有 ``\\uXXXX`` 转义与原文两种写法, 都试), 在库里筛完才读出.
        粗筛只认原样与 NFKC 写法: 别的影片里空格位置不同的写法筛不到 (比对本身不计空格).
        """
        patterns: set[str] = set()
        for term in terms:
            for form in {term, unicodedata.normalize("NFKC", term)}:
                if form:
                    patterns.update({form, json.dumps(form)[1:-1]})
        if not patterns:
            return
        # (fork, Q494) 写法整批作一个参数在库里比对, 再多也不整库读出 (仍要扫一遍影片表: 子串匹配没有索引可用)
        wanted = func.json_each(json.dumps(sorted(patterns), ensure_ascii=False)).table_valued("value")
        text = sa_cast(col(Metadata.raw), String)
        stmt = select(Metadata.number, Metadata.raw).where(
            exists(select(wanted.c.value).where(func.instr(text, wanted.c.value) > 0).correlate(Metadata))
        )
        async with self._session() as session:
            # 分批取: 一次读进内存会把每部片的快照全留着
            result = await session.stream(stmt.execution_options(yield_per=_EVIDENCE_FETCH_SIZE))
            async for number, raw in result:
                yield number, raw or {}

    async def relink_unlinked_actor_films(self) -> int:
        """存量补挂 (Q185): 名单里有名字没挂上演员实体、而这个名字现在已经能解析到演员的影片, 重做关联行; 返回有变化的影片数. 不联网、不重刮."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            changed = await relink_unlinked_actor_films(session, await film_ids_with_unlinked_actor_names(session))
            await session.commit()
        return len(changed)

    async def check_facet_links(self) -> list[FacetLinkMismatch]:
        """(fork) 只读: 名单 / 标签文字与关联行对不上的影片 (``facet_link_check.py``)."""
        async with self._session() as session:
            return await find_facet_link_mismatches(session)

    async def get_actor_film_numbers(self, actor_id: int) -> list[str]:
        """该演员出演的影片番号 (按番号升序); 演员不存在或没有影片为空."""
        async with self._session() as session:
            stmt = (
                select(Metadata.number)
                .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                .where(col(MetadataActor.actor_id) == actor_id)
                .order_by(col(Metadata.number))
            )
            return [str(number) for number in (await session.exec(stmt)).all()]

    async def actor_year_form_evidence(self, actor_id: int, forms: Collection[str], number: str) -> bool:
        """同名区分年份的写法 (``forms``: 原写法与统一后的别名写法, 如 ``佐々木玲奈(2013)`` / ``佐々木玲奈（2013）``) 是否有佐证是这位演员: 已是他的别名, 或他在别的影片 (番号不是 ``number``)
        的来源快照里也被写成同一个年份写法 (``placeholder_values['actor_years']``): 作品重合至少一部."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return False
            aliases = (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))).all()
            if any(form in aliases for form in forms):
                return True
            stmt = (
                select(Metadata.raw)
                .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                .where(col(MetadataActor.actor_id) == actor_id, col(Metadata.number).collate("NOCASE") != number)
            )
            for raw in (await session.exec(stmt)).all():
                for snapshot in (raw or {}).values():
                    if not isinstance(snapshot, Mapping):
                        continue
                    written = (snapshot.get("placeholder_values") or {}).get("actor_years") or []
                    if any(form in written for form in forms):
                        return True
        return False

    async def get_actor_film_refs(self, actor_id: int, exclude_actor_ids: Sequence[int] = ()) -> FilmRefs:
        """该演员出演的影片 (番号、各来源的原文标题、发行日), 供站点结果的作品比对.

        ``exclude_actor_ids`` 是页面那位的实体: 影片的**同一个来源快照的同一份出演名单**
        (``Metadata.raw[site].actors``, 旧 NFO 不算) 里同时有该演员与这些实体的名字时, 两者必是不同的人, 这部片不算证据.
        只在别处 (旧 NFO、不同来源) 并列出现的, 可能是库里的错挂或同一人, 仍算.
        影片全被这样排除时 ``shared_only`` 为真. 不读完整 raw: 标题由 SQLite 的 ``json_each`` 只取各快照的 ``title``,
        名单只对与页面那位同片的影片读.
        """
        excluded = [other for other in dict.fromkeys(exclude_actor_ids) if other != actor_id]
        snapshots = func.json_each(col(Metadata.raw)).table_valued("value")
        titles = (
            select(func.json_group_array(func.json_extract(snapshots.c.value, "$.title")))
            .select_from(snapshots)
            .where(func.json_extract(snapshots.c.value, "$._stale").is_(None))  # 旧快照不当证据
            .where(
                or_(
                    func.json_extract(snapshots.c.value, "$._identity").is_(None),
                    func.json_extract(snapshots.c.value, "$._identity.state") == "released",
                )
            )  # 另一部片的快照也不当证据
            .scalar_subquery()
        )
        async with self._session() as session:
            base = select(Metadata.id, Metadata.number, Metadata.title, Metadata.release).join(
                MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id)
            )
            own = base.where(col(MetadataActor.actor_id) == actor_id).add_columns(
                page_added_names()
            )  # sqlmodel 的 select 只标到 4 列
            stmt = cast("Select[int | None, str, str | None, str | None, str]", own)
            found = (await session.exec(stmt)).all()
            # (fork) 只凭演员资料页才补进名单的片不当作品重合: 否则补一次就把那一页「证实」了, 下次拦不住
            added = {row[0]: [str(n) for n in _json_strings(row[4])] for row in found if _json_strings(row[4])}
            if added:
                names = [
                    *(await session.exec(select(Actor.name).where(col(Actor.id) == actor_id))).all(),
                    *(await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor_id))).all(),
                ]
                added = {film: who for film, who in added.items() if any(is_among(n, names) for n in who)}
            rows = [(row[0], row[1], row[2], row[3]) for row in found if row[0] not in added]
            site_titles = dict(
                (
                    await session.exec(
                        select(Metadata.id, titles)
                        .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                        .where(col(MetadataActor.actor_id) == actor_id)
                    )
                ).all()
            )
            same_list = await self._films_sharing_a_cast_list(session, actor_id, excluded) if excluded else set()
        kept = [row for row in rows if row[0] not in same_list]
        async with self._session() as session:
            recent = sorted(kept, key=lambda row: row[3] or "", reverse=True)
            # (fork) 名字之间的关系 (并列 / 署名) 看她全部的影片, 排除同片影片之前的
            every = sorted(rows, key=lambda row: row[3] or "", reverse=True)
            evidence = await self._film_cast_hits(
                session,
                actor_id,
                [(int(row[0] or 0), str(row[1])) for row in recent if row[0] is not None],
                [int(row[0]) for row in every if row[0] is not None],
            )
            shared = await self._films_with_other_actresses(session, actor_id)
        refs = build_film_refs(
            (str(number), [title, *_json_strings(site_titles.get(film_id))], release)
            for film_id, number, title, release in kept
        )
        if rows and not kept:
            return FilmRefs(shared_only=True, excluded_ids=tuple(excluded))
        solo = build_film_refs(
            (str(number), [], release) for film_id, number, _, release in kept if film_id not in shared
        )
        return replace(
            refs,
            excluded_ids=tuple(excluded),
            cast_hits=evidence.hits,
            cast_candidates=evidence.candidates,
            cast_listed=evidence.listed,
            together_names=evidence.together,
            official_names=evidence.official,
            solo_dates=solo.dates,
        )

    @staticmethod
    async def _films_with_other_actresses(session: AsyncSession, actor_id: int) -> set[int]:
        """(fork) 她的影片里还挂着别的非男演员 (性别未定也算) 的: 多人共演 / 合集, 零重合的窗口不数它们 (``FilmRefs.solo_dates``).
        一条自连接语句, 与片数无关."""
        own = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == actor_id)
        return {
            int(film_id)
            for film_id in (
                await session.exec(
                    select(MetadataActor.metadata_id)
                    .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
                    .where(
                        col(MetadataActor.metadata_id).in_(own),
                        col(MetadataActor.actor_id) != actor_id,
                        col(Actor.gender) != ActorGender.MALE,
                    )
                    .distinct()
                )
            ).all()
        }

    async def _film_cast_hits(
        self, session: AsyncSession, actor_id: int, films: Sequence[tuple[int, str]], related: Sequence[int]
    ) -> _CastEvidence:
        """影片侧证据 (``FilmRefs.cast_hits``): 库里这位演员的影片, 某个网上来源快照的出演名单里, 去掉这位演员自己的名字 / 别名与这部片挂着的
        别的演员的名字之后, **只剩一个**名字: 名单写的是这位演员的另一个写法. 返回 ``(身份比对键, 影片番号)``.
        (fork) 只有参考站列了、因此不在名单上的人 (``_reference_only_keys``) 不是没认出来的名字: 名单里已写着这位演员的展示名, 或去掉她们后
        还剩别的名字时, 按已知的别人去掉. 剩下的只有她们时不去掉: 那可能就是这位演员的另一个写法.

        (fork) 另外按 ``related`` (她的全部影片, 同样只读最近 ``_CAST_HIT_FILMS`` 部) 记下与展示名在同一份网上名单里并列的名字、
        与展示名写成「甲（乙）」的名字.

        (fork) 返回里作数的 (``FilmRefs.cast_hits``) 一部片要同时有: 一个网上来源的名单只剩这个名字, 另一个来源组的
        名单写着展示名. 全网只写这个名字的片不算: 它多半是这个名字先被记成她的别名、片才归到她名下的, 拿它再证明就是循环自证 (只差平 / 片假名的就是展示名,
        不要求另一个来源). 旧 NFO 不算 (候选也不算).
        全部候选 (``FilmRefs.cast_candidates``) 不加这两条, 只给「资料页已把两个名字列在一起」时用 (``actor_identity``).

        只读最近 ``_CAST_HIT_FILMS`` 部 (按发行日倒序; 影片多的演员作品重合本来就够用); 过期 / 身份未放行的快照不算."""
        if not films and not related:
            return _CastEvidence()
        by_id = dict(films[:_CAST_HIT_FILMS])
        film_ids = sorted({*by_id, *related[:_CAST_HIT_FILMS]})
        # (fork, 用户 12-21 第 2 轮) 她自己的名字只去掉展示名: 库里她的别名每遍重算都可能变, 拿来判结果不收敛;
        # 名单里写着她别名的那一格本来就是她, 记成影片侧佐证也对
        display = (await session.exec(select(Actor.name).where(col(Actor.id) == actor_id))).all()
        own = {key for name in display if (key := identity_key(name))}
        own_kana = {kana_key(name) for name in display if has_kana(name)}  # (fork) 只差平 / 片假名的就是展示名
        linked: dict[int, set[int]] = {}
        for film_id, other in (
            await session.exec(
                select(MetadataActor.metadata_id, MetadataActor.actor_id).where(
                    col(MetadataActor.metadata_id).in_(film_ids), col(MetadataActor.actor_id) != actor_id
                )
            )
        ).all():
            linked.setdefault(int(film_id), set()).add(int(other))
        every_other = sorted(set().union(*linked.values())) if linked else []
        other_keys = await self._costar_name_keys(session, every_other)
        reference_only = await self._reference_only_keys(session, film_ids)  # (fork)
        hits: dict[str, set[str]] = {}
        candidates: dict[str, set[str]] = {}  # (fork)
        together: set[str] = set()  # (fork)
        web_listed: dict[str, set[str]] = {}  # (fork)
        official: set[str] = set()  # (fork)
        for film_id, raw, title in (
            await session.exec(select(Metadata.id, Metadata.raw, Metadata.title).where(col(Metadata.id).in_(film_ids)))
        ).all():
            if film_id is None:
                continue
            known = own.union(*(other_keys.get(other, set()) for other in linked.get(int(film_id), ())))
            set_aside = reference_only.get(int(film_id), frozenset())  # (fork)
            alone: list[tuple[str, str]] = []  # (fork) (来源组, 名单里唯一没认出的名字), 只记网上来源
            shown: set[str] = set()  # (fork) 名单写着展示名的网上来源组
            for source, snapshot in current_sources(raw).items():
                entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
                if not isinstance(entries, list):
                    continue
                listed: set[str] = set()
                credited: set[str] = set()  # (fork) 写着展示名的「甲（乙）」格里的其余名字
                writes_her = False
                for entry in entries:
                    if not isinstance(entry, Mapping) or not isinstance(entry.get("name"), str):
                        continue
                    head, aliases = split_actor_aliases(entry["name"])
                    keys = {key for n in (head, *aliases) if (key := identity_key(n))}
                    if aliases and keys & own:  # (fork) 这一格就是她, 不是没认出来的名字
                        writes_her = True
                        credited |= keys - own
                    elif key := identity_key(entry["name"]):
                        listed.add(key)
                writes_her = writes_her or bool(listed & own)
                site = source.split(":", 1)[0]
                if site != SiteName.LOCAL_NFO.value:  # (fork)
                    official |= credited
                    if writes_her:  # (fork) 反证只认带演员链接的名单 (清单 B-12), 人多与否一样
                        together |= _linked_costars(site, entries, own)
                if int(film_id) not in by_id:
                    continue
                if site != SiteName.LOCAL_NFO.value:  # (fork) 不限名单人数; 同片别的演员的名字不算
                    for other_name in listed - known:
                        web_listed.setdefault(other_name, set()).add(by_id[int(film_id)])
                left = listed - known
                if set_aside and (writes_her or left - set_aside):  # (fork)
                    left -= set_aside
                name = next(iter(left)) if len(left) == 1 else None
                if site == SiteName.LOCAL_NFO.value:  # (fork) 旧 NFO 不作判定依据
                    continue
                if name is not None:
                    candidates.setdefault(name, set()).add(by_id[int(film_id)])
                if writes_her:
                    shown.add(source_group(site))
                if name is not None:
                    alone.append((source_group(site), name))
            for group, name in alone:
                if shown - {group} or (has_kana(name) and kana_key(name) in own_kana):  # (fork)
                    hits.setdefault(name, set()).add(by_id[int(film_id)])
        return _CastEvidence(
            _sorted_hits(hits),
            _sorted_hits(candidates),
            frozenset(together),
            frozenset(official),
            _sorted_hits(web_listed),
        )

    async def unlinked_costars(self, actor_id: int) -> set[str]:
        """(fork) 只在无链接的名单 (只有名字) 里与她并列的名字 (身份比对键): 这些并列不算反证. 供规则重算挑对象."""
        async with self._session() as session:
            display = (await session.exec(select(Actor.name).where(col(Actor.id) == actor_id))).all()
            own = {key for name in display if (key := identity_key(name))}
            films = (
                await session.exec(
                    select(Metadata.raw)
                    .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                    .where(col(MetadataActor.actor_id) == actor_id)
                )
            ).all()
        dropped: set[str] = set()
        counted: set[str] = set()
        for raw in films:
            for source, snapshot in current_sources(raw).items():
                site = source.split(":", 1)[0]
                entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
                if site == SiteName.LOCAL_NFO.value or not isinstance(entries, list):
                    continue
                listed = {
                    identity_key(e["name"])
                    for e in entries
                    if isinstance(e, Mapping) and isinstance(e.get("name"), str)
                } - {""}
                if not listed & own:
                    continue
                linked = _linked_costars(site, entries, own)
                counted |= linked
                dropped |= listed - own - linked
        return dropped - counted

    @staticmethod
    async def _reference_only_keys(session: AsyncSession, film_ids: list[int]) -> dict[int, frozenset[str]]:
        """(fork) 影片 -> 只有参考站或佐证站 (``NOT_ENOUGH_ALONE_GROUPS``) 列了、没进名单的人的名字比对键: 待审的 ``reference_only``, 与用户撤回的."""
        out: dict[int, set[str]] = {}
        stmt = select(CostarRecord).where(
            col(CostarRecord.metadata_id).in_(film_ids),
            or_(
                (col(CostarRecord.status) == CostarStatus.PENDING)
                & (col(CostarRecord.reason) == CostarReason.REFERENCE_ONLY),
                col(CostarRecord.status) == CostarStatus.REVOKED,
            ),
        )
        for row in (await session.exec(stmt)).all():
            if row.groups and set(row.groups) <= NOT_ENOUGH_ALONE_GROUPS:
                keys = {key for text in (row.name, *row.written.values()) if (key := identity_key(text))}
                out.setdefault(row.metadata_id, set()).update(keys)
        return {film_id: frozenset(keys) for film_id, keys in out.items()}

    async def get_costar_name_keys(self, actor_id: int) -> dict[int, set[str]]:
        """(fork, 用户 12-21 第 2 轮) 与她同片的别的演员 -> 名字的身份比对键 (``_costar_name_keys``)."""
        own = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == actor_id)
        async with self._session() as session:
            ids = (
                await session.exec(
                    select(MetadataActor.actor_id)
                    .where(col(MetadataActor.metadata_id).in_(own), col(MetadataActor.actor_id) != actor_id)
                    .distinct()
                )
            ).all()
            return await self._costar_name_keys(session, sorted(int(i) for i in ids))

    @staticmethod
    async def _costar_name_keys(
        session: AsyncSession,
        actor_ids: list[int],
        key_of: Callable[[str], str] = identity_key,
        *,
        aliases: bool = True,
    ) -> dict[int, set[str]]:
        """(fork, 用户 12-21 第 2 轮) 同片别的演员的名字 (身份比对键): 展示名、别名, 加上她们自己站点快照里的名字.
        只看别名的话, 对方这一遍写进 / 撤掉别名会改变她的判定, 结果随处理顺序变; 快照离线重算不变. 没提到对方展示名的快照 (多半是错人) 不取.
        ``aliases=False`` (审查第 3 轮): 库里的别名不算, 只要不随重算变的那些."""
        display: dict[int, str] = {}
        keys: dict[int, set[str]] = {}
        snapshots = func.json_each(col(Actor.raw)).table_valued("value")
        for chunk in chunks(actor_ids):
            for owner, name in (await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(chunk)))).all():
                if owner is not None and (key := key_of(name)):
                    display[owner] = key
                    keys.setdefault(owner, set()).add(key)
            stored = select(ActorAlias.actor_id, ActorAlias.name).where(col(ActorAlias.actor_id).in_(chunk))
            for owner, name in (await session.exec(stored)).all() if aliases else ():
                if key := key_of(name):
                    keys.setdefault(owner, set()).add(key)
            page_names = (
                select(
                    func.json_group_array(
                        func.json_array(
                            func.json_extract(snapshots.c.value, "$.name"),
                            func.json_extract(snapshots.c.value, "$.current_name"),
                            func.json_extract(snapshots.c.value, "$.aliases"),
                        )
                    )
                )
                .select_from(snapshots)
                .scalar_subquery()
            )
            for owner, pages in (
                await session.exec(select(Actor.id, page_names).where(col(Actor.id).in_(chunk)))
            ).all():
                for name, current_name, page_aliases in json.loads(pages or "[]"):
                    listed = json.loads(page_aliases) if isinstance(page_aliases, str) else page_aliases or []
                    page = {key for n in (name, current_name, *listed) if isinstance(n, str) and (key := key_of(n))}
                    if owner is not None and display.get(owner) in page:
                        keys.setdefault(owner, set()).update(page)
        return keys

    async def get_actor_nfo_only_names(self, actor_id: int, names: Collection[str]) -> frozenset[str]:
        """(fork) ``names`` 里只在她影片的旧 NFO (``local_nfo``) 出演名单里出现过、网上来源的名单都没写过的."""
        keys = {name: identity_key(name) for name in names}
        async with self._session() as session:
            films = (
                await session.exec(
                    select(Metadata.raw)
                    .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                    .where(col(MetadataActor.actor_id) == actor_id)
                )
            ).all()
        old: set[str] = set()
        web: set[str] = set()
        for raw in films:
            for source, snapshot in (raw or {}).items():
                entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
                if isinstance(entries, list):
                    (old if source.split(":", 1)[0] == SiteName.LOCAL_NFO else web).update(
                        identity_key(entry["name"])
                        for entry in entries
                        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
                    )
        return frozenset(name for name, key in keys.items() if key in old and key not in web)

    async def get_actor_film_casts(self, actor_id: int) -> list[FilmCast]:
        """(fork, 用户 12-21 第 2 轮) 她的多人影片 (还挂着别的非男演员, 性别未定也算) 的出演情况, 供 ``unproven_films`` 判共演巧合.
        单体片不给 (单体片的重合照算). 同片别的演员的名字见 ``_costar_name_keys``; 出演名单取网上来源快照 (旧 NFO、过期与身份未放行的不算)."""
        async with self._session() as session:
            shared = await self._films_with_other_actresses(session, actor_id)
            if not shared:
                return []
            film_ids = sorted(shared)
            linked: dict[int, set[int]] = {}
            for chunk in chunks(film_ids):
                for film_id, other in (
                    await session.exec(
                        select(MetadataActor.metadata_id, MetadataActor.actor_id)
                        .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
                        .where(
                            col(MetadataActor.metadata_id).in_(chunk),
                            col(MetadataActor.actor_id) != actor_id,
                            col(Actor.gender) != ActorGender.MALE,
                        )
                    )
                ).all():
                    linked.setdefault(int(film_id), set()).add(int(other))
            names = await self._costar_name_keys(session, sorted(set().union(*linked.values())) if linked else [])
            out: list[FilmCast] = []
            for chunk in chunks(film_ids):
                for film_id, number, raw in (
                    await session.exec(
                        select(Metadata.id, Metadata.number, Metadata.raw).where(col(Metadata.id).in_(chunk))
                    )
                ).all():
                    if film_id is None:
                        continue
                    lists = []
                    for source, snapshot in sorted(current_sources(raw).items()):
                        entries = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
                        if source.split(":", 1)[0] == SiteName.LOCAL_NFO or not isinstance(entries, list):
                            continue
                        keys = frozenset(
                            key
                            for entry in entries
                            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
                            if (key := identity_key(entry["name"]))
                        )
                        if keys:
                            lists.append(keys)
                    costars = tuple(
                        frozenset(names.get(other, set())) for other in sorted(linked.get(int(film_id), ()))
                    )
                    out.append(FilmCast(fold_number(str(number)), costars, tuple(lists)))
        return out

    async def _films_sharing_a_cast_list(
        self, session: AsyncSession, actor_id: int, excluded: Sequence[int]
    ) -> set[int]:
        """``actor_id`` 与 ``excluded`` 里的实体在同一个来源快照的出演名单里同时出现的影片 id."""
        # (fork, 用户 12-21 第 2 轮) 两边的名字都并入各自快照里的: 只看库里别名, 这一遍写进新别名就改变排除
        names = await self._costar_name_keys(session, [actor_id, *excluded], match_key)
        ids = [actor_id, *excluded]
        display = {
            int(i): match_key(n)
            for i, n in (await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(ids)))).all()
            if i is not None
        }
        wide_mine = names.get(actor_id, set())
        wide_theirs = set().union(*(names.get(other, set()) for other in excluded))
        # 双方共有的名字两边都不算, 但展示名永远算各自的: 被核对的那一页同时列着两人时, 两人的快照里都有对方的名字
        mine = (wide_mine - wide_theirs) | {display.get(actor_id, "")} - {""}
        theirs = (wide_theirs - wide_mine) | {display.get(other, "") for other in excluded} - {""}
        co_films = select(col(MetadataActor.metadata_id)).where(col(MetadataActor.actor_id).in_(excluded))
        candidates = select(col(MetadataActor.metadata_id)).where(
            col(MetadataActor.actor_id) == actor_id, col(MetadataActor.metadata_id).in_(co_films)
        )
        found: set[int] = set()
        for film_id, raw in (
            await session.exec(select(Metadata.id, Metadata.raw).where(col(Metadata.id).in_(candidates)))
        ).all():
            if film_id is not None and listed_apart(cast_list_keys(current_sources(raw)), mine, theirs):
                found.add(film_id)
        return found

    async def get_pair_cast_context(self, first_id: int, second_id: int) -> PairCast:
        """两个演员的名下影片里: (某个来源的出演名单把两人分开列的番号, 库里挂着多名演员的番号, 其中 >=2 个来源都分开列的番号).

        分开列 = 同一个来源快照 (旧 NFO 不算) 的同一份名单里, 两边各自独有的名字 (名字加别名, 双方共有的不算) 同时出现 (有冲突, 交人工: 站点也可能把同一人的新旧名分列);
        多名演员的片名单可能不全, 作品证据不采 (第二条证据用, ``aggregate/actor_second_evidence.py``)."""
        ids = [first_id, second_id]
        async with self._session() as session:
            names: dict[int, set[str]] = {i: set() for i in ids}
            display: dict[int, str] = {}
            for owner, name in (await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(ids)))).all():
                if owner is not None:
                    names[owner].add(match_key(name))
                    display[owner] = match_key(name)
            for owner, name in (
                await session.exec(
                    select(ActorAlias.actor_id, ActorAlias.name).where(col(ActorAlias.actor_id).in_(ids))
                )
            ).all():
                if owner is not None:
                    names[owner].add(match_key(name))
            # 别名被污染 (一方别名里收着对方的展示名) 时, 对方的展示名不算这一方的名字, 否则名单分开列也认不出
            names[first_id].discard(display.get(second_id, ""))
            names[second_id].discard(display.get(first_id, ""))
            films = select(col(MetadataActor.metadata_id)).where(col(MetadataActor.actor_id).in_(ids))
            apart: list[str] = []
            hard: list[str] = []
            for number, raw in (
                await session.exec(select(Metadata.number, Metadata.raw).where(col(Metadata.id).in_(films)))
            ).all():
                # 独立来源组数 (r18dev 的各语言节点与 DMM 同源算一组), 不是快照份数
                sources = len(
                    {
                        site_group(site)
                        for site, snap in current_sources(raw).items()
                        if listed_apart(cast_list_keys({site: snap}), names[first_id], names[second_id])
                    }
                )
                if sources:
                    apart.append(str(number))
                if sources >= 2:
                    hard.append(str(number))
            cast_count = func.count(col(MetadataActor.actor_id).distinct())
            multi = (
                await session.exec(
                    select(Metadata.number)
                    .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                    .where(col(Metadata.id).in_(films))
                    .group_by(col(Metadata.id), col(Metadata.number))
                    .having(cast_count > 1)
                )
            ).all()
        return PairCast(apart, [str(n) for n in multi], hard)

    async def get_actor_film_raws(self, actor_id: int) -> list[tuple[str, dict[str, object]]]:
        """(fork) 她出演的影片 (含多人片): ``(番号, raw)``, 按番号升序; 弃置的不算."""
        async with self._session() as session:
            stmt = (
                select(Metadata.number, Metadata.raw)
                .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                .where(col(MetadataActor.actor_id) == actor_id, col(Metadata.discarded_at).is_(None))
                .order_by(col(Metadata.number))
            )
            return [(str(number), dict(raw or {})) for number, raw in (await session.exec(stmt)).all()]

    async def get_actor_only_film_raws(self, actor_id: int) -> list[tuple[str, dict[str, object]]]:
        """(fork) 库里只挂着她一位演员的影片: ``(番号, raw)``, 按番号升序; 弃置的不算."""
        own = select(MetadataActor.metadata_id).where(col(MetadataActor.actor_id) == actor_id)
        shared = select(MetadataActor.metadata_id).where(
            col(MetadataActor.metadata_id).in_(own), col(MetadataActor.actor_id) != actor_id
        )
        async with self._session() as session:
            stmt = (
                select(Metadata.number, Metadata.raw)
                .where(col(Metadata.id).in_(own), col(Metadata.id).not_in(shared), col(Metadata.discarded_at).is_(None))
                .order_by(col(Metadata.number))
            )
            return [(str(number), dict(raw or {})) for number, raw in (await session.exec(stmt)).all()]

    async def list_actor_display_names(self) -> list[tuple[int, str]]:
        """(fork) 全部演员的 ``(id, 展示名)``."""
        async with self._session() as session:
            rows = (await session.exec(select(Actor.id, Actor.name).order_by(col(Actor.id)))).all()
            return [(int(actor_id), str(name)) for actor_id, name in rows if actor_id is not None]

    async def get_actor_solo_film_numbers(self, actor_id: int, others: Sequence[int]) -> list[str]:
        """该演员出演、且 ``others`` 里的演员都没出演的影片番号 (按番号升序); ``others`` 里的 ``actor_id`` 自身被忽略."""
        excluded = [other for other in dict.fromkeys(others) if other != actor_id]
        async with self._session() as session:
            stmt = (
                select(Metadata.number)
                .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
                .where(col(MetadataActor.actor_id) == actor_id)
                .order_by(col(Metadata.number))
            )
            if excluded:
                stmt = stmt.where(
                    col(Metadata.id).not_in(
                        select(col(MetadataActor.metadata_id)).where(col(MetadataActor.actor_id).in_(excluded))
                    )
                )
            return [str(number) for number in (await session.exec(stmt)).all()]

    async def list_actors_for_name_check(self, *, stale_before: datetime, site: str) -> list[int]:
        """要向 ``site`` 核对艺名的演员 id (升序): 有影片、性别为女或未知, 且 raw 里没有该站快照或快照早于 ``stale_before``.

        快照时间取自 ``raw[site]["fetched_at"]``; 缺失或写坏的视为过期.
        """
        async with self._session() as session:
            stmt = (
                select(Actor.id, Actor.raw)
                .where(
                    col(Actor.gender).in_([ActorGender.FEMALE, ActorGender.UNKNOWN]),
                    col(Actor.id).in_(select(col(MetadataActor.actor_id))),
                )
                .order_by(col(Actor.id))
            )
            rows = (await session.exec(stmt)).all()
        return [
            int(actor_id)
            for actor_id, raw in rows
            if actor_id is not None and _snapshot_stale(current_sources(raw), site, stale_before)  # 旧快照要重新核对
        ]

    async def find_actors_like_name(self, name: str, *, exclude_id: int | None = None) -> list[Actor]:
        """展示名或别名与 ``name`` 相同、或比对键相等 (名字含汉字或假名) 的演员, 不含 ``exclude_id``; 只读."""
        async with self._session() as session:
            return await find_actors_like_name(session, name, exclude_id=exclude_id)

    async def get_actor_lookup_names(self, actor_id: int) -> list[str] | None:
        """展示名加别名行. Actor 不存在返回 None."""
        async with self._session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return None
            return await build_actor_lookup_names(session, actor)

    async def list_actors(
        self,
        *,
        offset: int = 0,
        limit: int = 500,
        sort_by: ActorSortField | None = None,
        updated_before: datetime | None = None,
    ) -> list[Actor]:
        """默认按 id 升序分页. ``sort_by`` 指定时改用该列; ``updated_before`` 过滤 updated_at."""
        async with self._session() as session:
            stmt = select(Actor)
            if updated_before is not None:
                stmt = stmt.where(col(Actor.updated_at) < updated_before)
            if sort_by == ActorSortField.UPDATED_AT:
                stmt = stmt.order_by(asc(col(Actor.updated_at)), asc(col(Actor.id)))
            else:
                stmt = stmt.order_by(asc(col(Actor.id)))
            return list((await session.exec(stmt.offset(offset).limit(limit))).all())

    async def actor_image_rows(self, after_id: int, limit: int) -> list[tuple[int, str, Any]]:
        """(fork) 按 id 分批: ``(id, 名字, 图片网址)``."""
        stmt = (
            select(col(Actor.id), col(Actor.name), col(Actor.image_urls))
            .where(col(Actor.id) > after_id)
            .order_by(col(Actor.id))
            .limit(limit)
        )
        async with self._session() as session:
            rows = (await (await session.connection()).execute(stmt)).all()
            return [(int(row[0] or 0), row[1], row[2]) for row in rows]

    async def browse_actors(
        self, params: ActorBrowseParams, *, id_subquery_sql: str | None = None
    ) -> tuple[list[ActorBrowseItem], int]:
        """列表行不含简介/别名/源字典."""
        async with self._session() as session:
            return await browse_actors(session, params, id_subquery_sql=id_subquery_sql)

    async def save_actor(self, actor: Actor, *, aliases: Sequence[str] | None = None) -> Actor | None:
        """不存在返回 None. ``aliases`` 提供时整表替换别名行; 省略或别名已锁则不动别名.

        AUTO 写入 (演员刮削), 锁定字段保留库内值与来源; 手动字段写入经 ``update_actor``.
        """
        if actor.id is None:
            return None
        async with self._write_session() as session:
            db = await _write_actor_person(session, actor)
            if db is None:
                return None
            if aliases is not None and ActorField.ALIASES not in locked_fields_of(db):
                await replace_actor_aliases(session, db, aliases)
            await session.commit()
            await session.refresh(db)
            return db

    async def save_actor_rebasing_aliases(
        self,
        actor: Actor,
        *,
        site_aliases: Sequence[str],
        rebase: Callable[[list[str]], tuple[list[str], Sequence[ActorCorrectionDraft]]],
        batch_id: str,
        applied_by: str,
        record_aliases: bool = False,
    ) -> tuple[Actor | None, ActorCorrectionResult]:
        """(fork) 同 ``save_actor(aliases=...)``, 但既有别名行在同一个写事务里 (持写锁) 重读: ``rebase(当前行)`` 给出写回的既有行与
        要移进 ``actor_corrections`` 的纠正; 纠正、演员字段与别名行一起提交.

        刮削期间别的任务加的别名 (年份同名写法、手动加的、合并带来的) 不会被刮削开始时读的旧行冲掉; 中途出错整体回滚,
        不会出现「脏行已删、改写的写法还没写」. 别名已锁时不动别名行、不记纠正.
        (fork) ``record_aliases``: 见 ``_recording_aliases`` (演员刮削传真).
        """
        result = ActorCorrectionResult()
        if actor.id is None:
            return None, result
        async with self._write_session() as session:
            await acquire_write_lock(session)
            async with _recording_aliases(session, actor.id, record_aliases):
                db = await _write_actor_person(session, actor)
                if db is None:
                    return None, result
                if ActorField.ALIASES not in locked_fields_of(db):
                    kept, drafts = rebase(await list_actor_aliases(session, actor.id))
                    if drafts:
                        result = await apply_corrections_in_session(session, batch_id, drafts, applied_by=applied_by)
                    await replace_actor_aliases(session, db, [*kept, *site_aliases])
            await session.refresh(db)
            return db, result

    async def get_actor_aliases(self, actor_id: int) -> list[str]:
        """保序; 不含展示名."""
        async with self._session() as session:
            return await list_actor_aliases(session, actor_id)

    async def actor_entities_by_names(self, names: Collection[str]) -> dict[str, tuple[frozenset[int], ActorGender]]:
        """批量只读: 名字 → (演员实体 id, 已知性别), 供聚合判断不同艺名是否同一人. 没命中的名字不出现在结果里.

        展示名命中与别名命中的实体合起来算 (新旧艺名两行实体互为别名时, 如 Nia 是 A 的展示名、又是 B 的别名). 命中多个实体时,
        只有这些实体能连成一个整体 (一个实体的展示名是另一个的别名) 才给全部 id; 互不相干的多个实体是同名异人, 不给 id (歧义不猜),
        性别只在这些实体全是男时给男. 见 ``actor_entities_with_ambiguity``.
        """
        found = await self.actor_entities_with_ambiguity(names)
        return {name: (ids, gender) for name, (ids, gender, _) in found.items()}

    async def actor_name_candidates(self, name: str) -> list[tuple[int, str]]:
        """名字按展示名 / 别名命中的演员 (id, 展示名); 只读, 不创建实体."""
        async with self._session() as session:
            return [
                (actor.id, actor.name) for actor in await lookup_actors_by_name(session, name) if actor.id is not None
            ]

    async def add_actor_alias_row(self, actor_id: int, alias: str) -> bool:
        """给一位演员追加一条别名行 (幂等; 与展示名相同 / 已有返回 ``False``)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return False
            added = await add_one_actor_alias(session, actor, alias)
            await session.commit()
            return added

    async def actor_entities_with_ambiguity(
        self, names: Collection[str]
    ) -> dict[str, tuple[frozenset[int], ActorGender, bool]]:
        """名字 → (实体 id, 已知性别, 是否同名异人). 每批三条查询 (展示名、别名、命中实体的别名)."""
        unique = list(dict.fromkeys(n for n in names if n))
        if not unique:
            return {}
        hits: dict[str, dict[int, Actor]] = {}
        async with self._session() as session:
            for batch in chunks(unique):
                for actor in (await session.exec(select(Actor).where(col(Actor.name).in_(batch)))).all():
                    if actor.id is not None:
                        hits.setdefault(actor.name, {})[actor.id] = actor
                alias_stmt = (
                    select(ActorAlias.name, Actor)
                    .join(Actor, col(Actor.id) == col(ActorAlias.actor_id))
                    .where(col(ActorAlias.name).in_(batch))
                )
                for alias, actor in (await session.exec(alias_stmt)).all():
                    if actor.id is not None:
                        hits.setdefault(alias, {})[actor.id] = actor
            multi = {i for found in hits.values() if len(found) > 1 for i in found}
            aliases_of: dict[int, set[str]] = {}
            for batch in chunks(sorted(multi)):
                rows = await session.exec(
                    select(col(ActorAlias.actor_id), col(ActorAlias.name)).where(col(ActorAlias.actor_id).in_(batch))
                )
                for actor_id, alias in rows.all():
                    aliases_of.setdefault(actor_id, set()).add(alias)
        out: dict[str, tuple[frozenset[int], ActorGender, bool]] = {}
        for name in unique:
            found = hits.get(name)
            if not found:
                continue
            if len(found) == 1:
                ((actor_id, actor),) = found.items()
                out[name] = (frozenset({actor_id}), actor.gender, False)
                continue
            genders = {a.gender for a in found.values()}
            male = genders == {ActorGender.MALE}
            if holders_are_one_person(found, aliases_of):
                gender = (
                    ActorGender.MALE
                    if male
                    else ActorGender.FEMALE
                    if ActorGender.FEMALE in genders and ActorGender.MALE not in genders
                    else ActorGender.UNKNOWN
                )
                out[name] = (frozenset(found), gender, False)
            else:
                out[name] = (frozenset(), ActorGender.MALE if male else ActorGender.UNKNOWN, True)
        return out

    async def get_actor_name_holders(self, names: Collection[str]) -> dict[str, dict[int, str]]:
        """名字 -> 展示名或别名是这个名字的演员 (id -> 展示名); 只读. ``actor_entities_with_ambiguity`` 判为同名异人时不给 id,
        这里给出候选实体, 供按本片证据 (演员页作品列表) 定是谁 (``handlers.conflict_rules.load_actor_identity``)."""
        unique = list(dict.fromkeys(n for n in names if n))
        out: dict[str, dict[int, str]] = {}
        async with self._session() as session:
            for batch in chunks(unique):
                for actor in (await session.exec(select(Actor).where(col(Actor.name).in_(batch)))).all():
                    if actor.id is not None:
                        out.setdefault(actor.name, {})[actor.id] = actor.name
                alias_stmt = (
                    select(ActorAlias.name, Actor.id, Actor.name)
                    .join(Actor, col(Actor.id) == col(ActorAlias.actor_id))
                    .where(col(ActorAlias.name).in_(batch))
                )
                for alias, actor_id, display in (await session.exec(alias_stmt)).all():
                    if actor_id is not None:
                        out.setdefault(alias, {})[actor_id] = display
        return out

    async def get_actor_person_groups(self, actor_ids: Collection[int]) -> list[frozenset[int]]:
        """把这些实体按「重复建档的同一人」分组 (人物页 id 至少两个键一致、没有不同的, ``same_person_by_site_ids``; 经第三者传递也算); 只读.
        只看站点 id, 不看名字 / 别名: 同名异人的候选两两之间常互为别名 (「れおな」是好几个人的别名), 按名字连会把不同的人连成一个."""
        ids = sorted({i for i in actor_ids if i is not None})
        actors: dict[int, Actor] = {}
        async with self._session() as session:
            for batch in chunks(ids):
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    if actor.id is not None:
                        actors[actor.id] = actor
        parent = {i: i for i in ids}

        def root(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        known = sorted(actors)
        for x, a in enumerate(known):
            for b in known[x + 1 :]:
                if same_person_by_site_ids(actors[a], actors[b]):
                    parent[root(a)] = root(b)
        groups: dict[int, set[int]] = {}
        for i in ids:
            groups.setdefault(root(i), set()).add(i)
        return [frozenset(g) for g in groups.values()]

    async def actor_gender_confirmed_names(self, names: Collection[str]) -> frozenset[str]:
        """这些名字 (展示名或别名) 里, 唯一对应一个实体、且该实体的性别经演员资料站证实 (``Actor.field_sources['gender']`` 有值, 不是
        ``film_cast`` / 旧 NFO) 的; 命中多个实体或没有来源记录的存量不算."""
        unique = list(dict.fromkeys(n for n in names if n))
        hits: dict[str, dict[int, Actor]] = {}
        async with self._session() as session:
            for batch in chunks(unique):
                for actor in (await session.exec(select(Actor).where(col(Actor.name).in_(batch)))).all():
                    if actor.id is not None:
                        hits.setdefault(actor.name, {})[actor.id] = actor
                alias_stmt = (
                    select(ActorAlias.name, Actor)
                    .join(Actor, col(Actor.id) == col(ActorAlias.actor_id))
                    .where(col(ActorAlias.name).in_(batch))
                )
                for alias, actor in (await session.exec(alias_stmt)).all():
                    if actor.id is not None:
                        hits.setdefault(alias, {})[actor.id] = actor
        return frozenset(
            name
            for name, found in hits.items()
            if len(found) == 1
            and gender_source_confirmed((next(iter(found.values())).field_sources or {}).get(str(ActorField.GENDER)))
        )

    async def _actor_standing(
        self, ids: Collection[int], exclude_metadata_id: int | None
    ) -> tuple[set[int], dict[int, int]]:
        """(有资料项或头像的演员 id, 演员 id -> 在库里出演的影片数): 只数未弃置、名单来自网上来源 (旧 NFO 并进来的名单不算) 的影片,
        不含 ``exclude_metadata_id`` (正在判断的这一部, 与共演判定 ``costar_identity_check`` 同一口径)."""
        unique = sorted({i for i in ids if i is not None})
        profiled: set[int] = set()
        counts: dict[int, int] = {}
        async with self._session() as session:
            for batch in chunks(unique):
                for actor in (await session.exec(select(Actor).where(col(Actor.id).in_(batch)))).all():
                    if actor.id is not None and actor_has_profile(actor):
                        profiled.add(actor.id)
                films = (
                    select(col(MetadataActor.actor_id), col(Metadata.field_sources))
                    .join(Metadata, col(Metadata.id) == col(MetadataActor.metadata_id))
                    .where(col(MetadataActor.actor_id).in_(batch), metadata_not_discarded())
                )
                if exclude_metadata_id is not None:
                    films = films.where(col(MetadataActor.metadata_id) != exclude_metadata_id)
                for actor_id, sources in (await session.exec(films)).all():
                    if str((sources or {}).get("actors", "")).split(",")[0].split(":", 1)[0] == NFO_SOURCE:
                        continue
                    counts[actor_id] = counts.get(actor_id, 0) + 1
        return profiled, counts

    async def get_actor_work_spans(
        self, ids: Collection[int], *, exclude_metadata_id: int | None = None, number: str | None = None
    ) -> dict[int, tuple[str, str]]:
        """(fork) 演员 id -> (已知最早作品日, 已知最晚作品日), ``YYYY-MM-DD``; 没有任何日期的不出现. 供单一来源署名的年代核对.

        库里的影片与 ``_actor_standing`` 同一口径 (未弃置、名单来自网上来源), 不含当前这部 (``exclude_metadata_id`` / 同番号);
        身份核对已采用的资料页给的 ``films_oldest`` (只填空页不算) 也是她的一部作品的日期, 两头都算 (资料页没有最晚日;
        库里片子少时只看库里会把后来还在出演的人当成早已停了)."""
        unique = sorted({i for i in ids if i is not None})
        dates: dict[int, list[str]] = {}
        async with self._session() as session:
            for batch in chunks(unique):
                films = (
                    select(col(MetadataActor.actor_id), col(Metadata.release), col(Metadata.field_sources))
                    .join(Metadata, col(Metadata.id) == col(MetadataActor.metadata_id))
                    .where(col(MetadataActor.actor_id).in_(batch), metadata_not_discarded())
                )
                if exclude_metadata_id is not None:
                    films = films.where(col(MetadataActor.metadata_id) != exclude_metadata_id)
                if number is not None:
                    films = films.where(col(Metadata.number).collate("NOCASE") != number)
                for actor_id, release, sources in (await session.exec(films)).all():
                    if str((sources or {}).get("actors", "")).split(",")[0].split(":", 1)[0] == NFO_SOURCE:
                        continue
                    if release:
                        dates.setdefault(actor_id, []).append(str(release)[:10])
                pages = (
                    select(col(ActorIdentityRecord.actor_id), col(ActorIdentityRecord.site), col(Actor.raw))
                    .join(Actor, col(Actor.id) == col(ActorIdentityRecord.actor_id))
                    .where(col(ActorIdentityRecord.actor_id).in_(batch), col(ActorIdentityRecord.status) == "accepted")
                    .where(not_fill_only())
                )
                for actor_id, site, raw in (await session.exec(pages)).all():
                    snap = (raw or {}).get(site)
                    if isinstance(snap, Mapping) and isinstance(oldest := snap.get("films_oldest"), str):
                        dates.setdefault(actor_id, []).append(oldest[:10])
        return {i: (min(found), max(found)) for i, found in dates.items()}

    async def established_actor_ids(
        self, ids: Collection[int], exclude_metadata_id: int | None = None
    ) -> frozenset[int]:
        """演员实体里「资料齐、作品多」的: 有资料项或头像 (``actor_has_profile``), 且在库里出演至少 ``ESTABLISHED_MIN_FILMS`` 部
        (口径见 ``_actor_standing``; ``exclude_metadata_id`` 是当前这部, 与共演判定的 ``established`` 一致)."""
        profiled, counts = await self._actor_standing(ids, exclude_metadata_id)
        return frozenset(i for i in profiled if counts.get(i, 0) >= ESTABLISHED_MIN_FILMS)

    async def placeholder_actor_ids(
        self, ids: Collection[int], exclude_metadata_id: int | None = None
    ) -> frozenset[int]:
        """占位实体: 没有资料项 / 头像、除当前这部 (``exclude_metadata_id``) 外没有出演过别的影片 (只有名字, 多半是这次刮削刚建的)."""
        profiled, counts = await self._actor_standing(ids, exclude_metadata_id)
        return frozenset(i for i in ids if i is not None and i not in profiled and counts.get(i, 0) == 0)

    async def lone_actor_ids(self, ids: Collection[int], exclude_metadata_id: int | None = None) -> frozenset[int]:
        """除当前这部 (``exclude_metadata_id``) 外, 库里没有别的影片 (口径见 ``_actor_standing``: 只数名单来自网上来源的) 列了他的演员实体,
        不论资料齐不齐: 资料可能就是系统按本片的错名单刮来的, 不能当「出演过本片」的证据 (``ActorEntity.lone``)."""
        _, counts = await self._actor_standing(ids, exclude_metadata_id)
        return frozenset(i for i in ids if i is not None and counts.get(i, 0) == 0)

    async def lookup_actors_by_name(self, name: str) -> list[Actor]:
        """只读候选, 不创建实体."""
        async with self._session() as session:
            return await lookup_actors_by_name(session, name)

    async def add_actor_alias(self, actor_id: int, name: str) -> bool:
        """幂等追加单个别名行; 演员不存在 / 空名 / 与展示名相同 / 已存在 → False."""
        async with self._write_session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return False
            ok = await add_one_actor_alias(session, actor, name)
            if ok:
                await session.commit()
            return ok

    async def remove_actor_alias(self, actor_id: int, name: str) -> bool:
        """删除单个别名行; 演员不存在 / 行不存在 → False."""
        async with (
            self._write_session() as session,
            recording(
                session,
                kind="actor_alias_delete",
                title=f"删除演员别名: {name}",
                action="delete",
                entity="actors",
                entity_id=actor_id,
            ) as entry,
        ):
            if await session.get(Actor, actor_id) is None:
                return False
            await entry.capture_rows(str(ActorAlias.__tablename__), "actor_id", [actor_id])  # (fork)
            ok = await remove_one_actor_alias(session, actor_id, name)
            if ok:
                await entry.commit()
            return ok

    async def update_actor(
        self, actor_id: int, *, mode: WriteMode = WriteMode.AUTO, **updates: Unpack[ActorPersonFields]
    ) -> Actor | None:
        """不修改 name/id. 不存在返回 None. ``aliases`` 经 ``replace_actor_aliases`` 整表替换.

        写入策略见 ``WriteMode``; 手动调用点须显式传 ``MANUAL``.
        """
        async with self._write_session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return None
            locked = locked_fields_of(actor)
            if mode is WriteMode.AUTO and locked:
                filtered: dict[str, object] = {
                    key: value
                    for key, value in updates.items()
                    if key not in _ACTOR_FIELD_NAMES or ActorField(key) not in locked
                }
                sources = filtered.get("field_sources")
                if isinstance(sources, dict):
                    preserved = {key: value for key, value in (actor.field_sources or {}).items() if key in locked}
                    filtered["field_sources"] = {
                        **preserved,
                        **{key: value for key, value in sources.items() if key not in locked},
                    }
                updates = cast("ActorPersonFields", filtered)
            if mode is not WriteMode.MANUAL:
                await _apply_actor_updates(session, actor, updates, mode=mode)
                await session.commit()
            else:  # (fork) 手改演员资料 (含整表替换别名) 留改前改后, 可在修改记录里改回
                async with recording(
                    session,
                    kind="actor_edit",
                    title=f"编辑演员: {actor.name}",
                    action="edit",
                    entity="actors",
                    entity_id=actor_id,
                ) as rec:
                    await rec.capture_rows("actors", "id", [actor_id])
                    await rec.capture_rows("actor_aliases", "actor_id", [actor_id])
                    await _apply_actor_updates(session, actor, updates, mode=mode)
                    await rec.commit()
            await session.refresh(actor)
            return actor

    async def set_actor_locks(self, actor_id: int, fields: Collection[ActorField]) -> Actor | None:
        """整体替换锁定字段集合, 不修改 ``updated_at``. 不存在返回 None."""
        async with self._write_session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return None
            wanted = set(fields)
            actor.locked_fields = [str(field) for field in ActorField if field in wanted]
            session.add(actor)
            await session.commit()
            await session.refresh(actor)
            return actor

    async def clear_actor_person(self, actor_id: int) -> Actor | None:
        """清空人物档案并解除全部锁 (保留 ``name`` / ``gender``). 不存在返回 None."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return None
            async with recording(session, **_clear_record([actor], None)) as rec:  # (fork)
                await rec.capture("actors", [actor_id])
                await _clear_person_fields(session, actor)
                await _delete_identity_records(session, [actor_id])
                await rec.commit()
            await session.refresh(actor)
            return actor

    async def batch_set_actor_gender(
        self, actor_ids: Sequence[int], gender: ActorGender, *, batch: str | None = None
    ) -> tuple[int, int]:
        """批量写入同一性别, 返回 ``(写入数, 不存在的 id 数)``. (fork) 改前的性别与锁记进修改记录, 可整批放回."""
        ids = unique_ids(actor_ids)
        if not ids:
            return 0, 0

        async def change(session: AsyncSession, rec: Recorder, part: Sequence[int]) -> int:
            await rec.capture("actors", part)
            actors = (await session.exec(select(Actor).where(col(Actor.id).in_(part)))).all()
            for actor in actors:
                await _apply_actor_updates(session, actor, {"gender": gender}, mode=WriteMode.MANUAL)
            return len(actors)

        written = sum(
            await in_recorded_batches(
                self._write_session,
                ids,
                change,
                kind="actor_gender",
                title="批量改演员性别",
                action="gender",
                entity="actors",
                batch=batch,
            )
        )
        return written, len(ids) - written

    async def batch_clear_actor_person(self, actor_ids: Sequence[int], *, batch: str | None = None) -> tuple[int, int]:
        """批量清空人物档案, 返回 ``(清空数, 不存在的 id 数)``.

        (fork) 每 200 人一个写事务、一条撤销记录 (同一批次号).
        """
        ids = unique_ids(actor_ids)
        batch = batch or (new_batch() if len(ids) > 1 else None)
        cleared = 0
        for start in range(0, len(ids), BATCH_SIZE):
            part = ids[start : start + BATCH_SIZE]
            async with self._write_session() as session:
                await acquire_write_lock(session)
                actors = list((await session.exec(select(Actor).where(col(Actor.id).in_(part)))).all())
                if not actors:
                    continue
                found = [actor.id for actor in actors if actor.id is not None]
                async with recording(session, **_clear_record(actors, batch)) as rec:
                    await rec.capture("actors", found)
                    for actor in actors:
                        await _clear_person_fields(session, actor)
                    await _delete_identity_records(session, found)
                    await rec.commit()
            cleared += len(actors)
        return cleared, len(ids) - cleared

    async def rename_facet(self, kind: FacetKind, facet_id: int, new_name: str) -> FacetItem | None:
        """见 ``rename_facet_change``; 只取实体项."""
        return (await self.rename_facet_change(kind, facet_id, new_name)).item

    async def rename_facet_change(
        self, kind: FacetKind, facet_id: int, new_name: str, *, origin: str = "user"
    ) -> FacetChange:
        """先改 Metadata 真值再重投影. 爬取侧同时写单跳 alias, 否则重刮会回到旧名.
        新名称与另一实体冲突时抛 ``ValueError``; 不存在时 ``item`` 为 None.
        返回里带受影响的影片与名字变化, 供同步 NFO.

        冲突判定与写入同处一个写事务: 并发同名改名不会双双通过判定后撞唯一索引.
        """
        if kind not in LINK_FACETS and kind not in SCALAR_FACETS:
            raise ValueError(f"unknown facet kind: {kind}")
        if origin == "user" and (back := await self._rename_back(kind, facet_id, new_name)) is not None:  # (fork)
            return back
        async with self._write_session() as session:
            await acquire_write_lock(session)
            old = await entity_name(session, kind, facet_id)
            if old is None or old == new_name:
                change = await self._rename_entity(session, kind, facet_id, new_name)
                await session.commit()
                return change
            scope = RenameScope(kind, facet_id, old, new_name, await films_of(session, kind, facet_id, old))
            async with recording(  # (fork) 改了哪些行都记下, 可在修改记录里改回
                session,
                kind=RENAME_KIND,
                title=f"改名: {old} → {new_name}",
                action="rename",
                origin=origin,  # 程序做的改名不混进用户自己的记录
                entity=scope.key,
                entity_id=facet_id,
                payload={"old": old, "new": new_name, "films": list(scope.films)},
            ) as rec:
                before = await rename_snapshot(session, scope)
                change = await self._rename_entity(session, kind, facet_id, new_name)
                add_changes(rec, before, await rename_snapshot(session, scope, before))
                if kind == FacetKind.TAG:
                    await add_translation_follow(session, rec, scope)
                rec.payload["stamp"] = _utcnow().isoformat()  # 这一步写完的时刻, 之后定的规则算新变化
                await rec.commit()
            return change

    async def _rename_back(self, kind: FacetKind, facet_id: int, new_name: str) -> FacetChange | None:
        """(fork) 改回上一个名字且之后没有别的变化: 放回那次改名, 别名规则与手改标记都不留."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            old = await entity_name(session, kind, facet_id)
            if old is None or old == new_name:
                return None
            films = await films_of(session, kind, facet_id, old)
            names = await _film_names(session, kind, films)
            if not await roll_back(session, RenameScope(kind, facet_id, old, new_name, films)):
                return None
        async with self._session() as session:
            if await entity_name(session, kind, facet_id) != new_name:  # 名字没放回来, 照常改名
                return None
            after = await _film_names(session, kind, films)
            item = await get_facet(session, kind, facet_id)
        changes = [
            MetadataFacetChange(metadata_id=film, before=names[film], after=after[film])
            for film in films
            if names[film] != after[film]
        ]
        return FacetChange(item=item, renames=[FacetRename(kind=kind, old=old, new=new_name)], changes=changes)

    async def _rename_entity(self, session: AsyncSession, kind: FacetKind, facet_id: int, new_name: str) -> FacetChange:
        """改名本身 (不提交)."""
        # (fork) 改回用过的名字: 上次改名留下的「新名 → 现名」规则要先撤掉, 不然它留在表里, 重刮又改回去.
        current = await entity_name(session, kind, facet_id)
        if current is not None and kind != FacetKind.ACTOR and current != new_name:
            await session.exec(
                sqla_delete(FacetRule).where(
                    col(FacetRule.kind) == kind,
                    col(FacetRule.source_name) == new_name,
                    col(FacetRule.target_name) == current,
                )
            )
        if kind in LINK_FACETS:
            change = await rename_link_facet(session, LINK_FACETS[kind], facet_id, new_name)
        else:
            change = await rename_scalar_facet(session, SCALAR_FACETS[kind], facet_id, new_name)
        if kind == FacetKind.ACTOR:
            for renamed in change.renames:
                # 用户亲手定的展示名: 留一条标记, sougouwiki 之后不再改它 (``facet_name_pinned``).
                session.add(
                    FacetDedupReview(
                        kind=kind,
                        names=[renamed.old, renamed.new],
                        counts={},
                        suggested_canonical=renamed.new,
                        reason="用户手动改了展示名",
                        source=FacetDedupSource.MANUAL,
                        status=FacetDedupStatus.RENAMED,
                        decided_canonical=renamed.new,
                        decided_at=_utcnow(),
                    )
                )
        return change

    async def merge_facets(self, kind: FacetKind, target_id: int, source_ids: list[int]) -> FacetItem | None:
        """见 ``merge_facets_change``; 只取实体项."""
        return (await self.merge_facets_change(kind, target_id, source_ids)).item

    async def merge_facets_change(
        self, kind: FacetKind, target_id: int, source_ids: list[int], *, origin: str = "user"
    ) -> FacetChange:
        """关联迁到 target, 删除 source. 爬取侧同时写压缩后的 alias.
        (fork) 用户直接点的合并和查重合并走同一条路 (带存档, 记查重记录与修改记录, 可撤销逐列复原);
        ``origin="auto"`` 是按名字同步任务, 它有自己的撤回.
        target 不存在时 ``item`` 为 None; source 含 target 或不存在则抛 ``ValueError``.
        返回里带受影响的影片与名字变化, 供撤销与同步 NFO.
        """
        source_id_set = set(source_ids)
        if target_id in source_id_set:
            raise ValueError("合并目标不能是来源之一")
        if origin != "auto" and source_id_set:  # (fork)
            if kind == FacetKind.USER_TAG:
                return await self._merge_user_tags_recorded(target_id, source_id_set)
            if kind in LINK_FACETS or kind in SCALAR_FACETS:
                return await self._merge_recorded(kind, target_id, source_id_set)

        async with self._write_session() as session:
            await acquire_write_lock(session)
            if kind in LINK_FACETS:
                change = await merge_link_facets(session, LINK_FACETS[kind], target_id, source_id_set)
            elif kind in SCALAR_FACETS:
                change = await merge_scalar_facets(session, SCALAR_FACETS[kind], target_id, source_id_set)
            else:
                raise ValueError(f"unknown facet kind: {kind}")
            await session.commit()
            request_orphan_sweep()  # (fork)
            return change

    async def _merge_recorded(self, kind: FacetKind, target_id: int, source_ids: set[int]) -> FacetChange:
        """(fork) 按编号直接合并, 走查重合并那条路."""
        spec = LINK_FACETS.get(kind) or SCALAR_FACETS[kind]
        async with self._session() as session:
            target = await session.get(spec.entity, target_id)
            if target is None:
                return FacetChange()
            sources = await _load_named_sources(session, spec.entity, source_ids, spec.label)
            names = [target.name, *(source.name for source in sources)]
        draft = FacetGroupDraft(
            kind=kind,
            names=names,
            suggested_canonical=target.name,
            reason="在列表里直接合并",
            source=FacetDedupSource.MANUAL,
        )
        merged = await cast("Repository", self).merge_facet_group(
            kind, names, target.name, review=(draft, FacetDedupStatus.MERGED), record=True
        )
        if merged is None:
            raise ValueError("这些条目刚被别处改过, 请刷新后再合并")
        request_orphan_sweep()
        return merged.change

    async def _merge_user_tags_recorded(self, target_id: int, source_ids: set[int]) -> FacetChange:
        """(fork) 用户标签合并: 来源标签、它们的挂载和目标原有的挂载都留前像, 放回时新挂到目标上的摘掉."""
        async with (
            self._write_session() as session,
            recording(
                session, kind="user_tag_merge", title="", action="merge", entity="user_tags", entity_id=target_id
            ) as rec,
        ):
            await acquire_write_lock(session)
            target = await session.get(UserTag, target_id)
            if target is None:
                return FacetChange()
            sources = await _load_named_sources(session, UserTag, source_ids, "用户标签")
            rec.record.title = f"合并用户标签: {'、'.join(s.name for s in sources)} → {target.name}"
            for table, column in referencing("user_tags"):
                await rec.capture_rows(table, column, [target_id])
            await rec.capture("user_tags", sorted(source_ids))
            change = await merge_link_facets(session, LINK_FACETS[FacetKind.USER_TAG], target_id, source_ids)
            await rec.commit()
            request_orphan_sweep()
            return change

    async def batch_delete_facets(
        self,
        kind: FacetKind,
        facet_ids: Sequence[int],
        *,
        add_rule: bool = False,
        removed_names: dict[str, set[int]] | None = None,  # (fork) 填入: 从影片上拿掉的名字 -> 影片
    ) -> tuple[int, int]:
        """批量删除分类, 整个批次一次写事务; ``add_rule`` 对整批统一成立.

        返回 ``(删除数, 不存在的 id 数)``. 一次 ``IN`` 取回实体, 真值剔除合并为一次重写;
        user_tag 硬删挂载与实体, 不进规则表.
        """
        # kind 校验先于空列表: 空请求不该把未知 kind 变成静默的成功.
        if kind not in LINK_FACETS and kind not in SCALAR_FACETS and kind != FacetKind.USER_TAG:
            raise ValueError(f"unknown facet kind: {kind}")
        ids = unique_ids(facet_ids)
        if not ids:
            return 0, 0
        removed: set[int] = set()
        async with self._write_session() as session, staged(session) as records:
            await acquire_write_lock(session)
            entity: Any = (
                UserTag
                if kind == FacetKind.USER_TAG
                else (LINK_FACETS[kind] if kind in LINK_FACETS else SCALAR_FACETS[kind]).entity
            )
            table = str(entity.__tablename__)
            batch = new_batch() if len(ids) > BATCH_SIZE else None  # (fork) 每批一条撤销记录, 同一个事务
            for offset in range(0, len(ids), BATCH_SIZE):
                found = (
                    await session.exec(select(entity).where(col(entity.id).in_(ids[offset : offset + BATCH_SIZE])))
                ).all()
                if not found:
                    continue
                part = [int(row.id) for row in found]
                names = [row.name for row in found]
                label = _FACET_LABELS[kind]
                record = records.new(
                    kind="facet_delete",
                    title=f"删除{label}: {names[0]}"
                    if len(found) == 1
                    else f"删除{label} {len(found)} 个 ({'、'.join(names[:3])} 等)",
                    action="delete",
                    entity=table,
                    entity_id=part[0] if len(part) == 1 else None,
                    batch=batch,
                )
                await record.capture(table, part)
                if kind == FacetKind.USER_TAG:
                    await purge_user_tag_links(session, part)
                    for tag in found:
                        await session.delete(tag)
                    removed |= set(part)
                elif kind in LINK_FACETS:
                    done, _missing = await delete_link_facets(
                        session,
                        LINK_FACETS[kind],
                        part,
                        add_rule=add_rule,
                        recorder=record,
                        removed_names=removed_names,
                    )
                    removed |= set(done)
                else:
                    done, _missing = await delete_scalar_facets(
                        session,
                        SCALAR_FACETS[kind],
                        part,
                        add_rule=add_rule,
                        recorder=record,
                        removed_names=removed_names,
                    )
                    removed |= set(done)
                await record.stage()
            await records.commit()
            request_orphan_sweep()  # (fork) 删分类会改影片, 别的条目可能空了
        deleted = len(removed)
        return deleted, len(ids) - deleted

    async def list_facet_rules(self, kind: FacetKind) -> list[FacetRule]:
        if kind not in SCRAPE_FACET_KINDS:
            raise ValueError(f"facet kind {kind} 不支持规则")
        async with self._session() as session:
            stmt = select(FacetRule).where(col(FacetRule.kind) == kind).order_by(asc(col(FacetRule.source_name)))
            return list((await session.exec(stmt)).all())

    async def list_facet_rules_page(
        self,
        kind: FacetKind,
        *,
        origin: FacetRuleOrigin | None = None,
        query: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[FacetRule], int]:
        """规则分页 (服务端分页 + 搜索): 按来路过滤、来源名或目标名包含 ``query`` (不分大小写); 返回当页与总数.

        r18dev 导入的对照表有几千条, 一次列全会卡死界面, 所以界面只分页取; ``list_facet_rules`` 仍给内部全量使用.
        """
        if kind not in SCRAPE_FACET_KINDS:
            raise ValueError(f"facet kind {kind} 不支持规则")
        conditions = [col(FacetRule.kind) == kind]
        if origin is not None:
            conditions.append(col(FacetRule.origin) == origin)
        text = (query or "").strip()
        if text:
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            conditions.append(
                or_(
                    col(FacetRule.source_name).ilike(pattern, escape="\\"),
                    col(FacetRule.target_name).ilike(pattern, escape="\\"),
                )
            )
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(FacetRule).where(*conditions))).one()
            stmt = (
                select(FacetRule)
                .where(*conditions)
                .order_by(asc(col(FacetRule.source_name)), asc(col(FacetRule.id)))
                .offset(offset)
                .limit(limit)
            )
            return list((await session.exec(stmt)).all()), int(total)

    async def count_facet_rules_by_origin(self, kind: FacetKind) -> dict[FacetRuleOrigin, int]:
        """这个分类各来路的规则条数 (界面分页签上的数字)."""
        if kind not in SCRAPE_FACET_KINDS:
            raise ValueError(f"facet kind {kind} 不支持规则")
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(FacetRule.origin), func.count())
                    .where(col(FacetRule.kind) == kind)
                    .group_by(col(FacetRule.origin))
                )
            ).all()
        return {FacetRuleOrigin(origin): int(count) for origin, count in rows}

    async def batch_delete_facet_rules(self, kind: FacetKind, rule_ids: Sequence[int]) -> tuple[int, int]:
        """批量删除规则, 单次事务; 不回填历史 Metadata.

        不属于该 kind 的 id 与不存在同样计入 missing, 避免跨分类误删.
        """
        if kind not in SCRAPE_FACET_KINDS:
            raise ValueError(f"facet kind {kind} 不支持规则")
        ids = unique_ids(rule_ids)
        if not ids:
            return 0, 0
        deleted = 0
        async with self._write_session() as session, staged(session) as records:
            batch = new_batch() if len(ids) > BATCH_SIZE else None  # (fork)
            for offset in range(0, len(ids), BATCH_SIZE):
                part = ids[offset : offset + BATCH_SIZE]
                stmt = select(FacetRule).where(col(FacetRule.id).in_(part), col(FacetRule.kind) == kind)
                rows = (await session.exec(stmt)).all()
                if not rows:
                    continue
                entry = records.new(
                    kind="rule_delete",
                    title=f"删除{_FACET_LABELS[kind]}规则: {rows[0].source_name}"
                    if len(rows) == 1
                    else f"删除{_FACET_LABELS[kind]}规则 {len(rows)} 条 ({'、'.join(r.source_name for r in rows[:3])} 等)",
                    action="delete",
                    entity="facet_rules",
                    batch=batch,
                )
                await entry.capture("facet_rules", [rule.id for rule in rows])
                for rule in rows:
                    await session.delete(rule)
                    deleted += 1
                await entry.stage()
            await records.commit()
        return deleted, len(ids) - deleted

    async def list_user_tags(self) -> list[UserTag]:
        async with self._session() as session:
            result = await session.exec(select(UserTag).order_by(col(UserTag.name).asc()))
            return list(result.all())

    async def get_user_tag(self, user_tag_id: int) -> UserTag | None:
        async with self._session() as session:
            return await session.get(UserTag, user_tag_id)

    async def ensure_user_tags(self, names: Sequence[str]) -> tuple[list[UserTag], int]:
        """按名称取回或新建用户标签; 返回与入参同序的行与新建数量."""
        unique = list(dict.fromkeys(names))
        if not unique:
            return [], 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            try:
                tags, created = await _ensure_user_tags_once(session, unique)
            except IntegrityError:
                # 并发同名创建: 双方的 SELECT 都在对方提交前未命中, 后者撞唯一索引.
                # 回滚重查即可取回对方刚提交的行, 不必把冲突暴露成 500.
                await session.rollback()
                tags, created = await _ensure_user_tags_once(session, unique)
            await session.commit()
            return tags, created

    async def update_user_tag(self, user_tag_id: int, **updates: Unpack[UserTagUpdates]) -> UserTag | None:
        async with self._write_session() as session:
            tag = await session.get(UserTag, user_tag_id)
            if tag is None:
                return None
            if "name" in updates:
                tag.name = updates["name"]
            tag.updated_at = _utcnow()
            session.add(tag)
            await session.commit()
            await session.refresh(tag)
            return tag

    async def list_metadata_user_tags(self, metadata_id: int) -> list[UserTag]:
        async with self._session() as session:
            stmt = (
                select(UserTag)
                .join(MetadataUserTag, col(MetadataUserTag.user_tag_id) == col(UserTag.id))
                .where(col(MetadataUserTag.metadata_id) == metadata_id)
                .order_by(col(UserTag.name).asc())
            )
            result = await session.exec(stmt)
            return list(result.all())

    async def list_actor_user_tags(self, actor_id: int) -> list[UserTag]:
        async with self._session() as session:
            stmt = (
                select(UserTag)
                .join(ActorUserTag, col(ActorUserTag.user_tag_id) == col(UserTag.id))
                .where(col(ActorUserTag.actor_id) == actor_id)
                .order_by(col(UserTag.name).asc())
            )
            result = await session.exec(stmt)
            return list(result.all())

    async def apply_metadata_user_tags(
        self,
        ids: Sequence[int],
        user_tag_ids: Sequence[int],
        *,
        action: UserTagLinkAction,
        batch: str | None = None,
    ) -> UserTagLinkResult:
        """把一组用户标签应用到一组影片. (fork) 只记这次挂上或摘掉的行, 可整批放回."""
        return await self._apply_links_recorded(ids, user_tag_ids, action, "metadata", batch)

    async def _apply_links_recorded(
        self,
        ids: Sequence[int],
        user_tags: Sequence[int] | str,
        action: UserTagLinkAction,
        scope: UserTagScope,
        batch: str | None,
    ) -> UserTagLinkResult:
        """``user_tags`` 是标签 id, 或功能标签的名称 (挂载时不存在即新建, 卸载只按名查找)."""
        entity_ids = unique_ids(ids)
        apply = apply_user_tags_to_metadata if scope == "metadata" else apply_user_tags_to_actors
        table = "metadata_user_tags" if scope == "metadata" else "actor_user_tags"
        column = "metadata_id" if scope == "metadata" else "actor_id"
        favorite = isinstance(user_tags, str)
        attach = action == "attach"

        async def change(session: AsyncSession, rec: Recorder, part: Sequence[int]) -> UserTagLinkResult:
            if isinstance(user_tags, str):
                if not await any_entity_exists(session, part, scope):
                    return UserTagLinkResult(changed=0, unchanged=0, missing=len(part))
                if attach:
                    tags, _created = await _ensure_user_tags_once(session, [user_tags])
                else:
                    tags = list((await session.exec(select(UserTag).where(col(UserTag.name) == user_tags))).all())
                tag_ids = [tag.id for tag in tags if tag.id is not None]
            else:
                tag_ids = list(user_tags)
            had = await capture_links(session, rec, table, column, part)
            result = await apply(session, part, tag_ids, action)
            await note_new_links(session, rec, table, column, part, had)
            return result

        if not entity_ids:
            return UserTagLinkResult(changed=0, unchanged=0, missing=0)
        noun = "影片" if scope == "metadata" else "演员"
        verb = ("收藏" if attach else "取消收藏") if favorite else ("加用户标签" if attach else "摘用户标签")
        results = await in_recorded_batches(
            self._write_session,
            entity_ids,
            change,
            kind="favorite" if favorite else "user_tags",
            title=f"批量{verb}{noun}",
            action=action,
            entity="actors" if scope == "actor" else scope,
            batch=batch,
        )
        return UserTagLinkResult(*(sum(column_) for column_ in zip(*results, strict=True)))

    async def find_user_tag(self, name: str) -> UserTag | None:
        """按名称取用户标签; 收藏等功能标签用它判断标签是否已建立."""
        async with self._session() as session:
            stmt = select(UserTag).where(col(UserTag.name) == name)
            return (await session.exec(stmt)).first()

    async def list_user_tag_marked_ids(
        self,
        *,
        user_tag_id: int,
        entity_ids: Sequence[int],
        scope: UserTagScope = "metadata",
    ) -> set[int]:
        """这批条目中挂载了该标签的 id; 供 ``is_favorite`` 一次查完一页."""
        async with self._session() as session:
            return await list_user_tag_marked_ids(session, user_tag_id=user_tag_id, entity_ids=entity_ids, scope=scope)

    async def apply_feature_user_tag(
        self,
        ids: Sequence[int],
        *,
        name: str,
        action: UserTagLinkAction,
        scope: UserTagScope = "metadata",
        batch: str | None = None,
    ) -> UserTagLinkResult:
        """按名称解析功能标签并在同一次写事务内挂载或卸载.

        标签取自名称锚点: 挂载时不存在即新建, 因此改名后新标记落在新名上, 既有标记留在旧名.
        卸载只按名查找; 挂载在没有命中任何实体时同样不建标签 — 请求既然什么都没匹配到, 就不该
        在标签表里留下需要人工清理的零计数行.
        """
        return await self._apply_links_recorded(ids, name, action, scope, batch)

    async def apply_actor_user_tags(
        self,
        ids: Sequence[int],
        user_tag_ids: Sequence[int],
        *,
        action: UserTagLinkAction,
        batch: str | None = None,
    ) -> UserTagLinkResult:
        """把一组用户标签应用到一组演员."""
        return await self._apply_links_recorded(ids, user_tag_ids, action, "actor", batch)

    async def list_comments(self, metadata_id: int) -> list[Comment]:
        async with self._session() as session:
            stmt = (
                select(Comment)
                .where(Comment.metadata_id == metadata_id)
                .order_by(col(Comment.created_at).desc(), col(Comment.id).desc())
            )
            result = await session.exec(stmt)
            return list(result.all())

    async def create_comment(self, metadata_id: int, body: str) -> Comment | None:
        async with self._write_session() as session:
            if await session.get(Metadata, metadata_id) is None:
                return None
            # 两个时间列取同一个值: ``updated_at`` 晚于 ``created_at`` 是正文被编辑过的唯一依据.
            now = _utcnow()
            comment = Comment(metadata_id=metadata_id, body=body, created_at=now, updated_at=now)
            session.add(comment)
            await session.commit()
            await session.refresh(comment)
            return comment

    async def update_comment(self, comment_id: int, **updates: Unpack[CommentUpdates]) -> Comment | None:
        """正文与库中一致时不写库, ``updated_at`` 保持原值."""
        async with self._write_session() as session:
            comment = await session.get(Comment, comment_id)
            if comment is None:
                return None
            if "body" in updates and updates["body"] != comment.body:
                async with recording(session, **_comment_record(comment, "comment_edit", "修改评论")) as rec:  # (fork)
                    await rec.capture("comments", [comment_id])
                    comment.body = updates["body"]
                    comment.updated_at = _utcnow()
                    session.add(comment)
                    await rec.commit()
                await session.refresh(comment)
            return comment

    async def delete_comment(self, comment_id: int) -> bool:
        async with self._write_session() as session:
            comment = await session.get(Comment, comment_id)
            if comment is None:
                return False
            async with recording(session, **_comment_record(comment, "comment_delete", "删除评论")) as rec:  # (fork)
                await rec.capture("comments", [comment_id])
                await session.delete(comment)
                await rec.commit()
            return True


def _comment_record(comment: Comment, kind: str, verb: str) -> dict[str, Any]:
    """(fork) 评论改删的撤销记录抬头."""
    body = comment.body if len(comment.body) <= 30 else comment.body[:30] + "…"
    return {
        "kind": kind,
        "title": f"{verb}: {body}",
        "action": kind,
        "entity": "metadata",
        "entity_id": comment.metadata_id,
    }


def _json_strings(value: object) -> list[object]:
    """``json_group_array`` 的结果 (JSON 文本) 解成列表; 写坏的当空."""
    if not isinstance(value, str):
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []
