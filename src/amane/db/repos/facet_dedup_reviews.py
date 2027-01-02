"""分类重名查重: 实体清单、审核行、合并一组重名、撤销."""

import json
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import replace
from typing import Any

from pydantic_core import to_jsonable_python
from sqlalchemy import Select, bindparam, func, or_, text
from sqlalchemy import delete as sqla_delete
from sqlalchemy.sql.functions import count
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_dup import SITE_KEYS, ActorDupInput, nfo_only_cast, normalize_id, one_char_candidates
from ...aggregate.actor_site_ids import signed_person_ids
from ...enum_text import enum_text  # (fork)
from ...reviews.rejudge.rows import capture  # (fork)
from ...undo import recording  # (fork)
from ...utils.name_key import match_key
from ..actor_recheck import note_partner_recheck, pending_partner_ids
from ..models import (
    Actor,
    ActorAlias,
    ActorIdentityRecord,
    ActorSiteId,
    Director,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    MetadataActor,
    Publisher,
    Series,
    SortOrder,
    Studio,
    Tag,
    TagTranslation,
)
from ..removal_log import record_entity
from ..repo_types import (
    BATCH_HOLD_KEY,
    NAMESAKE_KEY,
    PENDING_EVIDENCE_KEY,
    FacetChange,
    FacetDedupEntity,
    FacetEntityRows,
    FacetGroupDraft,
    FacetGroupMerge,
    FacetNameFilm,
    FacetNameSources,
    FacetProfile,
    FacetUndo,
    MergeRecord,
    MetadataFacetChange,
    TagTranslationSnapshot,
    _utcnow,
)
from ..review_rejudge_models import ReviewRejudgeLog  # (fork)
from ..review_sort import FacetDedupSortField, order_clauses
from ..task_ids import since_task
from .actor_merge_archive import (
    TargetRestore,
    capture_actor_archive,
    record_target_changes,
    restore_actor_source,
    restore_target_fields,
    take_back_tags,
)
from .actor_protections import return_actor_protections
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .declined_split import split_declined
from .facet_helpers import (
    _FACET_COLUMNS,
    LINK_FACETS,
    SCALAR_FACETS,
    add_actor_aliases,
    get_facet,
    merge_link_facets,
    merge_scalar_facets,
    rename_link_facet,
    rename_scalar_facet,
    restore_facet_values,
    revert_rule_changes,
    swap_actor_display_name,
)
from .facet_merge_rows import (
    capture_entity_rows,
    record_target_link,
    restore_entity_marks,
    restore_source_rows,
)
from .merge_record import MERGE_KIND  # (fork)
from .official_records import official_conflict  # (fork)
from .review_record import reviewing  # (fork)
from .series_namesakes import is_named  # (fork)
from .tag_translations import follow_translation_rows  # (fork)


def _json_list(value: object) -> list[object] | None:
    """SQLite ``json_extract`` 取出的数组 (文本形式的 JSON) -> 列表; 不是数组给 ``None``."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, list) else None


def _json_dict(value: object) -> dict[str, object] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


_SOURCE_FIELD: dict[FacetKind, str] = {kind: column for kind, column, _ in _FACET_COLUMNS}
SITE_SCAN_FILMS = 200
"""判断名字语言时最多扫描的影片数 (按番号排前面的)."""
FILM_LIST_LIMIT = 20
"""每个写法返回的影片明细上限; 来源计数覆盖全部影片."""
_LIST_FIELDS = frozenset({"actors", "directors", "tags"})


SNAPSHOT_LIVE_SQL = "json_extract(je.value, '$._stale') IS NULL AND (json_extract(je.value, '$._identity') IS NULL OR json_extract(je.value, '$._identity.state') = 'released')"
"""``json_each(metadata.raw)`` 的一行 (别名 je) 是有效快照: 不过期, 身份已放行."""


def _snapshot_match_sql(field: str) -> str:
    """``json_each(metadata.raw)`` 的一行 (别名 je, 一个站点的快照) 里, 该字段含 ``:names`` 中任一写法的条件.

    只在 SQL 里取这一个字段, 不把整份 raw 读进 Python. 演员元素是 ``{name: ...}`` 或字符串.
    """
    # 带 _stale 的旧快照、带 _identity 的快照 (被排除 / 身份未定, 可能是另一部片) 都不当证据 (aggregate/stale.py)
    live = SNAPSHOT_LIVE_SQL + " AND "
    if field == "actors":
        return live + (
            "EXISTS (SELECT 1 FROM json_each(je.value, '$.actors') t WHERE "
            "CASE t.type WHEN 'object' THEN json_extract(t.value, '$.name') WHEN 'text' THEN t.value END IN :names)"
        )
    if field in _LIST_FIELDS:
        return live + f"EXISTS (SELECT 1 FROM json_each(je.value, '$.{field}') t WHERE t.value IN :names)"
    return live + f"json_extract(je.value, '$.{field}') IN :names"


def _where_uses_name[T: Select](stmt: T, kind: FacetKind, name: str) -> T:
    """只留下用到名字 ``name`` 的影片 (``kind`` 须是链接类或标量类分类)."""
    if kind in LINK_FACETS:
        spec = LINK_FACETS[kind]
        return stmt.where(
            col(Metadata.id).in_(
                select(col(spec.link.metadata_id))
                .join(spec.entity, col(spec.entity.id) == spec.link_fk)
                .where(col(spec.entity.name) == name)
            )
        )
    return stmt.where(SCALAR_FACETS[kind].meta_col == name)


DEDUP_KINDS: tuple[FacetKind, ...] = (
    FacetKind.STUDIO,
    FacetKind.PUBLISHER,
    FacetKind.SERIES,
    FacetKind.ACTOR,
    FacetKind.TAG,
    FacetKind.DIRECTOR,
)
_UNDOABLE = (FacetDedupStatus.AUTO_MERGED, FacetDedupStatus.MERGED)
_KIND_LABELS = {  # (fork)
    FacetKind.ACTOR: "演员",
    FacetKind.DIRECTOR: "导演",
    FacetKind.TAG: "标签",
    FacetKind.STUDIO: "片商",
    FacetKind.PUBLISHER: "发行商",
    FacetKind.SERIES: "系列",
}
_CASE_BY_CASE_SOURCES = (FacetDedupSource.SOUGOUWIKI, FacetDedupSource.SITE_ID, FacetDedupSource.CAST_NAME)
"""逐条追加的待审行来源 (演员刮削 / 存量核对、演员重复核对任务): 分类查重不整体重算它们, 只清掉过时的; 并掉 / 改名后涉及已不存在的名字的行作废."""


def _withdraw_gone(row: FacetDedupReview, gone: Collection[str]) -> None:
    """(fork) 待审行记撤回并写明哪些名字已不存在; 不删行, 留着能追查 (撤回不算用户判过不同, 之后查重仍可再提出)."""
    row.status = FacetDedupStatus.WITHDRAWN
    row.reason = f"改名 / 合并 / 撤销后作废: 涉及的名字「{'、'.join(sorted(gone))}」已不存在 | {row.reason}"
    row.decided_at = _utcnow()


async def _withdraw_stale_rows(session: AsyncSession, kind: FacetKind, rows: Sequence[FacetDedupReview]) -> int:
    """(fork) ``rows`` 里名字已对不上现存实体的待审行记撤回, 返回条数."""
    withdrawn = 0
    for row in rows:
        gone = set(row.names) - set(await _entities_by_name(session, kind, list(row.names)))
        if gone:
            _withdraw_gone(row, gone)
            session.add(row)
            withdrawn += 1
    return withdrawn


async def _void_sougouwiki_pending(
    session: AsyncSession,
    kind: FacetKind,
    gone: Collection[str],
    *,
    keep_id: int | None = None,
    withdraw_log: dict[str, Any] | None = None,  # (fork) 重审: 不删行, 改记已撤回并写日志
) -> None:
    """改名或并掉 ((fork) 或撤销) 之后, 涉及已不存在的名字 (``gone``) 的 sougouwiki 待审行作废; ``keep_id`` 那一行不动.

    (fork) 作废不删行, 记 ``WITHDRAWN`` 并写明原因 (``_withdraw_gone``). ``withdraw_log`` 给出时 (重审的合并) 另写重审日志, 可在日志页撤销.
    别的来源的过时待审由查重清掉 (``replace_pending_facet_dedup`` / ``withdraw_stale_pending_facet_dedup``).
    """
    if not gone:
        return
    stmt = select(FacetDedupReview).where(
        col(FacetDedupReview.kind) == kind,
        col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
        col(FacetDedupReview.source).in_(_CASE_BY_CASE_SOURCES),
    )
    for row in (await session.exec(stmt)).all():
        if row.id != keep_id and not set(row.names).isdisjoint(gone):
            if withdraw_log is None:
                _withdraw_gone(row, set(row.names) & set(gone))
                session.add(row)
                continue
            before = {"status": row.status.value, "reason": row.reason, "decided_at": None}
            row.status = FacetDedupStatus.WITHDRAWN
            row.reason = f"重审撤回: 同名的另一组已合并, 这一组涉及的名字已不存在 | {row.reason}"
            row.decided_at = _utcnow()
            session.add(row)
            assert row.id is not None
            session.add(
                ReviewRejudgeLog(
                    task_id=withdraw_log.get("task_id"),
                    kind=str(withdraw_log["kind"]),
                    row_table="facet_dedup_reviews",
                    row_id=row.id,
                    outcome="withdraw",
                    reason="同名的另一组已合并, 这一组涉及的名字已不存在",
                    before=before,
                    after={
                        "status": row.status.value,
                        "reason": row.reason,
                        "decided_at": to_jsonable_python(row.decided_at),
                    },
                    follow_ups=[{"cascade_of": keep_id}] if keep_id is not None else [],
                )
            )


async def _undo_rejudge_merge_logs(session: AsyncSession, review_id: int, log_id: int) -> None:
    """(fork) 撤销重审的自动合并时: 盖掉合并那条日志, 并把同一次合并连带撤回的待审行还原成待审 (行没被动过才还原)."""
    from ..review_rejudge_models import ReviewRejudgeLog as Log

    entry = await session.get(Log, log_id)
    if entry is None:
        raise ValueError("重审日志不存在")
    if entry.undone_at is not None:
        raise ValueError("该条已撤销")
    entry.undone_at = _utcnow()
    entry.undo_note = "已撤销合并, 审核行回到待审"
    session.add(entry)
    stmt = select(Log).where(
        col(Log.task_id) == entry.task_id,
        since_task(col(Log.created_at), entry.task_id),
        col(Log.row_table) == "facet_dedup_reviews",
        col(Log.outcome) == "withdraw",
        col(Log.undone_at).is_(None),
    )
    for cascaded in (await session.exec(stmt)).all():
        if not any(f.get("cascade_of") == review_id for f in cascaded.follow_ups):
            continue
        row = await session.get(FacetDedupReview, cascaded.row_id)
        if row is None or row.status is not FacetDedupStatus.WITHDRAWN:
            continue
        row.status = FacetDedupStatus.PENDING
        row.reason = str(cascaded.before.get("reason", row.reason))
        row.decided_at = None
        session.add(row)
        cascaded.undone_at = _utcnow()
        cascaded.undo_note = "随合并一并撤销, 审核行回到待审"
        session.add(cascaded)


_PREFIX_RE = re.compile(r"[A-Za-z]+")
_PREFIX_LIMIT = 3

type _Entity = Actor | Director | Tag | Studio | Publisher | Series


def _number_prefix(number: str) -> str:
    """番号的字母前缀 (``IPX-123`` 取 ``IPX``); 没有字母时取 ``-`` 之前的部分."""
    found = _PREFIX_RE.match(number.strip())
    return found.group().upper() if found else number.strip().split("-")[0]


def _entity_model(
    kind: FacetKind,
) -> type[Actor] | type[Director] | type[Tag] | type[Studio] | type[Publisher] | type[Series]:
    if kind == FacetKind.ACTOR:
        return Actor
    if kind == FacetKind.DIRECTOR:
        return Director
    if kind == FacetKind.TAG:
        return Tag
    if kind in SCALAR_FACETS:
        return SCALAR_FACETS[kind].entity
    raise ValueError(f"分类 {kind} 不支持重名查重")


async def _entities_by_name(session: AsyncSession, kind: FacetKind, names: Sequence[str]) -> dict[str, _Entity]:
    model = _entity_model(kind)
    found: dict[str, _Entity] = {}
    for chunk in chunks(sorted(set(names))):
        for entity in (await session.exec(select(model).where(col(model.name).in_(chunk)))).all():
            found[entity.name] = entity
    return found


async def _rename(session: AsyncSession, kind: FacetKind, entity_id: int, name: str) -> FacetChange:
    if kind in LINK_FACETS:
        return await rename_link_facet(session, LINK_FACETS[kind], entity_id, name)
    return await rename_scalar_facet(session, SCALAR_FACETS[kind], entity_id, name)


async def _merge(session: AsyncSession, kind: FacetKind, target_id: int, source_ids: set[int]) -> FacetChange:
    if kind in LINK_FACETS:
        return await merge_link_facets(session, LINK_FACETS[kind], target_id, source_ids)
    return await merge_scalar_facets(session, SCALAR_FACETS[kind], target_id, source_ids)


async def _restore_source_actors(session: AsyncSession, record: MergeRecord, holder: _Entity | None) -> list[str]:
    """被并掉的演员建回 (没有影片挂着的也建), 原来的别名、合并时挪给 ``holder`` (留下的那位) 的用户决定挂回去. 有存档 (``record.actor_archive``) 的按存档的整行与关联行建回, 没有的按名字建空壳.

    返回有存档却没能建回的名字: 演员库里已有同名实体 (用户后来又建了), 这时存档不动它, 由调用方告诉用户.
    """
    conflicts: list[str] = []
    archived = {
        str(entry.row.get("name")): entry for entry in (record.actor_archive.sources if record.actor_archive else [])
    }
    for name, aliases in record.source_aliases.items():
        entry = archived.get(name)
        rebuilt = await restore_actor_source(session, entry) if entry is not None else None
        if entry is not None and rebuilt is None:
            conflicts.append(name)
        actor = (await _entities_by_name(session, FacetKind.ACTOR, [name])).get(name)
        if actor is None:
            actor = Actor(name=name)
            session.add(actor)
            await session.flush()
        assert isinstance(actor, Actor)
        await add_actor_aliases(session, actor, aliases)
        if (moved := record.actor_protections.get(name)) is not None and actor.id is not None:
            await return_actor_protections(
                session,
                moved,
                holder_id=holder.id if holder is not None else None,
                source_id=actor.id,
                archived=rebuilt is not None,
            )
    return conflicts


async def _restore_named_entities(session: AsyncSession, kind: FacetKind, record: MergeRecord) -> None:
    """爬取侧分类: 被并掉的实体按名字建回; 自填新名时那个标准名实体只在没有影片引用时才删."""
    model = _entity_model(kind)
    wanted = [name for name in record.sources if name != record.canonical]
    existing = await _entities_by_name(session, kind, wanted)
    for name in wanted:
        if name not in existing:
            entity = model(name=name)
            if isinstance(entity, Series) and name in record.series_activated:
                entity.activated_at = record.series_activated[name]  # (fork) 激活只升不降: 撤销后不丢
            session.add(entity)
        elif isinstance(row := existing[name], Series) and row.activated_at is None and name in record.series_activated:
            row.activated_at = record.series_activated[name]  # (fork) 改回影片时已经建出来的
            session.add(row)
    await session.flush()
    if not record.renamed_from:
        return
    entity = (await _entities_by_name(session, kind, [record.canonical])).get(record.canonical)
    if entity is None or entity.id is None:
        return
    if kind in SCALAR_FACETS:
        used = (await session.exec(select(count()).where(SCALAR_FACETS[kind].meta_col == record.canonical))).one()
    else:
        spec = LINK_FACETS[kind]
        used = (await session.exec(select(count()).where(col(spec.link_fk) == entity.id))).one()
    if not used:
        record_entity(entity)  # (fork)
        await session.delete(entity)
        await session.flush()


async def _restore_translation_rows(session: AsyncSession, record: MergeRecord) -> None:
    """合并时译名表跟着改名的行还原; 只还原译名仍是标准名的行 (之后被人改过的不动)."""
    for snapshot in record.translation_rows:
        row = await session.get(TagTranslation, snapshot.id)
        if row is None or row.translated != record.canonical:
            continue
        row.translated = snapshot.translated
        row.manual = snapshot.manual
        row.updated_at = _utcnow()
        session.add(row)
    await session.flush()


def _combine_changes(
    first: Sequence[MetadataFacetChange], second: Sequence[MetadataFacetChange]
) -> list[MetadataFacetChange]:
    """同一部影片在两步里都变时, 取第一步之前与第二步之后的值."""
    merged = {change.metadata_id: change for change in first}
    for change in second:
        earlier = merged.get(change.metadata_id)
        merged[change.metadata_id] = (
            change
            if earlier is None
            else MetadataFacetChange(metadata_id=change.metadata_id, before=earlier.before, after=change.after)
        )
    return [merged[metadata_id] for metadata_id in sorted(merged)]


def pending_evidence(row: FacetDedupReview) -> list[tuple[FacetDedupSource, str]]:
    """(fork, 审查第 3 轮) 待审行上的各条证据 (来源, 理由), 第一条就是行上的来源."""
    stored = (row.affected or {}).get(PENDING_EVIDENCE_KEY)
    if not isinstance(stored, list) or not stored:
        return [(row.source, row.reason or "")]
    return [(FacetDedupSource(item["source"]), str(item["reason"])) for item in stored]


def _set_pending_evidence(row: FacetDedupReview, evidence: Sequence[tuple[FacetDedupSource, str]]) -> None:
    """改写待审行的证据: 来源与理由跟着第一条, 其余的写在理由后面给人看."""
    row.source, first = evidence[0]
    row.reason = " | ".join([first, *(f"另有证据 ({enum_text(source)}): {reason}" for source, reason in evidence[1:])])
    rest = {k: v for k, v in (row.affected or {}).items() if k != PENDING_EVIDENCE_KEY}
    if len(evidence) > 1:
        rest[PENDING_EVIDENCE_KEY] = [{"source": source.value, "reason": reason} for source, reason in evidence]
    row.affected = rest


async def _merged_away(session: AsyncSession, review: FacetDedupReview, name: str) -> str | None:
    """(fork) ``review`` 之后、还没撤销的合并里把 ``name`` 并掉的那一次的标准名."""
    stmt = select(FacetDedupReview).where(
        col(FacetDedupReview.kind) == review.kind,
        col(FacetDedupReview.status).in_(_UNDOABLE),
        col(FacetDedupReview.id) != review.id,
        col(FacetDedupReview.decided_at) > review.decided_at,
    )
    for other in (await session.exec(stmt)).all():
        record = MergeRecord.model_validate(other.affected)
        if name in record.sources and name != record.canonical:
            return record.canonical
    return None


class FacetDedupReviewsRepoMixin(RepositoryMixinBase):
    async def refresh_facet_match_keys(self, kind: FacetKind) -> int:
        """(fork, Q534) 比对键只在写名字时算: 归一规则改过后, 把存着旧键的行补算过来 (查重与新刮削查实体都按存着的键). 返回改了几行."""
        models: list[Any] = [_entity_model(kind)]
        if kind == FacetKind.ACTOR:
            models.append(ActorAlias)
        changed = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for model in models:
                rows = (await session.exec(select(col(model.id), col(model.name), col(model.match_key)))).all()
                stale = [{"row": i, "key": new} for i, name, old in rows if (new := match_key(name)) != old]
                if stale:
                    table = model.__table__
                    stmt = table.update().where(table.c.id == bindparam("row")).values(match_key=bindparam("key"))
                    await (await session.connection()).execute(stmt, stale)
                    changed += len(stale)
            await session.commit()
        return changed

    async def list_facet_dedup_entities(self, kind: FacetKind) -> list[FacetDedupEntity]:
        """该分类全部实体: 影片数与常见番号前缀 (演员与标签不取前缀)."""
        model = _entity_model(kind)
        async with self._session() as session:
            rows = (await session.exec(select(col(model.id), col(model.name), col(model.match_key)))).all()
            counts: dict[object, int] = {}
            prefixes: dict[str, Counter[str]] = {}
            if kind in LINK_FACETS:
                spec = LINK_FACETS[kind]
                link_rows = (await session.exec(select(col(spec.link_fk), count()).group_by(col(spec.link_fk)))).all()
                counts = {entity_id: int(total) for entity_id, total in link_rows}
            else:
                meta_col = SCALAR_FACETS[kind].meta_col
                for name, number in (
                    await session.exec(select(meta_col, col(Metadata.number)).where(col(meta_col).is_not(None)))
                ).all():
                    counts[name] = counts.get(name, 0) + 1
                    prefixes.setdefault(name, Counter())[_number_prefix(number)] += 1
        entities: list[FacetDedupEntity] = []
        for entity_id, name, key in rows:
            assert entity_id is not None
            lookup: object = entity_id if kind in LINK_FACETS else name
            top = [prefix for prefix, _ in prefixes.get(name, Counter()).most_common(_PREFIX_LIMIT)]
            entities.append(
                FacetDedupEntity(id=int(entity_id), name=name, match_key=key, count=counts.get(lookup, 0), prefixes=top)
            )
        return entities

    async def list_facet_profiles(self, kind: FacetKind, *, top: int = 3) -> dict[str, FacetProfile]:
        """名字 → 手头证据 (片商 / 厂牌分布、DMM 系列编号、年份范围); 只读库里已有的值, 不联网."""
        if kind in LINK_FACETS:
            names_col: Any = {
                FacetKind.ACTOR: col(Metadata.actors),
                FacetKind.DIRECTOR: col(Metadata.directors),
                FacetKind.TAG: col(Metadata.tags),
            }[kind]
        else:
            names_col = SCALAR_FACETS[kind].meta_col
        async with self._session() as session:
            columns: list[Any] = [
                names_col,
                col(Metadata.studio),
                col(Metadata.publisher),
                col(Metadata.release),
                func.json_extract(col(Metadata.raw), '$."dmm".series_id'),
                func.json_extract(col(Metadata.raw), '$."r18dev:jp".series_id'),
            ]
            rows: list[Any] = list((await session.exec(select(*columns))).all())
        studios: dict[str, Counter[str]] = {}
        publishers: dict[str, Counter[str]] = {}
        ids: dict[str, Counter[str]] = {}
        years: dict[str, list[int]] = {}
        for value, studio, publisher, release, dmm_id, r18_id in rows:
            names = [value] if isinstance(value, str) else list(value or [])
            for name in names:
                if not name:
                    continue
                if studio:
                    studios.setdefault(name, Counter())[studio] += 1
                if publisher:
                    publishers.setdefault(name, Counter())[publisher] += 1
                for sid in (dmm_id, r18_id):
                    if sid is not None and str(sid).strip():
                        ids.setdefault(name, Counter())[str(sid).strip()] += 1
                if isinstance(release, str) and re.match(r"\d{4}", release):
                    years.setdefault(name, []).append(int(release[:4]))
        profiles: dict[str, FacetProfile] = {}
        for name in studios.keys() | publishers.keys() | ids.keys() | years.keys():
            ys = years.get(name)
            profiles[name] = FacetProfile(
                studios=studios.get(name, Counter()).most_common(top),
                publishers=publishers.get(name, Counter()).most_common(top),
                series_ids=[i for i, _ in ids.get(name, Counter()).most_common(top)],
                year_min=min(ys) if ys else None,
                year_max=max(ys) if ys else None,
            )
        return profiles

    async def list_series_site_ids(self) -> list[tuple[str, str, str, str]]:
        """每部有系列的影片、每个有编号的来源站一行: ``(库里的系列名, 站点, 来源站给的系列名, DMM 系列编号)``.

        站点是 ``dmm`` 或 ``r18dev:jp`` (r18dev 数据来自 DMM, 编号同一套). 只取快照里的值, 不另外联网;
        调用方按系列名核对快照里的名字是不是库里这个系列, 对不上的不算; 同一部片两个站给的编号不同时两行都返回, 由调用方判断.
        """
        sites = ("dmm", "r18dev:jp")
        columns = []
        for site in sites:
            columns.append(func.json_extract(col(Metadata.raw), f'$."{site}".series'))
            columns.append(func.json_extract(col(Metadata.raw), f'$."{site}".series_id'))
        async with self._session() as session:
            # 列数随站点数变化, select 的重载推不出行类型, 这里按 Any 取.
            rows: list[Any] = list(
                (
                    await session.exec(
                        select(col(Metadata.series), col(Metadata.studio), *columns).where(
                            col(Metadata.series).is_not(None)
                        )
                    )
                ).all()
            )
        found: list[tuple[str, str, str, str]] = []
        for row in rows:
            series, studio, values = row[0], row[1], list(row[2:])
            for position, site in enumerate(sites):
                site_name, site_id = values[position * 2], values[position * 2 + 1]
                if series and site_name and is_named(series, str(site_name), studio):
                    site_name = series  # (fork) 按片商分开存的同名系列
                if series and site_name and site_id is not None and str(site_id).strip():
                    found.append((str(series), site, str(site_name), str(site_id).strip()))
        return found

    async def list_series_film_titles(self) -> dict[str, list[tuple[str, str | None, list[str]]]]:
        """(fork) 系列名 → 它下面每部影片的 ``(番号, 发售日, 网上来源给的片名)``; 旧 NFO (``local_nfo`` / ``legacy_nfo``) 的片名不算.

        系列打码合并取名用: 看打码处在各片片名里实际填的是什么字、用完整写法的片与用打码写法的片谁先发售."""
        stmt = text(
            "SELECT m.series, m.number, m.release, json_extract(j.value, '$.title') FROM metadata AS m, json_each(m.raw) AS j "
            "WHERE m.series IS NOT NULL AND json_valid(m.raw) AND j.type = 'object' "
            "AND j.key NOT IN ('local_nfo', 'legacy_nfo') AND json_extract(j.value, '$.title') IS NOT NULL"
        )
        async with self._session() as session:
            rows = (await (await session.connection()).execute(stmt)).all()
            films = (
                await (await session.connection()).execute(
                    text("SELECT series, number, release FROM metadata WHERE series IS NOT NULL")
                )
            ).all()
        titles: dict[tuple[str, str], list[str]] = {}
        for series, number, _release, title in rows:
            if isinstance(title, str) and title:
                titles.setdefault((str(series), str(number)), []).append(title)
        found: dict[str, list[tuple[str, str | None, list[str]]]] = {}
        for series, number, release in films:
            found.setdefault(str(series), []).append(
                (str(number), str(release) if release else None, titles.get((str(series), str(number)), []))
            )
        return found

    async def list_series_studios(self) -> dict[str, set[str]]:
        """系列名 → 它下面影片的片商名集合 (片商为空的影片不算); 系列查重用来挡住片商不同的自动合并."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Metadata.series), col(Metadata.studio)).where(
                        col(Metadata.series).is_not(None), col(Metadata.studio).is_not(None)
                    )
                )
            ).all()
        studios: dict[str, set[str]] = {}
        for series, studio in rows:
            if series and studio:
                studios.setdefault(series, set()).add(studio)
        return studios

    async def list_series_title_films(self) -> dict[str, list[tuple[str, str, list[str]]]]:
        """系列名 → 它下面每部影片的 ``(番号, 片名, 演员)``; 只给系列名自检用 (``utils/series_name_check.py``)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Metadata.series), col(Metadata.number), col(Metadata.title), col(Metadata.actors)).where(
                        col(Metadata.series).is_not(None)
                    )
                )
            ).all()
        films: dict[str, list[tuple[str, str, list[str]]]] = {}
        for series, number, title, actors in rows:
            if series:
                films.setdefault(series, []).append((number or "", title or "", list(actors or [])))
        return films

    async def series_film_evidence(self, series: str) -> tuple[str | None, str | None, dict[str, str]]:
        """系列下第一部片 (按番号) 的片商、发行商, 与各站快照 (有效的) 里给的系列名: ``站点键 -> 系列名``; 只给系列名自检用."""
        async with self._session() as session:
            row = (
                await session.exec(
                    select(col(Metadata.studio), col(Metadata.publisher), col(Metadata.raw))
                    .where(col(Metadata.series) == series)
                    .order_by(col(Metadata.number))
                    .limit(1)
                )
            ).first()
        if row is None:
            return None, None, {}
        studio, publisher, raw = row
        given: dict[str, str] = {}
        for key, snapshot in (raw or {}).items():
            if not isinstance(snapshot, dict) or "_stale" in snapshot or "_identity" in snapshot:
                continue
            value = snapshot.get("series")
            if isinstance(value, str) and value.strip():
                given[key] = value.strip()
        return studio, publisher, given

    async def series_makers(self, series: str) -> set[tuple[str | None, str | None]]:
        """系列下影片的 ``(片商, 发行商)`` 组合 (去重)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(Metadata.studio), col(Metadata.publisher))
                    .where(col(Metadata.series) == series)
                    .distinct()
                )
            ).all()
        return {(studio, publisher) for studio, publisher in rows}

    async def _name_origins(self, session: AsyncSession, kind: FacetKind, name: str) -> list[str]:
        """会被规则 (别名) 或标签译名改写成 ``name`` 的原文写法, 含 ``name`` 自己; 供到快照里逐字反查."""
        origins = {name}
        rows = await session.exec(
            select(col(FacetRule.source_name)).where(
                col(FacetRule.kind) == kind,
                col(FacetRule.action) == FacetRuleAction.ALIAS,
                col(FacetRule.target_name) == name,
            )
        )
        origins.update(rows.all())
        if kind == FacetKind.TAG:
            origins.update(
                (
                    await session.exec(select(col(TagTranslation.source)).where(col(TagTranslation.translated) == name))
                ).all()
            )
        return sorted(origins)

    async def facet_name_sources(self, kind: FacetKind, name: str, *, limit: int = FILM_LIST_LIMIT) -> FacetNameSources:
        """一个写法的信息来源: 用到它的影片按番号排序, 逐片算出给出该写法的站点, 汇总成站点 → 影片数.

        精确来源: 站点快照里该字段逐字含有这个写法, 或含有会被别名规则 / 标签译名改写成它的原文 (SQL 里 ``json_each``
        只取这一个字段). 都找不到的影片退回 ``field_sources`` 里该字段的主取值站, 记入 ``inferred_sources``.
        """
        field = _SOURCE_FIELD.get(kind)
        if field is None or (kind not in LINK_FACETS and kind not in SCALAR_FACETS):
            return FacetNameSources(total=0, sources={}, inferred_sources={}, films=[])
        async with self._session() as session:
            stmt = select(
                col(Metadata.id), col(Metadata.number), func.json_extract(col(Metadata.field_sources), f"$.{field}")
            ).order_by(col(Metadata.number))
            stmt = _where_uses_name(stmt, kind, name)
            rows = (await session.exec(stmt)).all()
            origins = await self._name_origins(session, kind, name)
            matched: dict[int, set[str]] = {}
            query = text(
                f"SELECT m.id, je.key FROM metadata m, json_each(m.raw) je "
                f"WHERE m.id IN :ids AND je.type = 'object' AND {_snapshot_match_sql(field)}"
            ).bindparams(bindparam("ids", expanding=True), bindparam("names", value=origins, expanding=True))
            connection = await session.connection()
            for ids in chunks([row[0] for row in rows]):
                for metadata_id, site in (await connection.execute(query, {"ids": ids, "names": origins})).all():
                    matched.setdefault(int(metadata_id), set()).add(str(site).split(":", 1)[0])
        sources: Counter[str] = Counter()
        inferred: Counter[str] = Counter()
        films: list[FacetNameFilm] = []
        for metadata_id, number, primary in rows:
            assert metadata_id is not None
            exact = metadata_id in matched
            found = sorted(matched[metadata_id]) if exact else ([str(primary).split(":", 1)[0]] if primary else [])
            (sources if exact else inferred).update(found)
            if len(films) < limit:
                films.append(FacetNameFilm(id=metadata_id, number=number, sources=found, exact=exact))
        return FacetNameSources(
            total=len(rows),
            sources=dict(sources.most_common()),
            inferred_sources=dict(inferred.most_common()),
            films=films,
        )

    async def facet_name_sites(self, kind: FacetKind, name: str, *, film_limit: int = SITE_SCAN_FILMS) -> list[str]:
        """给出这个写法的快照键 (``site`` 或 ``site:lang``, 如 ``r18dev:jp``), 去重排序; 供判断名字的语言.

        只看按番号排前 ``film_limit`` 部影片, SQL 里 ``SELECT DISTINCT`` 只取键、不数影片, 所以不随标签大小变慢.
        """
        field = _SOURCE_FIELD.get(kind)
        if field is None or (kind not in LINK_FACETS and kind not in SCALAR_FACETS):
            return []
        async with self._session() as session:
            stmt = _where_uses_name(select(col(Metadata.id)).order_by(col(Metadata.number)), kind, name)
            ids = [i for i in (await session.exec(stmt.limit(film_limit))).all() if i is not None]
            if not ids:
                return []
            origins = await self._name_origins(session, kind, name)
            query = text(
                f"SELECT DISTINCT je.key FROM metadata m, json_each(m.raw) je "
                f"WHERE m.id IN :ids AND je.type = 'object' AND {_snapshot_match_sql(field)}"
            ).bindparams(bindparam("ids", expanding=True), bindparam("names", value=origins, expanding=True))
            connection = await session.connection()
            rows = (await connection.execute(query, {"ids": ids, "names": origins})).all()
        return sorted({str(row[0]) for row in rows})

    async def get_facet_dedup_review(self, review_id: int) -> FacetDedupReview | None:
        async with self._session() as session:
            return await session.get(FacetDedupReview, review_id)

    async def list_facet_dedup_reviews(
        self,
        *,
        statuses: Sequence[FacetDedupStatus] | None = None,
        kind: FacetKind | None = None,
        offset: int = 0,
        limit: int = 50,
        sort: FacetDedupSortField | None = None,
        order: SortOrder | None = None,
    ) -> tuple[list[FacetDedupReview], int]:
        """默认按创建时间倒序, ``sort`` 给定时按所选字段; 返回本页与总数."""
        async with self._session() as session:
            stmt = select(FacetDedupReview)
            total_stmt = select(count()).select_from(FacetDedupReview)
            if statuses:
                stmt = stmt.where(col(FacetDedupReview.status).in_(list(statuses)))
                total_stmt = total_stmt.where(col(FacetDedupReview.status).in_(list(statuses)))
            if kind is not None:
                stmt = stmt.where(col(FacetDedupReview.kind) == kind)
                total_stmt = total_stmt.where(col(FacetDedupReview.kind) == kind)
            clauses = order_clauses(
                {
                    FacetDedupSortField.KIND: [col(FacetDedupReview.kind)],
                    FacetDedupSortField.NAMES: [func.json_extract(col(FacetDedupReview.names), "$[0]")],
                    FacetDedupSortField.VERDICT: [col(FacetDedupReview.confidence)],
                    FacetDedupSortField.CREATED_AT: [col(FacetDedupReview.created_at)],
                },
                sort,
                order,
                [col(FacetDedupReview.created_at).desc(), col(FacetDedupReview.id).desc()],
            )
            stmt = stmt.order_by(*clauses)
            rows = (await session.exec(stmt.offset(offset).limit(limit))).all()
            total = (await session.exec(total_stmt)).one()
            return list(rows), int(total)

    async def has_pending_facet_dedup_review(self, kind: FacetKind, reason_part: str) -> bool:  # (fork)
        """这一类有没有理由里含 ``reason_part`` 的待审行 (查全部, 不受分页限制)."""
        async with self._session() as session:
            stmt = select(col(FacetDedupReview.id)).where(
                col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
                col(FacetDedupReview.kind) == kind,
                col(FacetDedupReview.reason).contains(reason_part, autoescape=True),
            )
            return (await session.exec(stmt.limit(1))).first() is not None

    async def record_actor_site_ids(self, entries: Sequence[tuple[str, str, str]]) -> int:
        """影片刮削时来源署名带的女优站点编号 ``(展示名, 站, 编号)`` 记到演员实体上; 返回新增条数.

        只按展示名精确命中 (不走别名: 共用别名会记错人); 展示名不存在的跳过. 同一 (实体, 站, 编号) 已有就累加影片数 (上限 9999).
        """
        wanted = {(name, site, str(pid).strip()) for name, site, pid in entries if name and site and str(pid).strip()}
        if not wanted:
            return 0
        added = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            by_name = {
                a.name: a.id
                for a in (
                    await session.exec(select(Actor).where(col(Actor.name).in_({n for n, _s, _p in wanted})))
                ).all()
            }
            now = _utcnow()
            for name, site, pid in sorted(wanted):
                actor_id = by_name.get(name)
                if actor_id is None:
                    continue
                row = (
                    await session.exec(
                        select(ActorSiteId).where(
                            col(ActorSiteId.actor_id) == actor_id,
                            col(ActorSiteId.site) == site,
                            col(ActorSiteId.site_person_id) == pid,
                        )
                    )
                ).first()
                if row is None:
                    session.add(ActorSiteId(actor_id=actor_id, site=site, site_person_id=pid, name=name))
                    added += 1
                else:
                    row.films = min(row.films + 1, 9999)
                    row.last_seen_at = now
                    session.add(row)
            await session.commit()
        return added

    async def replace_raw_snapshots(
        self,
        updates: Mapping[int, Mapping[str, Mapping[str, Any]]],
        merge: Callable[[Mapping[str, Any], Mapping[str, Any]], dict[str, Any] | None],
    ) -> dict[int, dict[str, Any]]:
        """(fork) 重新解析的快照换进 ``Metadata.raw``: 只换 ``raw`` 里已有的站, 返回改了的片 ``{id: 新 raw}``."""
        out: dict[int, dict[str, Any]] = {}
        if not updates:
            return out
        async with self._write_session() as session:
            await acquire_write_lock(session)
            films = (await session.exec(select(Metadata).where(col(Metadata.id).in_(list(updates))))).all()
            for film in films:
                assert film.id is not None
                raw = dict(film.raw or {})
                hit = False
                for site, new in updates[film.id].items():
                    current = raw.get(site)
                    if isinstance(current, Mapping) and (merged := merge(current, new)) is not None:
                        raw[site] = merged
                        hit = True
                if hit:
                    film.raw = raw
                    session.add(film)
                    out[film.id] = raw
            await session.commit()
        return out

    async def list_actor_site_ids(self) -> dict[int, dict[str, set[str]]]:
        """演员 id -> 站 -> 影片署名里出现过的站点人物编号."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(ActorSiteId.actor_id), col(ActorSiteId.site), col(ActorSiteId.site_person_id))
                )
            ).all()
        out: dict[int, dict[str, set[str]]] = {}
        for actor_id, site, pid in rows:
            out.setdefault(int(actor_id), {}).setdefault(str(site), set()).add(str(pid))
        return out

    async def get_actor_site_ids(self, actor_id: int) -> dict[str, set[str]]:
        """一位演员的站 -> 影片署名里出现过的站点人物编号 (``list_actor_site_ids`` 的单人版)."""
        async with self._session() as session:
            rows = (
                await session.exec(
                    select(col(ActorSiteId.site), col(ActorSiteId.site_person_id)).where(
                        col(ActorSiteId.actor_id) == actor_id
                    )
                )
            ).all()
        out: dict[str, set[str]] = {}
        for site, pid in rows:
            out.setdefault(str(site), set()).add(str(pid))
        return out

    async def get_actor_dmm_ids(self, actor_id: int) -> frozenset[str]:
        """(fork) ``list_actor_dmm_ids`` 的单人版."""
        return (await self.list_actor_dmm_ids([actor_id])).get(actor_id, frozenset())

    async def get_actor_recorded_dmm_ids(self, actor_id: int) -> frozenset[str]:
        """(fork, Q529) ``dmm`` / ``r18dev`` 记在她名下的全部女优编号, 不问署名与影片还在不在库."""
        async with self._session() as session:
            stmt = select(col(ActorSiteId.site_person_id)).where(
                col(ActorSiteId.actor_id) == actor_id, col(ActorSiteId.site).in_(("dmm", "r18dev"))
            )
            rows = (await session.exec(stmt)).all()
        return frozenset(value for pid in rows if (value := normalize_id("dmm", str(pid))))

    async def get_actor_credit_ids(self, actor_id: int, names: Collection[str]) -> frozenset[str]:
        """(fork, Q529) 她的影片里 ``dmm`` / ``r18dev`` 以 ``names`` 任一写法署名给过的女优编号."""
        return frozenset(await self.get_actor_credit_id_sites(actor_id, names))

    async def get_actor_credit_id_sites(self, actor_id: int, names: Collection[str]) -> dict[str, frozenset[str]]:
        """(fork, Q529) 同 ``get_actor_credit_ids``, 每个编号带上署名给它的站 (``dmm`` / ``r18dev``)."""
        keys = ("dmm", "r18dev", "r18dev:jp", "r18dev:en", "r18dev:zh_cn")
        stmt = (
            select(*(func.json_extract(col(Metadata.raw), f'$."{key}"') for key in keys))
            .join(MetadataActor, col(MetadataActor.metadata_id) == col(Metadata.id))
            .where(col(MetadataActor.actor_id) == actor_id, col(Metadata.discarded_at).is_(None))
        )
        found: dict[str, set[str]] = {}
        async with self._session() as session:
            for snapshots in (await session.exec(stmt)).all():
                raw = {k: d for k, v in zip(keys, snapshots, strict=True) if (d := _json_dict(v)) is not None}
                for name in names:
                    for site in ("dmm", "r18dev"):
                        for pid in signed_person_ids(raw, name, site=site):
                            if value := normalize_id("dmm", pid):
                                found.setdefault(value, set()).add(site)
        return {pid: frozenset(sites) for pid, sites in found.items()}

    async def list_actor_dmm_ids(self, actor_ids: Collection[int] | None = None) -> dict[int, frozenset[str]]:
        """(fork) 演员 id -> 能当身份证据的 DMM 女优编号 (``actor_ids`` 为 ``None`` = 全库).

        ``dmm`` 来源记下的全部, 加上 r18dev 在她的影片里**以她的展示名**署名给的 (两边是同一套编号, 取并集; 用户 12-27).
        以别的名字署名的 r18dev 编号不算: 那个署名可能是别人, 当年只是归到了她名下 (``actor_site_ids`` 不记署名原文, 要看影片快照).
        并集里有两个以上编号 = 名下混了人或官方重复登记, 要唯一编号的地方一个都不用."""
        found: dict[int, set[str]] = {}
        batches: list[list[int] | None] = [None] if actor_ids is None else [list(b) for b in chunks(list(actor_ids))]
        keys = ("r18dev", "r18dev:jp", "r18dev:en", "r18dev:zh_cn")
        async with self._session() as session:
            for batch in batches:
                stmt = select(col(ActorSiteId.actor_id), col(ActorSiteId.site), col(ActorSiteId.site_person_id))
                if batch is not None:
                    stmt = stmt.where(col(ActorSiteId.actor_id).in_(batch))
                mirrored: set[int] = set()
                for actor_id, site, pid in (await session.exec(stmt)).all():
                    if site == "r18dev":
                        mirrored.add(int(actor_id))
                    elif site == "dmm" and (value := normalize_id("dmm", str(pid))):
                        found.setdefault(int(actor_id), set()).add(value)
                for some in chunks(sorted(mirrored)):
                    films = (
                        select(
                            col(MetadataActor.actor_id),
                            col(Actor.name),
                            *(func.json_extract(col(Metadata.raw), f'$."{key}"') for key in keys),
                        )
                        .join(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
                        .join(Metadata, col(Metadata.id) == col(MetadataActor.metadata_id))
                        .where(col(Actor.id).in_(some), col(Metadata.discarded_at).is_(None))
                    )
                    for actor_id, name, *snapshots in (await session.exec(films)).all():
                        raw = {k: d for k, v in zip(keys, snapshots, strict=True) if (d := _json_dict(v)) is not None}
                        for pid in signed_person_ids(raw, str(name)):
                            if value := normalize_id("dmm", pid):
                                found.setdefault(int(actor_id), set()).add(value)
        return {actor_id: frozenset(ids) for actor_id, ids in found.items()}

    async def list_actor_dup_inputs(self) -> list[ActorDupInput]:
        """全部演员实体里「同一人重复」核对要用的材料 (Q185): 各站给的站点 id、页面名与别名、头像来源、生日、别名、影片 id、锁定字段.

        站点 id 取自 ``Actor.raw`` 里各资料站快照自己的 ``provider_ids`` (票按爬虫站分组, 见 ``aggregate/actor_dup.py``), 页面名与别名取同一份快照
        (SQL 里只取这几个字段, 不把整份快照读进内存). 身份核对没通过的站 (``actor_identity_records.status`` 不是 ``accepted``) 单独标出.
        """
        sites = SITE_KEYS.keys()
        async with self._session() as session:
            people = (
                await session.exec(
                    select(col(Actor.id), col(Actor.name), col(Actor.birthday), col(Actor.provider_ids)).order_by(
                        col(Actor.id)
                    )
                )
            ).all()
            body: dict[int, dict[str, int]] = {}
            for key in ("height", "bust", "waist", "hip"):
                for actor_id, value in (await session.exec(select(col(Actor.id), col(getattr(Actor, key))))).all():
                    if actor_id is not None and value:
                        body.setdefault(int(actor_id), {})[key] = int(value)
            extra = {
                int(actor_id): (source_urls or {}, locked or [], str((origins or {}).get("birthday") or ""))
                for actor_id, source_urls, locked, origins in (
                    await session.exec(
                        select(
                            col(Actor.id),
                            col(Actor.source_urls),
                            col(Actor.locked_fields),
                            col(Actor.field_sources),
                        )
                    )
                ).all()
                if actor_id is not None
            }
            page: dict[int, dict[str, str]] = {}
            page_aliases: dict[int, dict[str, tuple[str, ...]]] = {}
            site_ids: dict[int, dict[str, dict[str, str]]] = {}
            for site in sites:
                for actor_id, name, listed, given in (
                    await session.exec(
                        select(
                            col(Actor.id),
                            func.json_extract(col(Actor.raw), f"$.{site}.name"),
                            func.json_extract(col(Actor.raw), f"$.{site}.aliases"),
                            func.json_extract(col(Actor.raw), f"$.{site}.provider_ids"),
                        )
                    )
                ).all():
                    if actor_id is None:
                        continue
                    if isinstance(name, str) and name:
                        page.setdefault(int(actor_id), {})[site] = name
                    if (names := _json_list(listed)) is not None:
                        page_aliases.setdefault(int(actor_id), {})[site] = tuple(str(n) for n in names if n)
                    if (mapping := _json_dict(given)) is not None:
                        site_ids.setdefault(int(actor_id), {})[site] = {
                            str(k): str(v) for k, v in mapping.items() if isinstance(v, str) and v
                        }
            failed: dict[int, set[str]] = {}
            for actor_id, site in (
                await session.exec(
                    select(col(ActorIdentityRecord.actor_id), col(ActorIdentityRecord.site)).where(
                        col(ActorIdentityRecord.status) != "accepted"
                    )
                )
            ).all():
                failed.setdefault(int(actor_id), set()).add(str(site))
            confirmed: dict[int, set[str]] = {}
            for actor_id, site in (
                await session.exec(
                    select(col(ActorIdentityRecord.actor_id), col(ActorIdentityRecord.site)).where(
                        col(ActorIdentityRecord.status) == "accepted", col(ActorIdentityRecord.common_films) >= 1
                    )
                )
            ).all():
                confirmed.setdefault(int(actor_id), set()).add(str(site))
            pinned = set(
                (
                    await session.exec(
                        select(col(FacetDedupReview.decided_canonical)).where(
                            col(FacetDedupReview.kind) == FacetKind.ACTOR,
                            col(FacetDedupReview.status) == FacetDedupStatus.RENAMED,
                        )
                    )
                ).all()
            )
            aliases: dict[int, list[str]] = {}
            for actor_id, name in (
                await session.exec(
                    select(col(ActorAlias.actor_id), col(ActorAlias.name)).order_by(
                        col(ActorAlias.actor_id), col(ActorAlias.position), col(ActorAlias.id)
                    )
                )
            ).all():
                aliases.setdefault(int(actor_id), []).append(str(name))
            films: dict[int, set[int]] = {}
            for actor_id, metadata_id in (
                await session.exec(select(col(MetadataActor.actor_id), col(MetadataActor.metadata_id)))
            ).all():
                films.setdefault(int(actor_id), set()).add(int(metadata_id))
        dmm_ids = await self.list_actor_dmm_ids()
        display = {int(i): str(n) for i, n, *_ in people if i is not None}
        mixed: dict[int, dict[str, tuple[str, ...]]] = {}
        for actor_id, ids in dmm_ids.items():
            # DMM 署名里的女优编号算一个站 (``dmm``): 只有一个编号才计票 (两个编号 = 实体里混了同名的两个人, 不计票); 页面名取实体自己的展示名.
            # 哪些编号算见 ``list_actor_dmm_ids`` (r18dev 的只认以展示名署名的).
            name = display.get(actor_id)
            if len(ids) == 1 and name:
                site_ids.setdefault(actor_id, {})["dmm"] = {"dmm": next(iter(ids))}
                page.setdefault(actor_id, {})["dmm"] = name
            elif len(ids) > 1 and name:
                mixed.setdefault(actor_id, {})["dmm"] = tuple(sorted(ids))  # 同名分人: 不计票, 但要在待审里看得到
        out: list[ActorDupInput] = []
        for actor_id, name, birthday, provider_ids in people:
            assert actor_id is not None
            source_urls, locked, birthday_source = extra[int(actor_id)]
            out.append(
                ActorDupInput(
                    id=int(actor_id),
                    name=str(name),
                    aliases=tuple(aliases.get(int(actor_id), ())),
                    provider_ids={str(k): str(v) for k, v in (provider_ids or {}).items() if v},
                    site_ids=site_ids.get(int(actor_id), {}),
                    source_urls={str(k): str(v) for k, v in source_urls.items() if v},
                    birthday=str(birthday) if birthday else None,
                    birthday_source=birthday_source,
                    films=frozenset(films.get(int(actor_id), ())),
                    page_names=page.get(int(actor_id), {}),
                    page_aliases=page_aliases.get(int(actor_id), {}),
                    identity_failed_sites=frozenset(failed.get(int(actor_id), ())),
                    confirmed_sites=frozenset(confirmed.get(int(actor_id), ())),
                    locked_fields=frozenset(str(f) for f in locked),
                    name_pinned=str(name) in pinned,
                    body=body.get(int(actor_id), {}),
                    mixed_ids=mixed.get(int(actor_id), {}),
                )
            )
        return await self._mark_nfo_films(out)

    async def _mark_nfo_films(self, actors: list[ActorDupInput]) -> list[ActorDupInput]:
        """(fork, Q548) 差一个字的对里的共同作品: 标出只靠旧 NFO 挂上某一方的那些 (``ActorDupInput.nfo_films``). 只读这几部的快照."""
        by_id = {a.id: a for a in actors}
        shared: dict[int, set[int]] = {}
        for first, second in one_char_candidates(actors):
            for film in by_id[first].films & by_id[second].films:
                shared.setdefault(film, set()).update((first, second))
        if not shared:
            return actors
        raws: dict[int, Mapping[str, object]] = {}
        async with self._session() as session:
            for chunk in chunks(sorted(shared)):
                for metadata_id, raw in (
                    await session.exec(select(col(Metadata.id), col(Metadata.raw)).where(col(Metadata.id).in_(chunk)))
                ).all():
                    raws[int(metadata_id or 0)] = raw or {}
        found: dict[int, set[int]] = {}
        for film, members in shared.items():
            for actor_id in members:
                actor = by_id[actor_id]
                if nfo_only_cast(raws.get(film, {}), (actor.name, *actor.aliases)):
                    found.setdefault(actor_id, set()).add(film)
        return [replace(a, nfo_films=frozenset(found[a.id])) if a.id in found else a for a in actors]

    async def get_metadata_numbers(self, ids: Collection[int]) -> dict[int, str]:
        """影片 id -> 番号 (只取这两列, 不读整行); 交叉署名核对用 (Q185)."""
        wanted = sorted(set(ids))
        out: dict[int, str] = {}
        async with self._session() as session:
            for chunk in chunks(wanted):
                for metadata_id, number in (
                    await session.exec(
                        select(col(Metadata.id), col(Metadata.number)).where(col(Metadata.id).in_(chunk))
                    )
                ).all():
                    if metadata_id is not None:
                        out[int(metadata_id)] = str(number)
        return out

    async def list_facet_dedup_declined(self, kind: FacetKind) -> list[frozenset[str]]:
        """用户判过不是同一个 (或合并后又撤销) 的名字集合; 查重不再提出它们."""
        async with self._session() as session:
            stmt = select(FacetDedupReview.names).where(
                col(FacetDedupReview.kind) == kind,
                col(FacetDedupReview.status).in_([FacetDedupStatus.REJECTED, FacetDedupStatus.UNDONE]),
                col(FacetDedupReview.source) != FacetDedupSource.AUTO_DISTINCT,  # (fork) 程序判的不同不是用户驳回
            )
            return [frozenset(names) for names in (await session.exec(stmt)).all()]

    async def facet_merge_undone(self, kind: FacetKind, names: Collection[str]) -> bool:
        """(fork) 这一组名字的自动合并在重审日志里撤销过. 那样撤销后行退回待审, 不在 ``list_facet_dedup_declined`` 里."""
        wanted = set(names)
        async with self._session() as session:
            stmt = (
                select(FacetDedupReview.names, ReviewRejudgeLog.follow_ups)
                .join(ReviewRejudgeLog, col(ReviewRejudgeLog.row_id) == col(FacetDedupReview.id))
                .where(
                    col(FacetDedupReview.kind) == kind,
                    col(ReviewRejudgeLog.row_table) == "facet_dedup_reviews",
                    col(ReviewRejudgeLog.outcome) == "auto",
                    col(ReviewRejudgeLog.undone_at).is_not(None),
                )
            )
            return any(
                set(known) == wanted and any(f.get("undo") == "facet_group" for f in follow_ups)
                for known, follow_ups in (await session.exec(stmt)).all()
            )

    async def list_auto_distinct(self, kind: FacetKind) -> list[FacetDedupReview]:  # (fork)
        """程序判定「不是同一个」的现行记录 (``source=auto_distinct``, 状态 ``rejected``); 查重每轮拿它核对依据."""
        async with self._session() as session:
            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.kind) == kind,
                col(FacetDedupReview.status) == FacetDedupStatus.REJECTED,
                col(FacetDedupReview.source) == FacetDedupSource.AUTO_DISTINCT,
            )
            return list((await session.exec(stmt)).all())

    async def sync_auto_distinct(  # (fork)
        self,
        kind: FacetKind,
        records: Mapping[frozenset[str], str],
        *,
        keep: Collection[frozenset[str]] = (),
    ) -> tuple[int, int]:
        """把程序判定「不是同一个」的记录对齐到 ``records`` (名字集合 → 依据): 没有的新增 (状态 ``rejected``, 影片数取现状), 理由变了的更新,
        现行记录里不在 ``records`` 也不在 ``keep`` 的撤回 (``withdrawn``, 理由前加撤回说明; 依据没了, 之后这一组重新判). 返回 (新增, 撤回).

        ``keep`` 是这一轮没有重新核对、但仍有效的记录 (如大模型判的不同: 只在名字不在库里或出现编号相同证据时由调用方单独撤回)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            existing = {
                frozenset(row.names): row
                for row in (
                    await session.exec(
                        select(FacetDedupReview).where(
                            col(FacetDedupReview.kind) == kind,
                            col(FacetDedupReview.status) == FacetDedupStatus.REJECTED,
                            col(FacetDedupReview.source) == FacetDedupSource.AUTO_DISTINCT,
                        )
                    )
                ).all()
            }
            now = _utcnow()
            added = withdrawn = 0
            for names, row in existing.items():
                if names not in records and names not in keep:
                    row.status = FacetDedupStatus.WITHDRAWN
                    row.reason = f"依据不再成立, 撤回, 这一组重新判定 | {row.reason}"
                    row.decided_at = now
                    session.add(row)
                    withdrawn += 1
            for names, reason in records.items():
                row = existing.get(names)
                if row is not None:
                    if row.reason != reason:
                        row.reason = reason
                        session.add(row)
                    continue
                found = await _entities_by_name(session, kind, sorted(names))
                if len(found) < len(names):
                    continue
                counts: dict[str, int] = {}
                for name, entity in found.items():
                    assert entity.id is not None
                    item = await get_facet(session, kind, entity.id)
                    counts[name] = item.count if item is not None else 0
                session.add(
                    FacetDedupReview(
                        kind=kind,
                        names=sorted(names),
                        counts=counts,
                        reason=reason,
                        source=FacetDedupSource.AUTO_DISTINCT,
                        status=FacetDedupStatus.REJECTED,
                        decided_at=now,
                    )
                )
                added += 1
            await session.commit()
            return added, withdrawn

    async def facet_name_pinned(self, kind: FacetKind, name: str) -> bool:
        """用户亲手把某个实体改成了 ``name`` (``status=renamed`` 的标记行); 自动来源不再改动这个展示名."""
        async with self._session() as session:
            stmt = select(FacetDedupReview.id).where(
                col(FacetDedupReview.kind) == kind,
                col(FacetDedupReview.status) == FacetDedupStatus.RENAMED,
                col(FacetDedupReview.decided_canonical) == name,
            )
            return (await session.exec(stmt)).first() is not None

    async def list_actor_renames(self, name: str) -> list[FacetDedupReview]:
        """(fork, B-07) 和展示名 ``name`` 有关的改名记录: 改成它的 (``decided_canonical``) 与从它改走的 (``names[0]``), 含已撤销的."""
        async with self._session() as session:
            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.kind) == FacetKind.ACTOR,
                col(FacetDedupReview.status).in_([FacetDedupStatus.AUTO_MERGED, FacetDedupStatus.UNDONE]),
                or_(
                    col(FacetDedupReview.decided_canonical) == name,
                    func.json_extract(col(FacetDedupReview.names), "$[0]") == name,
                ),
            )
            return list((await session.exec(stmt)).all())

    async def replace_pending_facet_dedup(
        self, kind: FacetKind, drafts: Sequence[tuple[FacetGroupDraft, dict[str, int]]]
    ) -> list[FacetDedupReview]:
        """一次查重的待审结果整体替换该分类原有的待审行 (每次查重都重新算, 旧的待审不留)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(
                sqla_delete(FacetDedupReview).where(
                    col(FacetDedupReview.kind) == kind,
                    col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
                    col(FacetDedupReview.source).not_in(_CASE_BY_CASE_SOURCES),
                )
            )
            # sougouwiki 与站点 id 核对 (Q185) 的待审行由演员刮削 / 存量核对 / 重复核对任务逐条追加, 查重不重算它们; 只清掉过时的:
            # 名字已对不上现存的展示名, 或这次查重给出了同一组名字.
            fresh = {frozenset(draft.names) for draft, _counts in drafts}
            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.kind) == kind,
                col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
                col(FacetDedupReview.source).in_(_CASE_BY_CASE_SOURCES),
            )
            kept: list[FacetDedupReview] = []
            for row in (await session.exec(stmt)).all():
                if frozenset(row.names) in fresh:
                    await session.delete(row)
                else:
                    kept.append(row)
            await _withdraw_stale_rows(session, kind, kept)  # (fork) 名字已对不上现存实体的记撤回, 不删
            await session.flush()
            rows = [
                FacetDedupReview(
                    kind=draft.kind,
                    names=list(draft.names),
                    counts=counts,
                    suggested_canonical=draft.suggested_canonical,
                    confidence=draft.confidence,
                    reason=draft.reason,
                    source=draft.source,
                    status=FacetDedupStatus.PENDING,
                    affected={BATCH_HOLD_KEY: draft.batch_hold} if draft.batch_hold else {},
                )
                for draft, counts in drafts
            ]
            session.add_all(rows)
            await session.commit()
            for row in rows:
                await session.refresh(row)
            return rows

    async def pending_same_person_ids(self, name: str) -> list[int]:
        """(fork, 用户 12-21 第 2 轮) 与展示名 ``name`` 的演员同在「可能同一人」待审里的演员 (含她自己) 的 id."""
        async with self._session() as session:
            return await pending_partner_ids(session, name)

    async def find_pending_facet_dedup(self, kind: FacetKind, names: Sequence[str]) -> FacetDedupReview | None:
        """同一组名字的待审行 (没有返回 ``None``)."""
        wanted = frozenset(names)
        async with self._session() as session:
            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.kind) == kind, col(FacetDedupReview.status) == FacetDedupStatus.PENDING
            )
            return next((row for row in (await session.exec(stmt)).all() if frozenset(row.names) == wanted), None)

    async def withdraw_unlinked_actor_pending(self, actor_id: int, gone: Collection[str]) -> int:
        """(fork, 审查第 3 轮) 演员 ``actor_id`` 刚撤掉别名 ``gone``: 只靠其中某个名字连到她的 sougouwiki 待审 (另一位的页面标题列着它) 失去依据, 记撤回; 返回条数.
        两边还有别的名字连着的不动; 行上还有别的来源的证据的只去掉这一条证据, 不撤. 不撤的话, 另一位在错别名撤掉之前处理过就多一条待审, 之后处理就没有, 结果随顺序变; 口径与重审同
        (``reviews/rejudge/facet_dedup.py``: 页面标题已不再命中另一个演员)."""

        def title_keys(actor: Actor) -> set[str]:
            page = (actor.raw or {}).get(FacetDedupSource.SOUGOUWIKI.value) or {}
            names = [page.get("name"), page.get("current_name"), *(page.get("aliases") or [])]
            return {match_key(n) for n in names if isinstance(n, str) and n} - {""}

        lost = {match_key(n) for n in gone} - {""}
        if not lost:
            return 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return 0

            async def known(person: Actor) -> set[str]:
                stored = select(ActorAlias.match_key).where(col(ActorAlias.actor_id) == person.id)
                return {match_key(person.name), *(await session.exec(stored)).all()} - {""}

            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.kind) == FacetKind.ACTOR,
                col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
            )
            withdrawn = 0
            for row in (await session.exec(stmt)).all():
                evidence = pending_evidence(row)
                if actor.name not in row.names or len(row.names) != 2:
                    continue
                if FacetDedupSource.SOUGOUWIKI not in [source for source, _ in evidence]:
                    continue
                other_name = next((n for n in row.names if n != actor.name), "")
                other = (await session.exec(select(Actor).where(col(Actor.name) == other_name))).first()
                if other is None or not (listed := title_keys(other)) & lost:
                    continue
                if listed & await known(actor) or title_keys(actor) & await known(other):
                    continue
                if left := [item for item in evidence if item[0] is not FacetDedupSource.SOUGOUWIKI]:
                    _set_pending_evidence(row, left)
                    session.add(row)
                    continue
                row.status = FacetDedupStatus.WITHDRAWN
                row.reason = f"连着两人的别名已撤掉, 页面标题不再命中另一个演员 | {row.reason}"
                row.decided_at = _utcnow()
                session.add(row)
                withdrawn += 1
            await session.commit()
            return withdrawn

    async def withdraw_stale_pending_facet_dedup(self, kind: FacetKind) -> int:
        """(fork) 该分类名字已对不上现存实体的待审行 (各来源) 记撤回, 返回条数. 自动查重只追加待审、不整体替换, 由它清掉过时的."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.kind) == kind, col(FacetDedupReview.status) == FacetDedupStatus.PENDING
            )
            withdrawn = await _withdraw_stale_rows(session, kind, list((await session.exec(stmt)).all()))
            await session.commit()
            return withdrawn

    async def has_pending_facet_dedup(self, kind: FacetKind, names: Collection[str]) -> bool:
        """(fork) 同一组名字已有待审行."""
        wanted = set(names)
        async with self._session() as session:
            stmt = select(FacetDedupReview.names).where(
                col(FacetDedupReview.kind) == kind, col(FacetDedupReview.status) == FacetDedupStatus.PENDING
            )
            return any(set(known) == wanted for known in (await session.exec(stmt)).all())

    async def add_pending_facet_dedup(self, draft: FacetGroupDraft) -> FacetDedupReview | None:
        """追加一条待审行 (影片数取现状快照). 已有同一组名字的待审行 (演员的把这条证据并进去)、或用户判过不是同一个、或名字对不上现状时返回 ``None``."""
        parts = split_declined(draft, await self.list_facet_dedup_declined(draft.kind))  # (fork)
        if parts != [draft]:
            added = [await self.add_pending_facet_dedup(part) for part in parts]
            return next((row for row in added if row is not None), None)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            wanted = frozenset(draft.names)
            known = (
                await session.exec(
                    select(FacetDedupReview.names, FacetDedupReview.status, FacetDedupReview.id).where(
                        col(FacetDedupReview.kind) == draft.kind,
                        col(FacetDedupReview.status).in_(
                            [FacetDedupStatus.PENDING, FacetDedupStatus.REJECTED, FacetDedupStatus.UNDONE]
                        ),
                        col(FacetDedupReview.source) != FacetDedupSource.AUTO_DISTINCT,  # (fork)
                    )
                )
            ).all()
            if any(
                status is not FacetDedupStatus.PENDING
                and (wanted <= frozenset(names) if len(wanted) > 1 else wanted == frozenset(names))
                for names, status, _ in known
            ):
                return None
            if same := [i for names, status, i in known if status is FacetDedupStatus.PENDING and set(names) == wanted]:
                # (审查第 3 轮) 别的来源的证据并进已有的行: 原来那条证据以后不成立了, 这一条还在
                row = await session.get(FacetDedupReview, same[0])
                if row is not None and draft.kind is FacetKind.ACTOR:
                    evidence = pending_evidence(row)
                    if draft.source not in [source for source, _ in evidence]:
                        _set_pending_evidence(row, [*evidence, (draft.source, draft.reason)])
                        session.add(row)
                        await session.commit()
                return None
            found = await _entities_by_name(session, draft.kind, draft.names)
            if len(found) < len(wanted):
                return None
            counts: dict[str, int] = {}
            for name, entity in found.items():
                assert entity.id is not None
                item = await get_facet(session, draft.kind, entity.id)
                counts[name] = item.count if item is not None else 0
            row = FacetDedupReview(
                kind=draft.kind,
                names=list(draft.names),
                counts={name: counts[name] for name in draft.names},
                suggested_canonical=draft.suggested_canonical,
                confidence=draft.confidence,
                reason=draft.reason,
                source=draft.source,
                status=FacetDedupStatus.PENDING,
                affected={
                    **({BATCH_HOLD_KEY: draft.batch_hold} if draft.batch_hold else {}),
                    **({NAMESAKE_KEY: True} if draft.namesake else {}),
                },
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def rename_actor_with_review(
        self, actor_id: int, new_name: str, draft: FacetGroupDraft
    ) -> FacetGroupMerge | None:
        """切换演员展示名 (旧名进别名, 影片出演者批量改写), 并在同一事务里记一条已自动合并的审核行供撤销.

        演员不存在、名字没变或新名已是另一个演员的展示名时返回 ``None``, 什么都不写.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None or actor.name == new_name:
                return None
            if (await _entities_by_name(session, FacetKind.ACTOR, [new_name])).get(new_name) is not None:
                return None
            old_name = actor.name
            item = await get_facet(session, FacetKind.ACTOR, actor_id)
            films = item.count if item is not None else 0
            change = await rename_link_facet(session, LINK_FACETS[FacetKind.ACTOR], actor_id, new_name)
            record = MergeRecord(
                canonical=new_name,
                sources=[old_name],
                renamed_from=old_name,
                changes=change.changes,
                rule_changes=change.rule_changes,
            )
            row = FacetDedupReview(
                kind=FacetKind.ACTOR,
                names=[old_name, new_name],
                counts={old_name: films, new_name: films},
                suggested_canonical=new_name,
                confidence=draft.confidence,
                reason=draft.reason,
                source=draft.source,
                status=FacetDedupStatus.AUTO_MERGED,
                decided_canonical=new_name,
                affected=record.model_dump(mode="json"),
                decided_at=_utcnow(),
            )
            session.add(row)
            await _void_sougouwiki_pending(session, FacetKind.ACTOR, [old_name])
            await session.commit()
            await session.refresh(row)
            return FacetGroupMerge(review=row, change=change)

    async def reject_facet_dedup(
        self, review_id: int, *, names: Collection[str] | None = None
    ) -> FacetDedupReview | None:
        """记为「不是同一个」. 不存在返回 None; 不是待审抛 ``ValueError``."""
        async with self._write_session() as session, reviewing(session, "review_facet") as keep:  # (fork)
            await acquire_write_lock(session)
            review = await session.get(FacetDedupReview, review_id)
            if review is None:
                return None
            if review.status is not FacetDedupStatus.PENDING:
                raise ValueError("该项已处理")
            if names is not None and set(names) != set(review.names):  # (fork) id 重新查重后会复用
                raise ValueError("这一组已经变了, 请刷新后再看")
            await keep.watch("facet_dedup_reviews", review_id)
            review.status = FacetDedupStatus.REJECTED
            review.decided_at = _utcnow()
            session.add(review)
            names = "、".join(review.names)
            await keep.commit(f"分类查重驳回: {names}", "facet_dedup_reviews", review_id)  # (fork)
            await session.refresh(review)
            return review

    async def decline_pending_actor_pair(self, names: Collection[str], reason: str) -> int:
        """(fork) 这一对演员的待审记「不是同一个」(``reason`` 写在原因前面), 返回条数."""
        wanted = set(names)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.kind) == FacetKind.ACTOR,
                col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
            )
            rows = [row for row in (await session.exec(stmt)).all() if set(row.names) == wanted]
            for row in rows:
                row.status = FacetDedupStatus.REJECTED
                row.reason = f"{reason} | {row.reason}"
                row.decided_at = _utcnow()
                session.add(row)
            await session.commit()
            return len(rows)

    async def list_program_declines(self, name: str | None, prefix: str, marker: str) -> list[tuple[int, list[str]]]:
        """(fork) 含 ``name`` 的、程序记的「不是同一个」演员行 ``(id, 名字组)``: 理由以 ``prefix`` 开头且第一段含 ``marker``.
        ``name`` 给 ``None`` 时全部取出 (批量挑人时一次读完)."""
        async with self._session() as session:
            stmt = select(FacetDedupReview.id, FacetDedupReview.names, FacetDedupReview.reason).where(
                col(FacetDedupReview.kind) == FacetKind.ACTOR,
                col(FacetDedupReview.status) == FacetDedupStatus.REJECTED,
                col(FacetDedupReview.reason).startswith(prefix),
            )
            return [
                (int(row_id), list(names))
                for row_id, names, reason in (await session.exec(stmt)).all()
                if row_id is not None and (name is None or name in names) and marker in reason.split(" | ", 1)[0]
            ]

    async def withdraw_program_decline(self, review_id: int, reason: str) -> bool:
        """(fork) 程序记的「不是同一个」改记撤回 (``reason`` 写在原因前面): 查重以后可以再提出.

        记一条重审日志, 可撤销; 用户撤销过的不再改."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(FacetDedupReview, review_id)
            if row is None or row.status is not FacetDedupStatus.REJECTED:
                return False
            undone = await session.exec(
                select(ReviewRejudgeLog.id).where(
                    col(ReviewRejudgeLog.row_table) == "facet_dedup_reviews",
                    col(ReviewRejudgeLog.row_id) == review_id,
                    col(ReviewRejudgeLog.outcome) == "withdraw",
                    col(ReviewRejudgeLog.undone_at).is_not(None),
                )
            )
            if undone.first() is not None:
                return False
            columns = ("status", "reason", "decided_at")
            before = capture(row, columns)
            row.status = FacetDedupStatus.WITHDRAWN
            row.reason = f"{reason} | {row.reason}"
            row.decided_at = _utcnow()
            session.add(row)
            session.add(
                ReviewRejudgeLog(
                    kind="facet_dedup",
                    row_table="facet_dedup_reviews",
                    row_id=review_id,
                    outcome="withdraw",
                    reason=reason,
                    before=before,
                    after=capture(row, columns),
                )
            )
            await session.commit()
            return True

    async def two_official_records(self, names: Sequence[str]) -> str | None:
        """(fork) 这些演员里有两条官方记录 (DMM 女优编号不同且资料站各有条目) 时返回说明."""
        async with self._session() as session:
            return await official_conflict(session, names)

    async def merge_facet_group(
        self,
        kind: FacetKind,
        names: Sequence[str],
        canonical: str,
        *,
        review: int | tuple[FacetGroupDraft, FacetDedupStatus],
        archive_actors: bool = True,  # (fork) 撤销要和合并前一样, 默认存档
        status: FacetDedupStatus = FacetDedupStatus.MERGED,  # (fork) 按审核行 id 合并时记成的状态; 重审记 AUTO_MERGED
        rejudge_log: dict[str, Any] | None = None,  # (fork) 给出时同事务写重审日志, 并把同类待审行改记撤回而不是删掉
        rename_single: bool = False,  # 组里只有一个现存实体、``canonical`` 是新名字时改名 (去掉「(自定义)」标记用), 不当作「合并不了」
        record: bool = False,  # (fork) 用户点的合并: 同一事务里记一条修改记录
        record_batch: str | None = None,  # (fork) 批量确认的几组记在同一批次, 可整批撤销
        follow_translations: bool = False,  # (fork) 自动查重: 标签译名表同一事务里跟着改名 (提交后再改, 中间被杀就补不回)
    ) -> FacetGroupMerge | None:
        """把一组重名并成 ``canonical``, 在同一个事务里记下审核行 (已有行改状态, 或按草稿新建).

        ``canonical`` 是现有实体 (不论在不在 ``names`` 里) 时并入它; 是新名字时, 组内影片最多 (打平取 id 最小)
        的实体改成这个名字, 其余并入. 不存在的名字跳过; 组里现存的实体不足以合并 (已被别处合并掉) 或审核行
        不存在时返回 ``None``, 什么都不写. 按审核行 id 合并时在写锁内再确认它仍是待审, 不是则抛 ``ValueError``.

        (fork) 自动合并 (记成 ``auto_merged``) 两条官方记录的演员一律不做, 只进待审, 返回 ``None``; 用户手工合并不拦.
        """
        outcome = status if isinstance(review, int) else review[1]
        if (
            kind == FacetKind.ACTOR
            and outcome is FacetDedupStatus.AUTO_MERGED
            and (why := await self.two_official_records([*names, canonical]))
        ):
            if not isinstance(review, int):  # 按行合并的本来就在待审
                draft = review[0]
                await self.add_pending_facet_dedup(
                    draft.model_copy(update={"reason": f"{draft.reason}; {why}: 不自动合并, 需要人工确认"})
                )
            return None
        async with self._write_session() as session:
            await acquire_write_lock(session)
            existing: FacetDedupReview | None = None
            if isinstance(review, int):
                existing = await session.get(FacetDedupReview, review)
                if existing is None:
                    return None
                if existing.status is not FacetDedupStatus.PENDING:
                    raise ValueError("该项已处理")
            found = await _entities_by_name(session, kind, [*names, canonical])
            members = [found[name] for name in dict.fromkeys(names) if name in found]
            counts: dict[str, int] = {}
            for name, entity in found.items():
                assert entity.id is not None
                item = await get_facet(session, kind, entity.id)
                counts[name] = item.count if item is not None else 0
            target = found.get(canonical)
            renamed_from: str | None = None
            entity_rows: FacetEntityRows | None = None  # (fork)
            change = FacetChange()
            activated = {  # (fork) 合并 / 改名前取: 之后来源实体就删了
                name: entity.activated_at
                for name, entity in found.items()
                if isinstance(entity, Series) and entity.activated_at is not None and name != canonical
            }
            if target is None:
                if len(members) < (1 if rename_single else 2):
                    return None
                target = min(members, key=lambda e: (-counts[e.name], e.id or 0))
                assert target.id is not None
                renamed_from = target.name
                entity_rows = await capture_entity_rows(
                    session, kind, target.id, {e.id for e in members if e.id is not None and e.id != target.id}
                )
                change = await _rename(session, kind, target.id, canonical)
                sources = [e for e in members if e.id != target.id]
            else:
                sources = [e for e in members if e.id != target.id]
                if not sources:
                    return None
            assert target.id is not None
            source_ids = {e.id for e in sources if e.id is not None}
            if renamed_from is None:  # (fork)
                entity_rows = await capture_entity_rows(session, kind, target.id, source_ids)
            actor_archive = (
                await capture_actor_archive(session, target.id, source_ids)
                if archive_actors and kind == FacetKind.ACTOR
                else None
            )
            merged = await _merge(session, kind, target.id, source_ids) if source_ids else FacetChange(item=change.item)
            if actor_archive is not None:
                await record_target_changes(session, actor_archive, target.id)
            if entity_rows is not None:  # (fork)
                await record_target_link(session, entity_rows, target.id)
            combined = FacetChange(
                item=merged.item,
                renames=[*change.renames, *merged.renames],
                changes=_combine_changes(change.changes, merged.changes),
                relinked=merged.relinked,
                aliased=sorted(
                    {*merged.aliased, *([renamed_from] if renamed_from and kind != FacetKind.ACTOR else [])}
                ),
                added_aliases=merged.added_aliases,
                source_aliases=merged.source_aliases,
                actor_protections=merged.actor_protections,
                rule_changes=[*change.rule_changes, *merged.rule_changes],
            )
            merge_record = MergeRecord(
                canonical=canonical,
                sources=[e.name for e in sources] + ([renamed_from] if renamed_from else []),
                renamed_from=renamed_from,
                changes=combined.changes,
                relinked=[  # (fork)
                    c for c in combined.relinked if c.metadata_id not in {d.metadata_id for d in combined.changes}
                ],
                rule_changes=combined.rule_changes,
                added_aliases=combined.added_aliases,
                source_aliases=combined.source_aliases,
                actor_protections=combined.actor_protections,
                actor_archive=actor_archive,
                series_activated=activated,
                entity_rows=entity_rows,
            )
            if kind == FacetKind.ACTOR:
                note_partner_recheck(session, [target.id])  # (fork) 演员刮削里并进了另一位: 那一位的影片变了, 重核
            if follow_translations and kind == FacetKind.TAG:  # (fork)
                known: set[int] = set()
                for rename in combined.renames:
                    for snapshot in await follow_translation_rows(session, rename.old, rename.new, mark_manual=False):
                        if snapshot.id not in known:  # 同一行只记最早的值
                            known.add(snapshot.id)
                            merge_record.translation_rows.append(snapshot)
            now = _utcnow()
            if existing is not None:
                row = existing
                row.status = status
            else:
                assert not isinstance(review, int)
                draft, status = review
                row = FacetDedupReview(
                    kind=draft.kind,
                    names=list(draft.names),
                    counts={name: counts.get(name, 0) for name in draft.names},
                    suggested_canonical=draft.suggested_canonical,
                    confidence=draft.confidence,
                    reason=draft.reason,
                    source=draft.source,
                    status=status,
                )
            row.decided_canonical = canonical
            row.affected = merge_record.model_dump(mode="json")
            row.decided_at = now
            session.add(row)
            await session.flush()
            await _void_sougouwiki_pending(
                session,
                kind,
                merge_record.sources,
                keep_id=existing.id if existing else None,
                withdraw_log=rejudge_log,
            )
            if rejudge_log is not None and row.id is not None:  # (fork)
                session.add(
                    ReviewRejudgeLog(
                        task_id=rejudge_log.get("task_id"),
                        kind=str(rejudge_log["kind"]),
                        row_table="facet_dedup_reviews",
                        row_id=row.id,
                        outcome="auto",
                        reason=str(rejudge_log.get("reason", "")),
                        before={"status": FacetDedupStatus.PENDING.value},
                        after={"status": row.status.value},
                        follow_ups=[{"undo": "facet_group", "canonical": canonical, "sources": merge_record.sources}],
                    )
                )
            if record and row.id is not None:  # (fork) 修改记录和合并一起提交; 留档写不进就整个不做
                label = _KIND_LABELS.get(kind, "条目")
                async with recording(
                    session,
                    kind=MERGE_KIND,
                    title=f"合并{label}: {'、'.join(merge_record.sources)} → {canonical}",
                    action="merge",
                    entity=str(_entity_model(kind).__tablename__),
                    entity_id=target.id,
                    payload={"review_id": row.id, "reopen": existing is not None},
                    batch=record_batch,
                ) as entry:
                    await entry.commit()
            else:
                await session.commit()
            await session.refresh(row)
            return FacetGroupMerge(review=row, change=combined)

    async def record_facet_dedup_translation_rows(self, review_id: int, rows: Sequence[TagTranslationSnapshot]) -> None:
        """把合并后译名表跟着改名的行记进审核行, 撤销时还原; 同一行只记最早的值."""
        if not rows:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(FacetDedupReview, review_id)
            if review is None or review.status not in _UNDOABLE:
                return
            record = MergeRecord.model_validate(review.affected)
            known = {row.id for row in record.translation_rows}
            record.translation_rows.extend(row for row in rows if row.id not in known)
            review.affected = record.model_dump(mode="json")
            session.add(review)
            await session.commit()

    async def undo_facet_group(
        self,
        review_id: int,
        *,
        rejudge_log_id: int | None = None,
        reopen: bool = False,
        then: Callable[[AsyncSession, MergeRecord, FacetDedupReview], Awaitable[None]] | None = None,
    ) -> FacetUndo | None:
        """撤销一次合并: 还原合并写下的别名规则, 把名字仍是标准名的影片改回旧值. 不存在返回 None.

        不是已合并抛 ``ValueError``; 合并后相关规则又被改过抛 ``UndoConflictError`` (什么都不改).
        影片分类按合并前的整行放回 (编号、收藏); 演员: 并掉的实体按名字重新建出来 (连同原来的别名), 有存档的合并 (``archive_actors``) 另按存档还原主实体被改的字段、
        并掉的演员的整行与级联删除的关联行.
        自填新名时, 爬取侧分类不把标准名实体改回旧名 (它可能已被别的影片用上), 旧名实体新建, 标准名实体在没人用时才删.
        (fork) ``then``: 还原完、提交前在同一事务里接着改 (程序撤回合并用, ``repos/actor_unmerge.py``).
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            review = await session.get(FacetDedupReview, review_id)
            if review is None:
                return None
            if review.status not in _UNDOABLE:
                raise ValueError("只有已合并的项可以撤销")
            record = MergeRecord.model_validate(review.affected)
            kind = review.kind
            # (fork) 合并目标后来又被并走了: 先撤早的这次会把影片归错, 要倒着撤
            if later := await _merged_away(session, review, record.canonical):
                raise ValueError(f"「{record.canonical}」后来又并进了「{later}」, 请先撤销那一次合并")
            await revert_rule_changes(session, kind, record.rule_changes)
            entities = await _entities_by_name(session, kind, [record.canonical])
            canonical_entity = entities.get(record.canonical)
            if kind == FacetKind.ACTOR:
                if canonical_entity is not None and record.added_aliases:
                    await session.exec(
                        sqla_delete(ActorAlias).where(
                            col(ActorAlias.actor_id) == canonical_entity.id,
                            col(ActorAlias.name).in_(record.added_aliases),
                        )
                    )
                if record.renamed_from and canonical_entity is not None:
                    taken = await _entities_by_name(session, kind, [record.renamed_from])
                    if record.renamed_from not in taken:
                        if review.source is FacetDedupSource.SOUGOUWIKI and record.sources == [record.renamed_from]:
                            # sougouwiki 的改名是展示名与别名互换; 撤销换回去, 新名仍挂在别名里 (改名前的状态).
                            assert isinstance(canonical_entity, Actor)
                            await swap_actor_display_name(
                                session, canonical_entity, record.canonical, record.renamed_from
                            )
                        else:
                            await session.exec(
                                sqla_delete(ActorAlias).where(
                                    col(ActorAlias.actor_id) == canonical_entity.id,
                                    col(ActorAlias.name) == record.renamed_from,
                                )
                            )
                        canonical_entity.name = record.renamed_from
                        canonical_entity.updated_at = _utcnow()
                        session.add(canonical_entity)
                        await session.flush()
            name_conflicts: list[str] = []
            target_restore = TargetRestore()
            if kind == FacetKind.ACTOR:
                # 先把源演员连同别名建回, 重建关联行时这部片采纳的写法才能按别名挂回源演员, 不新建展示名实体.
                name_conflicts = await _restore_source_actors(session, record, canonical_entity)
                if record.actor_archive is not None and isinstance(canonical_entity, Actor):
                    target_restore = await restore_target_fields(session, record.actor_archive, canonical_entity)
                    await take_back_tags(session, record.actor_archive, canonical_entity.id or 0)  # (fork)
            if record.entity_rows is not None:  # (fork) 先按原行建回实体, 改回影片时才不会另建一个
                await restore_source_rows(session, kind, record.entity_rows, [*record.changes, *record.relinked])
            restored = await restore_facet_values(
                session, kind, [*record.changes, *record.relinked], adopt_aliases=kind == FacetKind.ACTOR
            )
            relinked = {c.metadata_id for c in record.relinked}  # (fork) 只重建关联行, 不算改回的片
            restored = [c for c in restored if c.metadata_id not in relinked]
            # (fork) 撤销后标准名已不存在 (改名撤回): 涉及它的待审行作废, 免得和撤回后重新提出的同组待审重复
            if record.canonical not in await _entities_by_name(session, kind, [record.canonical]):
                await _void_sougouwiki_pending(session, kind, [record.canonical], keep_id=review.id)
            if kind == FacetKind.TAG:
                await _restore_translation_rows(session, record)
            if kind != FacetKind.ACTOR:
                await _restore_named_entities(session, kind, record)
            if record.entity_rows is not None:  # (fork)
                await restore_entity_marks(session, kind, record.entity_rows)
            if reopen and rejudge_log_id is None:  # (fork) 确认的待审退回待审
                review.status = FacetDedupStatus.PENDING
                review.decided_at = None
                review.decided_canonical = None
                review.affected = {}
            elif rejudge_log_id is None:
                review.status = FacetDedupStatus.UNDONE
                review.decided_at = _utcnow()
            else:  # (fork) 撤销重审的自动合并: 行回到待审 (不是「已撤销」), 同一次合并连带撤回的行也回待审, 日志同事务盖章
                review.status = FacetDedupStatus.PENDING
                review.decided_at = None
                review.decided_canonical = None
                review.affected = {}
                await _undo_rejudge_merge_logs(session, review_id, rejudge_log_id)
            if then is not None:  # (fork)
                await session.flush()
                await then(session, record, review)
            session.add(review)
            await session.commit()
            await session.refresh(review)
            return FacetUndo(
                review=review,
                restored=restored,
                skipped=len(record.changes) - len(restored),
                skipped_fields=target_restore.skipped_fields,
                skipped_groups=target_restore.skipped_groups,
                name_conflicts=name_conflicts,
            )
