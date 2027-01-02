import asyncio
import copy
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path, PurePath
from typing import Any, NamedTuple, Unpack, cast

import structlog
from pydantic import ValidationError
from sqlalchemy import ColumnElement, func, literal_column, or_, text, update
from sqlalchemy import delete as sqla_delete
from sqlalchemy import select as sa_select  # (fork)
from sqlalchemy.orm.attributes import flag_modified
from sqlalchemy.sql.functions import count
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ... import failures  # (fork)
from ...aggregate.content_retype import retyped  # (fork)
from ...aggregate.edition_decision import evidence_snapshots
from ...aggregate.maker_composite import MakerLexicon  # (fork)
from ...aggregate.rating import compute_rating, score_counts_from_raw, valid_score_count
from ...aggregate.series_gate import SeriesCensus  # (fork)
from ...aggregate.stale import (
    IDENTITY_DISPUTED,
    IDENTITY_MARK,
    StalePlan,
    clear_released_marks,
    is_identity_marked,
    is_stale,
    merge_raw_keep_stale,
    release_identity_marks,
    stale_sites,
)
from ...compilation.filters import CompilationFilter  # (fork)
from ...config.manager import RatingConfig, RatingMode
from ...enums import ActorGender, CompletenessItem, Language, MetadataField
from ...lineage.guard import (
    annotate_cast_films,
    lineage_entry,
    lineage_write,
    note_source,
    set_decided_by,
)
from ...parsing import ContentType, Mosaic, infer_content_type
from ...performer_flag.filters import PerformerFlagFilter  # (fork)
from ...undo import BATCH_SIZE, Recorder, Staged, new_batch, recording, staged  # (fork)
from ...undo.restore import YIELD_SECONDS  # (fork)
from ...utils.collections import unique_ids
from ...utils.text import decode_entities, normalize_long_text
from ..actor_lookup import CAST_CREDITS_KEY, CREATED_ACTORS_KEY
from ..completeness import missing_condition, source_none_condition, stats_columns
from ..discard import DeletedFilm, DiscardedCountMismatch, DiscardRecord, PackFile
from ..facet_rules import RulesByKind
from ..maker_lexicon import load_maker_lexicon, maker_origins  # (fork)
from ..models import (
    Actor,
    Comment,
    DiscardPack,
    FacetFilmRule,
    FacetFilmRuleRemoval,
    FacetKind,
    MediaFile,
    Metadata,
    MetadataActor,
    MetadataDirector,
    MetadataSortField,
    MetadataTag,
    MetadataUserTag,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
    Publisher,
    Resource,
    Series,
    SortOrder,
    Studio,
    has_subtitle_predicate,
    metadata_not_discarded,
    metadata_number_predicate,
    metadata_vr_predicate,
)
from ..plot_translation import PlotTranslationFilter, plot_is_untranslated, plot_translation_clause  # (fork)
from ..raw_archive import (
    REASON_FILM_DELETED,
    REASON_MERGE_DISCARDED,
    archive_raw_changes,
    archive_snapshot,
    record_field_change,
)
from ..removal_log import record_media
from ..repo_types import (
    MANUAL_FIELD_SOURCE,
    MetadataFields,
    MetadataMatchGroup,
    WriteMode,
    _metadata_has_files_clause,
    _metadata_linked_file_exists,
    _metadata_mosaic_predicate,
    _metadata_primary_order,
    _metadata_uncensored_predicate,
    _utcnow,
    check_user_rating,
    user_evidence_fields,
)
from ..review_rejudge_models import RejudgeSettleHook  # (fork)
from ..series_census import load_series_census  # (fork)
from ..series_state import BackfillResult, backfill_activation, note_series
from ..series_state import is_active as series_is_active
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .facet_helpers import (
    apply_facet_rules_in_memory,
    apply_facet_rules_to_metadata,
    cascade_delete_metadata,
    clean_actor_names,
    load_all_rules,
    load_rules_for_names,
    resolve_scalar_facet_names,
    select_facet_link_ids,
    sync_metadata_facets,
)
from .media import sync_definition
from .name_search import film_match  # (fork)
from .orphans import film_facet_names, prune_dropped_facets
from .review_record import reviewing  # (fork)

logger = structlog.get_logger()


_SHORT_TEXT_COLUMNS = ("title", "studio", "publisher", "series")


def _normalize_text_fields(fields: MetadataFields) -> MetadataFields:
    """长文本列在落库前归一 (与聚合输出同一函数, 幂等).

    覆盖面是全部写库路径: 首刮 / 补刮 / merge / REST PATCH / Agent 工具都经这两个写方法.
    """
    out: dict[str, Any] = dict(fields)
    plot = fields.get("plot")
    if isinstance(plot, str):
        out["plot"] = normalize_long_text(plot)
    # (fork) 短字段的 HTML 实体也在落库时解码 (幂等), 与聚合输出同一函数.
    for name in _SHORT_TEXT_COLUMNS:
        value = fields.get(name)
        if isinstance(value, str):
            out[name] = decode_entities(value)
    for name in ("directors", "tags"):
        items = fields.get(name)
        if isinstance(items, list) and all(isinstance(x, str) for x in items):
            out[name] = [decode_entities(x) for x in items]
    return cast(MetadataFields, out)


def _image_signature(
    metadata: Metadata,
) -> tuple[list[str], list[str], list[tuple[str, list[str]]]]:
    """封面与剧照的来源字段; 变化即向量失效 (缩略图作为封面回退, 一并纳入).

    剧照按站点分组且首站即取值, 语义索引只取第一个有落盘图片的站点
    (见 ``semantic/service.py::_resolve_images``), 因此键序参与真值, 比较不能交给 dict 的 ``==``.
    """
    return (metadata.poster_urls, metadata.thumb_urls, list(metadata.extrafanart_urls.items()))


def _flag_ordered(instance: Metadata, keys: Iterable[str]) -> None:
    """让顺序敏感列的键序变化触发 UPDATE.

    SQLAlchemy 判列是否变化用 ``==``, 而 dict 相等不看顺序; 首项即取值的列 (``_ORDERED_MAPPING_COLUMNS``)
    因此必须显式标脏, 否则改了字段优先级重新刮削仍读到旧的首站.
    """
    for key in keys:
        if key in _ORDERED_MAPPING_COLUMNS:
            flag_modified(instance, key)


def _write_columns(instance: Metadata, fields: MetadataFields) -> None:
    """逐列写入, 再按 ``_ORDERED_MAPPING_COLUMNS`` 标脏."""
    for key, value in fields.items():
        setattr(instance, key, value)
    _flag_ordered(instance, fields)


def _new_cast_names(old: Mapping[str, Any] | None, new: Mapping[str, Any] | None) -> set[str]:
    """(fork, Q601) 新的网上快照出演名单里、写库前任何快照都没有过的名字 (旧 NFO、带旧数据或身份标记的不算新依据)."""
    if not new:
        return set()

    def names(raw: Mapping[str, Any], *, current: bool) -> set[str]:
        found: set[str] = set()
        for snap in raw.values():
            if not isinstance(snap, Mapping):
                continue
            if current and (is_stale(snap) or is_identity_marked(snap)):
                continue
            for actor in snap.get("actors") or ():
                name = actor.get("name") if isinstance(actor, Mapping) else actor
                if isinstance(name, str) and name.strip():
                    found.add(name.strip())
        return found

    # 旧 NFO 的署名不算新依据
    return names(evidence_snapshots(new), current=True) - names(old or {}, current=False)


def _without_raw_sites(raw: Mapping[str, Any], sites: Collection[str]) -> dict[str, Any]:
    """去掉指定站的快照; 键是站名或带语言的节点 ``site:lang``."""
    if not sites:
        return dict(raw)
    drop = set(sites)
    return {key: value for key, value in raw.items() if key.split(":", 1)[0] not in drop}


async def _delete_cascading_children(session: AsyncSession, metadata_ids: list[int]) -> None:
    """(fork) 外键声明了 ``ON DELETE CASCADE`` 指向 ``metadata.id`` 的子表, 显式删这些影片的行 (不依赖连接上的外键开关).
    子表由表定义枚举, 新增的子表自动带上; 只删 ``ON DELETE CASCADE`` 的, 其它引用 (如 ``media_files``) 不动."""
    from sqlmodel import SQLModel

    for table in SQLModel.metadata.sorted_tables:
        for fk in table.foreign_keys:
            if fk.column.table.name != "metadata" or fk.column.name != "id":
                continue
            if (fk.ondelete or "").upper() != "CASCADE":
                continue
            for chunk in chunks(metadata_ids):
                await session.exec(sqla_delete(table).where(fk.parent.in_(chunk)))  # type: ignore[call-overload]


def _film_record(films: Sequence[Metadata], action: str, batch: str | None) -> dict[str, Any]:
    """(fork) 删片的撤销记录抬头."""
    numbers = [f"{f.number}|{f.variant}" if f.variant else f.number for f in films]
    title = (
        f"删除影片 {numbers[0]}" if len(films) == 1 else f"批量删除影片 {len(films)} 部 ({'、'.join(numbers[:3])} 等)"
    )
    return {
        "kind": "film_delete",
        "title": title,
        "action": action,
        "entity": "metadata",
        "entity_id": films[0].id if len(films) == 1 else None,
        "batch": batch,
    }


_FILM_LINKS = ("metadata_actors", "metadata_directors", "metadata_tags")
"""(fork) 影片自己的名单关联表."""


async def _keep_film(recorder: Recorder, metadata_id: int) -> None:
    """(fork, Q627) 改之前取影片行与名单关联: 值、锁、来源一起进修改记录."""
    await recorder.capture_rows("metadata", "id", [metadata_id], full=True)
    for table in _FILM_LINKS:
        await recorder.capture_rows(table, "metadata_id", [metadata_id], full=True)


def _film_change(metadata: Metadata, kind: str, title: str) -> dict[str, Any]:
    """(fork, Q627) 手改一部影片的修改记录抬头."""
    return {
        "kind": kind,
        "title": f"{title}: {metadata.number}",
        "action": "update",
        "entity": "metadata",
        "entity_id": metadata.id,
    }


def _archive_deleted_film(metadata: Metadata) -> None:
    """删除影片会级联删掉整份 ``raw``: 删之前把各站快照归档 (重刮拿不回已下架来源的资料)."""
    archive_raw_changes(
        kind="metadata",
        subject_id=metadata.id,
        subject=metadata.number,
        old=metadata.raw,
        new={},
        reason=REASON_FILM_DELETED,
    )


def _merge_raw_snapshots(
    target: Mapping[str, Mapping[str, object]],
    sources: Sequence[Mapping[str, Mapping[str, object]]],
) -> dict[str, dict[str, object]]:
    """按站点补入来源快照: 目标已有的站点保持不变, 来源之间按传入顺序先到先得."""
    merged = {site: dict(snapshot) for site, snapshot in target.items()}
    for source in sources:
        for site, snapshot in source.items():
            merged.setdefault(site, dict(snapshot))
    return merged


#: 手改字段时不记改前改后的键: ``raw`` 有自己的快照归档, ``field_sources`` 只是来源记账.
_UNTRACKED_FIELDS = frozenset({"raw", "field_sources"})

# 锁字段 (MetadataField) ↔ Metadata 列名; 仅 extrafanart / score 两名不同.
_LOCK_FIELD_COLUMN: dict[MetadataField, str] = {
    MetadataField.TITLE: "title",
    MetadataField.PLOT: "plot",
    MetadataField.ACTORS: "actors",
    MetadataField.DIRECTORS: "directors",
    MetadataField.TAGS: "tags",
    MetadataField.SERIES: "series",
    MetadataField.RELEASE: "release",
    MetadataField.RUNTIME: "runtime",
    MetadataField.PUBLISHER: "publisher",
    MetadataField.STUDIO: "studio",
    MetadataField.POSTER_URLS: "poster_urls",
    MetadataField.THUMB_URLS: "thumb_urls",
    MetadataField.TRAILER_URLS: "trailer_urls",
    MetadataField.EXTRAFANART: "extrafanart_urls",
    MetadataField.SCORE: "scores",
}
_LOCK_COLUMN_FIELD: dict[str, MetadataField] = {column: field for field, column in _LOCK_FIELD_COLUMN.items()}
KEEPABLE_FIELDS: frozenset[MetadataField] = frozenset(_LOCK_FIELD_COLUMN)
"""``upsert_metadata(keep_fields=...)`` 能保持库里现值的字段."""


def _unchanged_since_plan(
    meta: Metadata, plan: Mapping[MetadataField, tuple[object, str | None]], manual_reviews: Collection[str] = ()
) -> set[str]:
    """规划解锁之后值或来源没有变过、也不是手动写入的字段名: 只有它们可以在写库事务里解锁.

    用户证据 (``user_evidence_fields``: 用户记录 / 手动来源 / ``MANUAL`` 判定行 ``manual_reviews``) 在规划之后出现的也不解:
    用户把锁解开再锁上 (值没变) 时, 值与来源都对得上, 只有用户记录能看出这把锁已经是用户的了.
    """
    columns = {_LOCK_FIELD_COLUMN[name] for name in plan}
    values = meta.model_dump(include=columns)
    sources = meta.field_sources or {}
    mine = user_evidence_fields(meta.user_locked_fields, sources, manual_reviews)
    return {
        str(name)
        for name, (value, source) in plan.items()
        if values.get(_LOCK_FIELD_COLUMN[name]) == value
        and sources.get(str(name)) == source
        and source != MANUAL_FIELD_SOURCE
        and str(name) not in mine
    }


#: 首项即取值、因此顺序参与真值的映射列. 写入这两列时, 仅键序变化也要落库.
_ORDERED_MAPPING_COLUMNS: frozenset[str] = frozenset({"extrafanart_urls", "scores"})


def _locked_fields_of(meta: Metadata) -> set[MetadataField]:
    """库内锁定集合; 非法存量值忽略."""
    return _valid_locked_fields(meta.locked_fields)


def _valid_locked_fields(names: Iterable[str] | None) -> set[MetadataField]:
    """(fork) 存量锁定字段名里合法的那些."""
    locked: set[MetadataField] = set()
    for name in names or []:
        try:
            locked.add(MetadataField(name))
        except ValueError:
            continue
    return locked


def _discard_record(film: Metadata) -> DiscardRecord | None:
    try:
        return DiscardRecord.model_validate(film.discard or {})
    except ValidationError:
        return None


async def _register_packs(
    session: AsyncSession, film: Metadata, record: DiscardRecord, files: Mapping[str, PackFile] | None = None
) -> None:
    """(fork) 弃置记录里的每个包写进 ``discard_packs``, 由调用方提交. ``files``: 这次刚写出的包 (路径 -> 大小与 SHA-1)."""
    for archive in record.archives:
        for kind, path, key_id, password_id in (
            ("video", archive.archive_path, archive.key_id, archive.password_id),
            ("data", archive.data_path, archive.data_key_id, archive.data_password_id),
            ("internal", archive.internal_path, archive.internal_key_id, archive.internal_password_id),
        ):
            if path:
                pack = DiscardPack(
                    number=film.number,
                    variant=film.variant,
                    kind=kind,
                    path=path,
                    key_id=key_id,
                    password_id=password_id,
                    written_at=film.discarded_at or _utcnow(),
                )
                await _register_pack(session, pack, (files or {}).get(path))


async def _register_pack(session: AsyncSession, pack: DiscardPack, fresh: PackFile | None) -> None:
    """(fork) 登记一个包, 由调用方提交. ``fresh``: 这次刚写出时的大小与 SHA-1; 不是刚写的为 ``None``.

    同一路径: 指纹或钥匙编号相同的行就地更新; 否则接手打包前占的 ``writing`` 行或新增, 原来的行标 ``replaced`` (不删).
    重新写过的行丢掉旧文件的大小、SHA-1 与上传信息, 并从「待补还原」回到 ``active``.
    """
    rows = list((await session.exec(select(DiscardPack).where(col(DiscardPack.path) == pack.path))).all())
    writing = [r for r in rows if r.state == "writing"]
    kept = [r for r in rows if r.state != "writing"]
    row = next((r for r in kept if pack.password_id is not None and r.password_id == pack.password_id), None)
    row = row or next((r for r in kept if pack.key_id is not None and r.key_id == pack.key_id), None)
    if row is None and pack.password_id is None and pack.key_id is None:
        row = next((r for r in kept if r.password_id is None and r.key_id is None), None)
    if row is None:
        row = writing.pop(0) if writing else None
    rewritten = fresh is not None
    if row is None:
        row = pack
    elif rewritten or row.state == "writing" or row.password_id != pack.password_id:
        rewritten = True
        row.written_at = _utcnow()
        row.retired_at = None
        row.remote_id = row.remote_path = row.uploaded_at = None
    if rewritten:
        row.size, row.sha1 = (fresh.size, fresh.sha1) if fresh is not None else (None, None)
    for other in kept:
        if other is not row and other.state != "replaced":
            other.state = "replaced"
            session.add(other)
    for leftover in writing:
        await session.delete(leftover)
    await session.flush()
    if rewritten or row.state != "restore_pending":
        row.state = "active"
    row.number, row.variant, row.kind = pack.number, pack.variant, pack.kind
    row.key_id, row.password_id = pack.key_id, pack.password_id
    session.add(row)


def _derive_rating(meta: Metadata, cfg: RatingConfig) -> float | None:
    """按当前 scores / raw 与锁定集合派生综合评分; 评分被锁定时取用户所定的首值.

    评分人数取自**全部**快照 (含带 ``_stale`` 的): 权重只对 ``scores`` 里有分的站生效, 而 ``scores`` 是聚合真正用到的站
    (含重新请求失败后退回使用的旧快照), 人数必须从同一份快照里取, 不能按假定人数 (与 ``current_sources`` 的口径一致: 被聚合用到的就算).
    """
    return compute_rating(
        meta.scores or {},
        score_counts_from_raw(meta.raw or {}),
        cfg,
        locked=MetadataField.SCORE in _locked_fields_of(meta),
    )


#: 全库重算每批行数, 每批各占一次写锁.
_RATING_BATCH_SIZE = 500

#: (fork) ``{站: raw 里该站的 score_count}``, 只取 ``scores`` 里的站 (``compute_rating`` 只查这些), 不读整个 raw.
#: 路径里的站键先转义反斜杠再转义双引号, 否则取不到值 (或 bad JSON path).
#: 用 ``->`` 而非 ``->>``: 保留 JSON 类型, 布尔与字符串不会变成数.
_SCORE_COUNTS_SQL = (
    r"""(SELECT json_group_object(s.key, metadata.raw -> ('$."' || replace(replace(s.key, '\', '\\'), '"', '\"') """
    """|| '".score_count')) """
    "FROM json_each(metadata.scores) s)"
)


def _without_user_rating(fields: MetadataFields) -> MetadataFields:
    """AUTO 写入 (刮削) 不得触及个人评分; 它只由用户经 MANUAL 写入."""
    if "user_rating" not in fields:
        return fields
    return cast("MetadataFields", {key: value for key, value in fields.items() if key != "user_rating"})


def _filter_locked(
    fields: MetadataFields, locked: set[MetadataField], existing_sources: Mapping[str, str]
) -> MetadataFields:
    """AUTO 写入: 跳过锁定列, ``field_sources`` 保留锁定字段的既有来源."""
    if not locked:
        return fields
    locked_columns = {_LOCK_FIELD_COLUMN[field] for field in locked}
    filtered = cast("MetadataFields", {key: value for key, value in fields.items() if key not in locked_columns})
    sources = filtered.get("field_sources")
    if sources is not None:
        preserved = {key: value for key, value in existing_sources.items() if key in locked}
        merged = {**preserved, **{key: value for key, value in sources.items() if key not in locked}}
        filtered = cast("MetadataFields", {**filtered, "field_sources": merged})
    return filtered


def _keep_fields(
    fields: MetadataFields, keep: Collection[MetadataField], keep_links: bool, existing_sources: Mapping[str, str]
) -> MetadataFields:
    """(fork) 按部分重刮: 范围外的字段列保持库里现值 (不改锁); ``field_sources`` 里这些字段也沿用旧来源.

    ``keep_links`` 为真时外部 ID 与来源网址也不动. 发售日保持时两个分日期一起保持.
    """
    columns = {_LOCK_FIELD_COLUMN[field] for field in keep}
    if MetadataField.RELEASE in keep:
        columns |= {"release_physical", "release_digital"}
    if keep_links:
        columns |= {"external_ids", "source_urls"}
    kept: dict[str, Any] = {key: value for key, value in fields.items() if key not in columns}
    sources: Mapping[str, str] | None = kept.get("field_sources")
    if sources is not None:
        names = {str(field) for field in keep}
        kept["field_sources"] = {
            **{key: value for key, value in sources.items() if key not in names},
            **{key: value for key, value in existing_sources.items() if key in names},
        }
    return cast("MetadataFields", kept)


def _merge_auto_locks(fields: MetadataFields, locked: set[MetadataField]) -> list[str]:
    """MANUAL 写入: 把本次写入的可锁列并入锁定集."""
    written = {_LOCK_COLUMN_FIELD[key] for key in fields if key in _LOCK_COLUMN_FIELD}
    return [str(field) for field in MetadataField if field in locked | written]


def _set_locks(meta: Metadata, locked: Collection[str], *, user_added: Collection[str] = ()) -> None:
    """写锁定集合, 并让 ``user_locked_fields`` 跟着: 只留仍锁着的; ``user_added`` 里的 (用户这次加的) 并入.

    ``locked_fields`` 按 ``MetadataField`` 枚举顺序, 不认识的锁名 (旧版本遗留) 排在末尾并保持原来的先后; ``user_locked_fields`` 按字母序.
    """
    wanted = {*locked}
    known = {str(field) for field in MetadataField}
    legacy_names = [name for name in dict.fromkeys([*(meta.locked_fields or []), *locked]) if name not in known]
    meta.locked_fields = [str(field) for field in MetadataField if str(field) in wanted] + [
        name for name in legacy_names if name in wanted
    ]
    kept = {*(meta.user_locked_fields or []), *user_added} & wanted
    meta.user_locked_fields = sorted(kept)


async def _user_locked_names(session: AsyncSession, meta: Metadata) -> set[str]:
    """库里仍锁着、且有用户证据的字段名 (同一事务里读; 口径见 ``user_evidence_fields``)."""
    manual = (
        await session.exec(
            select(col(NfoFieldReview.field)).where(
                col(NfoFieldReview.metadata_id) == meta.id, col(NfoFieldReview.status) == NfoReviewStatus.MANUAL
            )
        )
    ).all()
    evidence = user_evidence_fields(meta.user_locked_fields, meta.field_sources, [str(f) for f in manual])
    return {name for name in meta.locked_fields or [] if name in evidence}


def name_probe(meta: Metadata) -> Metadata:
    """(fork) 只带名字规整要读的列的游离副本: 在内存里套分类规则, 不动库里的行 (「锁住未改」清单用)."""
    return Metadata(
        id=meta.id,
        number=meta.number,
        release=meta.release,
        actors=list(meta.actors or []),
        directors=list(meta.directors or []),
        tags=list(meta.tags or []),
        studio=meta.studio,
        publisher=meta.publisher,
        series=meta.series,
        raw=dict(meta.raw or {}),
        field_sources=dict(meta.field_sources or {}),
    )


class FilmResourceRefs(NamedTuple):
    """(fork) 一部片引用的资源地址 (只取这几列, 见 ``live_resource_columns``)."""

    poster_urls: list[str]
    thumb_urls: list[str]
    trailer_urls: list[str]
    extrafanart_urls: dict[str, list[str]]


class UntranslatedPlotFile(NamedTuple):
    media_id: int
    library_id: int
    number: str
    content_type: ContentType


class MetadataRepoMixin(RepositoryMixinBase):
    async def _metadata_filter_conditions(
        self,
        session: AsyncSession,
        *,
        keyword: str | None = None,
        actor_ids: Sequence[int] | None = None,
        director_ids: Sequence[int] | None = None,
        tag_ids: Sequence[int] | None = None,
        studio_ids: Sequence[int] | None = None,
        publisher_ids: Sequence[int] | None = None,
        series_ids: Sequence[int] | None = None,
        user_tag_ids: Sequence[int] | None = None,
        library_ids: Sequence[int] | None = None,
        has_files: bool | None = None,
        has_subtitle: bool | None = None,
        discarded: bool | None = None,
        vr: bool | None = None,
        mosaic: Mosaic | None = None,
        uncensored: bool | None = None,
        definition: str | None = None,
        content_type: ContentType | None = None,
        ids: Sequence[int] | None = None,
        id_subquery_sql: str | None = None,
        updated_before: datetime | None = None,
        match_any: Collection[MetadataMatchGroup] = (),
        missing_items: Collection[CompletenessItem] = (),
        missing_unscraped: bool = False,
        missing_downloaded: Collection[CompletenessItem] = (),  # (fork) 开着下载的图片项要真下到才算有
        missing_required: Collection[CompletenessItem] = (),  # (fork) 缺其中任一项, 且不是来源没有
        source_none_items: Collection[CompletenessItem] = (),  # (fork) 其中任一项是来源没有
        performer_flag: PerformerFlagFilter | None = None,  # (fork)
        compilation: CompilationFilter | None = None,  # (fork)
        plot_translation: PlotTranslationFilter | None = None,  # (fork)
    ) -> list[ColumnElement[bool]] | None:
        """列表与候选集共用的 WHERE 条件; ``None`` 表示条件互斥, 结果必为空."""
        conditions: list[ColumnElement[bool]] = []
        if ids is not None:
            id_list = list(unique_ids(ids))
            if not id_list:
                return None
            conditions.append(col(Metadata.id).in_(id_list))
        if id_subquery_sql is not None:
            conditions.append(col(Metadata.id).in_(text(id_subquery_sql)))
        if keyword:
            conditions.append(film_match(keyword))  # (fork) 番号、片名 (含中文版) 与演员名
        for group, link_metadata_id, facet_column, facet_ids in (
            (MetadataMatchGroup.ACTOR, col(MetadataActor.metadata_id), col(MetadataActor.actor_id), actor_ids),
            (
                MetadataMatchGroup.DIRECTOR,
                col(MetadataDirector.metadata_id),
                col(MetadataDirector.director_id),
                director_ids,
            ),
            (MetadataMatchGroup.TAG, col(MetadataTag.metadata_id), col(MetadataTag.tag_id), tag_ids),
            (
                MetadataMatchGroup.USER_TAG,
                col(MetadataUserTag.metadata_id),
                col(MetadataUserTag.user_tag_id),
                user_tag_ids,
            ),
        ):
            matches = select_facet_link_ids(link_metadata_id, facet_column, facet_ids, match_all=group not in match_any)
            if matches is not None:
                conditions.append(col(Metadata.id).in_(matches))
        studio_names = await resolve_scalar_facet_names(session, Studio, studio_ids)
        if studio_ids and not studio_names:
            return None
        if studio_names:
            conditions.append(col(Metadata.studio).in_(studio_names))
        publisher_names = await resolve_scalar_facet_names(session, Publisher, publisher_ids)
        if publisher_ids and not publisher_names:
            return None
        if publisher_names:
            conditions.append(col(Metadata.publisher).in_(publisher_names))
        series_names = await resolve_scalar_facet_names(session, Series, series_ids)
        if series_ids and not series_names:
            return None
        if series_names:
            conditions.append(col(Metadata.series).in_(series_names))
        if library_ids:
            conditions.append(
                _metadata_linked_file_exists(col(MediaFile.library_id).in_(list(unique_ids(library_ids))))
            )
        if has_files is not None:
            conditions.append(_metadata_has_files_clause(has_files=has_files))
        if vr is True:
            conditions.append(metadata_vr_predicate())
        elif vr is False:
            conditions.append(~metadata_vr_predicate())
        if has_subtitle is True:
            conditions.append(_metadata_linked_file_exists(has_subtitle_predicate()))
        elif has_subtitle is False:
            conditions.append(~_metadata_linked_file_exists(has_subtitle_predicate()))
        if discarded is True:
            conditions.append(col(Metadata.discarded_at).is_not(None))
        elif discarded is False:
            conditions.append(metadata_not_discarded())
        if mosaic is not None:
            conditions.append(_metadata_mosaic_predicate(mosaic))
        if uncensored is not None:
            flag = _metadata_uncensored_predicate()
            conditions.append(flag if uncensored else ~flag)
        if definition is not None:
            conditions.append(_metadata_linked_file_exists(col(MediaFile.definition) == definition))
        if content_type is not None:
            conditions.append(col(Metadata.content_type) == content_type)
        if updated_before is not None:
            conditions.append(col(Metadata.updated_at) < updated_before)
        missing = missing_condition(missing_items, unscraped_only=missing_unscraped, downloaded=missing_downloaded)
        required = missing_condition(missing_required, unscraped_only=True, downloaded=missing_downloaded)  # (fork)
        source_none = source_none_condition(source_none_items, downloaded=missing_downloaded)  # (fork)
        conditions.extend(clause for clause in (missing, required, source_none) if clause is not None)
        if performer_flag is not None and performer_flag.active:  # (fork)
            conditions.append(performer_flag.condition())
        if compilation is not None:  # (fork)
            conditions.append(compilation.condition())
        if plot_translation is not None:  # (fork)
            conditions.append(plot_translation_clause(plot_translation))
        return conditions

    async def list_metadata(
        self,
        keyword: str | None = None,
        offset: int = 0,
        limit: int = 20,
        sort_by: MetadataSortField = MetadataSortField.UPDATED_AT,
        order: SortOrder = SortOrder.DESC,
        actor_ids: Sequence[int] | None = None,
        director_ids: Sequence[int] | None = None,
        tag_ids: Sequence[int] | None = None,
        studio_ids: Sequence[int] | None = None,
        publisher_ids: Sequence[int] | None = None,
        series_ids: Sequence[int] | None = None,
        user_tag_ids: Sequence[int] | None = None,
        library_ids: Sequence[int] | None = None,
        has_files: bool | None = None,
        has_subtitle: bool | None = None,
        discarded: bool | None = None,
        vr: bool | None = None,
        mosaic: Mosaic | None = None,
        uncensored: bool | None = None,
        definition: str | None = None,
        content_type: ContentType | None = None,
        ids: Sequence[int] | None = None,
        id_subquery_sql: str | None = None,
        updated_before: datetime | None = None,
        random_seed: int | None = None,
        match_any: Collection[MetadataMatchGroup] = (),
        missing_items: Collection[CompletenessItem] = (),
        missing_unscraped: bool = False,
        missing_downloaded: Collection[CompletenessItem] = (),  # (fork) 开着下载的图片项要真下到才算有
        missing_required: Collection[CompletenessItem] = (),  # (fork) 缺其中任一项, 且不是来源没有
        source_none_items: Collection[CompletenessItem] = (),  # (fork) 其中任一项是来源没有
        performer_flag: PerformerFlagFilter | None = None,  # (fork)
        compilation: CompilationFilter | None = None,  # (fork)
        plot_translation: PlotTranslationFilter | None = None,  # (fork)
    ) -> tuple[list[Metadata], int]:
        """关联类 facet 同 kind 默认 AND, match_any 指定 OR; 标量类同 kind 始终为 OR.
        跨 kind 始终 AND. 相位筛选项: 布尔 True=至少一份具备, False=没有任何一份具备.
        ``missing_items`` 非空: 缺其中任一项即命中; ``missing_unscraped`` 再排除「来源本来就没有」的缺项.
        """
        async with self._session() as session:
            conditions = await self._metadata_filter_conditions(
                session,
                keyword=keyword,
                actor_ids=actor_ids,
                director_ids=director_ids,
                tag_ids=tag_ids,
                studio_ids=studio_ids,
                publisher_ids=publisher_ids,
                series_ids=series_ids,
                user_tag_ids=user_tag_ids,
                library_ids=library_ids,
                has_files=has_files,
                has_subtitle=has_subtitle,
                discarded=discarded,
                vr=vr,
                mosaic=mosaic,
                uncensored=uncensored,
                definition=definition,
                content_type=content_type,
                ids=ids,
                id_subquery_sql=id_subquery_sql,
                updated_before=updated_before,
                match_any=match_any,
                missing_items=missing_items,
                missing_unscraped=missing_unscraped,
                missing_downloaded=missing_downloaded,  # (fork)
                missing_required=missing_required,  # (fork)
                source_none_items=source_none_items,  # (fork)
                performer_flag=performer_flag,
                compilation=compilation,  # (fork)
                plot_translation=plot_translation,  # (fork)
            )
            if conditions is None:
                return [], 0
            base = select(Metadata)
            for condition in conditions:
                base = base.where(condition)

            count_stmt = select(count()).select_from(base.subquery())
            total: int = (await session.exec(count_stmt)).one() or 0
            stmt = (
                base.order_by(
                    _metadata_primary_order(sort_by, order, random_seed=random_seed),
                    col(Metadata.id).asc(),
                )
                .offset(offset)
                .limit(limit)
            )
            result = await session.exec(stmt)
            return list(result.all()), total

    async def list_metadata_ids(
        self,
        *,
        keyword: str | None = None,
        actor_ids: Sequence[int] | None = None,
        director_ids: Sequence[int] | None = None,
        tag_ids: Sequence[int] | None = None,
        studio_ids: Sequence[int] | None = None,
        publisher_ids: Sequence[int] | None = None,
        series_ids: Sequence[int] | None = None,
        user_tag_ids: Sequence[int] | None = None,
        library_ids: Sequence[int] | None = None,
        has_files: bool | None = None,
        has_subtitle: bool | None = None,
        discarded: bool | None = None,
        vr: bool | None = None,
        mosaic: Mosaic | None = None,
        uncensored: bool | None = None,
        definition: str | None = None,
        content_type: ContentType | None = None,
        ids: Sequence[int] | None = None,
        id_subquery_sql: str | None = None,
        updated_before: datetime | None = None,
        match_any: Collection[MetadataMatchGroup] = (),
        missing_items: Collection[CompletenessItem] = (),
        missing_unscraped: bool = False,
        missing_downloaded: Collection[CompletenessItem] = (),  # (fork) 开着下载的图片项要真下到才算有
        missing_required: Collection[CompletenessItem] = (),  # (fork) 缺其中任一项, 且不是来源没有
        source_none_items: Collection[CompletenessItem] = (),  # (fork) 其中任一项是来源没有
        performer_flag: PerformerFlagFilter | None = None,  # (fork)
        compilation: CompilationFilter | None = None,  # (fork)
        plot_translation: PlotTranslationFilter | None = None,  # (fork)
    ) -> list[int]:
        """与 :meth:`list_metadata` 同一套筛选, 只取 id; 供语义检索先收窄候选集."""
        async with self._session() as session:
            conditions = await self._metadata_filter_conditions(
                session,
                keyword=keyword,
                actor_ids=actor_ids,
                director_ids=director_ids,
                tag_ids=tag_ids,
                studio_ids=studio_ids,
                publisher_ids=publisher_ids,
                series_ids=series_ids,
                user_tag_ids=user_tag_ids,
                library_ids=library_ids,
                has_files=has_files,
                has_subtitle=has_subtitle,
                discarded=discarded,
                vr=vr,
                mosaic=mosaic,
                uncensored=uncensored,
                definition=definition,
                content_type=content_type,
                ids=ids,
                id_subquery_sql=id_subquery_sql,
                updated_before=updated_before,
                match_any=match_any,
                missing_items=missing_items,
                missing_unscraped=missing_unscraped,
                missing_downloaded=missing_downloaded,  # (fork)
                missing_required=missing_required,  # (fork)
                source_none_items=source_none_items,  # (fork)
                performer_flag=performer_flag,
                compilation=compilation,  # (fork)
                plot_translation=plot_translation,  # (fork)
            )
            if conditions is None:
                return []
            stmt = select(col(Metadata.id))
            for condition in conditions:
                stmt = stmt.where(condition)
            return [row for row in (await session.exec(stmt)).all() if row is not None]

    async def completeness_stats(
        self, downloaded: Collection[CompletenessItem] = ()
    ) -> tuple[int, dict[CompletenessItem, tuple[int, int]]]:
        """全库 (不含弃置) 的影片数, 与每个检查项 (缺, 其中来源本来就没有) 的影片数. ``downloaded`` 见 ``completeness.downloaded_items``."""
        async with self._session() as session:
            row = (
                await session.exec(
                    select(*stats_columns(downloaded)).select_from(Metadata).where(metadata_not_discarded())  # type: ignore[call-overload]
                )
            ).one()
        values = list(row)
        total = int(values[0])
        stats = {
            item: (int(values[1 + 2 * index]), int(values[2 + 2 * index]))
            for index, item in enumerate(CompletenessItem)
        }
        return total, stats

    async def image_url_rows(self, after_id: int, limit: int) -> list[tuple[int, str, Any, Any, Any]]:
        """(fork) 按 id 分批: ``(id, 番号, 海报, 封面, 剧照)``."""
        stmt = (
            sa_select(
                col(Metadata.id),
                col(Metadata.number),
                col(Metadata.poster_urls),
                col(Metadata.thumb_urls),
                col(Metadata.extrafanart_urls),
            )
            .where(col(Metadata.id) > after_id)
            .order_by(col(Metadata.id))
            .limit(limit)
        )
        async with self._session() as session:
            rows = (await (await session.connection()).execute(stmt)).all()
            return [(int(row[0] or 0), row[1], row[2], row[3], row[4]) for row in rows]

    async def numbers_with_snapshot_url(self, url: str) -> set[str]:
        """(fork) 各站快照里还列着这个网址的番号."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(Metadata.number)).where(func.instr(col(Metadata.raw), json.dumps(url)) > 0)
            )
            return set(rows.all())

    async def usable_resource_keys(self, keys: Collection[str]) -> set[str]:
        """(fork) ``keys`` 里在资源表有行、且没被认成占位图的: 完整度判图片有没有真下到 (``completeness.resource_keys``)."""
        found: set[str] = set()
        async with self._session() as session:
            for chunk in chunks(sorted(set(keys))):
                rows = await session.exec(
                    select(col(Resource.url)).where(
                        col(Resource.url).in_(chunk),
                        func.json_extract(col(Resource.meta), "$.placeholder").is_(None),
                    )
                )
                found.update(rows.all())
        return found

    async def get_metadata(self, metadata_id: int) -> Metadata | None:
        async with self._session() as session:
            return await session.get(Metadata, metadata_id)

    async def get_metadata_by_ids(self, ids: Sequence[int]) -> list[Metadata]:
        """按 id 批量取回, 顺序不保证; 调用方按需重排. 每批用 ``chunks`` 控制绑定变量数."""
        id_list = list(unique_ids(ids))
        if not id_list:
            return []
        async with self._session() as session:
            result: list[Metadata] = []
            for chunk in chunks(id_list):
                rows = (await session.exec(select(Metadata).where(col(Metadata.id).in_(chunk)))).all()
                result.extend(rows)
            return result

    async def list_untranslated_plot_files(
        self,
        *,
        library_id: int | None = None,
        metadata_ids: Sequence[int] | None = None,
    ) -> list[UntranslatedPlotFile]:
        """简介该译而没译成 (``plot_is_untranslated``, 没锁定) 且有关联文件的条目, 每个文件一行; 译文失败留原文的台账.

        SQL 与片库「简介翻译状态」筛选同一口径 (``db/plot_translation.py``, 同一份 Python 判定), Python 侧再核对一遍.
        按文件 id 升序. ``library_id`` 限定库; ``metadata_ids`` (fork) 限定影片 (空表 = 没有任何影片).
        """
        stmt = (
            select(MediaFile, Metadata)
            .join(Metadata, col(Metadata.id) == col(MediaFile.metadata_id))
            .where(col(Metadata.plot).is_not(None), plot_translation_clause(PlotTranslationFilter.UNTRANSLATED))
            .order_by(col(MediaFile.id).asc())
        )
        if library_id is not None:
            stmt = stmt.where(col(MediaFile.library_id) == library_id)
        async with self._session() as session:
            if metadata_ids is None:
                rows = (await session.exec(stmt)).all()
            else:  # (fork)
                rows = []
                for chunk in chunks(list(unique_ids(metadata_ids))):
                    rows.extend((await session.exec(stmt.where(col(Metadata.id).in_(chunk)))).all())
                rows.sort(key=lambda row: row[0].id or 0)
        return [
            UntranslatedPlotFile(media.id, media.library_id, meta.number, meta.content_type)
            for media, meta in rows
            if media.id is not None
            and plot_is_untranslated(meta.plot)
            and MetadataField.PLOT not in (meta.locked_fields or [])
        ]

    async def get_metadata_by_number(self, number: str, variant: str = "") -> Metadata | None:
        """大小写不敏感; 返回行保留库内原始大小写. ``variant`` 缺省是主条目."""
        async with self._session() as session:
            stmt = select(Metadata).where(metadata_number_predicate(number), col(Metadata.variant) == variant)
            result = await session.exec(stmt)
            return result.first()

    async def list_metadata_by_number(self, number: str) -> list[Metadata]:
        """同号的全部条目 (兄弟条目): 主条目在前, 其余按 id 升序."""
        async with self._session() as session:
            stmt = (
                select(Metadata)
                .where(metadata_number_predicate(number))
                .order_by(col(Metadata.variant) != "", col(Metadata.id))
            )
            return list((await session.exec(stmt)).all())

    async def list_metadata_by_numbers(self, numbers: Sequence[str]) -> dict[str, list[Metadata]]:
        """(fork) ``list_metadata_by_number`` 的批量版: 键是传入的番号写法, 查不到的不在返回里."""
        rows: dict[str, list[Metadata]] = {}
        async with self._session() as session:
            for chunk in chunks(list(dict.fromkeys(numbers))):
                stmt = (
                    select(Metadata)
                    .where(col(Metadata.number).collate("NOCASE").in_(chunk))
                    .order_by(col(Metadata.variant) != "", col(Metadata.id))
                )
                for row in await session.exec(stmt):
                    rows.setdefault(row.number.lower(), []).append(row)
        return {number: rows[number.lower()] for number in numbers if number.lower() in rows}

    async def list_dmm_cover_urls_by_maker(self, letters: str, *, limit: int = 300) -> list[str]:  # (fork)
        """库里同厂牌 (番号字母前缀) 其他片的封面里用到的 DMM 图床地址 (去重): 按图床规则直取 DVD 封面时, 从中取商品编号的店铺前缀与补零宽度."""
        escaped = letters.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        async with self._session() as session:
            stmt = (
                select(col(Metadata.thumb_urls))
                .where(col(Metadata.number).ilike(f"{escaped}-%", escape="\\"))
                .where(col(Metadata.thumb_urls).is_not(None))
                .order_by(col(Metadata.id))
                .limit(limit)
            )
            rows = (await session.exec(stmt)).all()
        urls = (url for item in rows for url in item or [] if isinstance(url, str) and ".dmm.co.jp/" in url)
        return list(dict.fromkeys(urls))

    async def content_types_by_metadata_ids(self, metadata_ids: Sequence[int]) -> dict[int, ContentType]:
        """文件行派生相位用; 不存在的 id 不在结果里, 调用方按"没有条目"处理."""
        unique = list(dict.fromkeys(metadata_ids))
        if not unique:
            return {}
        async with self._session() as session:
            stmt = select(col(Metadata.id), col(Metadata.content_type)).where(col(Metadata.id).in_(unique))
            rows = (await session.exec(stmt)).all()
            return {row_id: content_type for row_id, content_type in rows if row_id is not None}

    async def vr_by_metadata_ids(self, metadata_ids: Sequence[int]) -> dict[int, bool]:
        """文件行的 VR 判定用 (口径同 ``Metadata.vr``); 不存在的 id 不在结果里, 调用方按非 VR 处理."""
        unique = list(dict.fromkeys(metadata_ids))
        if not unique:
            return {}
        async with self._session() as session:
            stmt = select(col(Metadata.id), metadata_vr_predicate()).where(col(Metadata.id).in_(unique))
            rows = (await session.exec(stmt)).all()
            return {row_id: bool(vr) for row_id, vr in rows if row_id is not None}

    async def series_active(self, name: str | None) -> bool:  # (fork, 12-21 系列门槛)
        """这个系列名的系列已激活 (本库没弃置的影片 >= 2 部过, 只升不降). 没有这个系列 / 名字为空返回 False."""
        async with self._session() as session:
            return await series_is_active(session, name)

    async def backfill_series_activation(self) -> BackfillResult:  # (fork, 12-21 系列门槛)
        """启动时补算存量系列的激活状态 (升级前没有 ``activated_at``). 不排 NFO 过期检查: 存量 NFO 的核对由启动自动重算后的那一次全量检查负责."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            result = await backfill_activation(session)
            await session.commit()
        return result

    async def maker_lexicon(self, *, fresh: bool = False) -> MakerLexicon:  # (fork)
        """库里已有的片商 / 发行商写法, 判定复合写法「品牌/上级」能不能拆用 (``aggregate/maker_composite``); 只读, 短时间内共用缓存."""
        async with self._session() as session:
            return await load_maker_lexicon(session, fresh=fresh)

    async def series_census(self, *, fresh: bool = False) -> SeriesCensus:  # (fork)
        """库里各片网上来源快照的系列 / 片名统计, 系列闸的跨片佐证 (``aggregate/series_gate``); 只读, 短时间内共用缓存."""
        async with self._session() as session:
            return await load_series_census(session, fresh=fresh)

    async def maker_origins(self, kind: FacetKind, names: Collection[str]) -> dict[str, set[str]]:  # (fork)
        """复合名的原值 (指向它的别名规则的来源名、挂着它的影片的 DMM 原始写法), 见 ``db/maker_lexicon.maker_origins``."""
        async with self._session() as session:
            return await maker_origins(session, kind, names)

    async def load_rules_for_names(self, names: Mapping[FacetKind, Sequence[str]]) -> RulesByKind:
        """按候选名定向读取治理规则; 刮削在取值前用它折叠分类字段.

        只读且只查本次出现的名字, 代价不随规则表规模增长.
        """
        async with self._session() as session:
            return await load_rules_for_names(session, names)

    async def load_facet_rules(self) -> RulesByKind:
        """全表治理规则 (只读); 一批影片预演名字规整时读一次共用, 传给 ``preview_facet_names(rules_by_kind=...)``."""
        async with self._session() as session:
            return await load_all_rules(session)

    async def preview_facet_names(
        self,
        number: str,
        metadata_id: int | None,
        values: Mapping[str, Any],
        *,
        raw: Mapping[str, Any] | None = None,
        field_sources: Mapping[str, str] | None = None,
        locked_fields: Collection[str] = (),
        tag_glyph_target: Language | None = None,
        rules_by_kind: RulesByKind | None = None,
    ) -> dict[str, Any]:
        """只读预演: ``values`` (studio / publisher / series / tags / directors 的候选值) 经过 ``upsert_metadata`` 写库时同一套名字规整
        (治理规则、逐片结论、复合片商拆分、按比对键归到已有实体、标签字形) 之后是什么. 用一个不入会话的临时对象算, 不 add、不 flush、不提交, 库里什么都不变.
        ``values`` 带 ``actors`` 时, 演员名单也走写库同一套规整 (``clean_actor_names``: 拆 ``名(别名)``、别名归到演员实体的展示名、屏蔽、旧 NFO 独有的名字不建实体), 只读 (``dry_run``)."""
        names = ("studio", "publisher", "series", "tags", "directors")
        async with self._session() as session:
            if rules_by_kind is None:
                rules_by_kind = await load_all_rules(session)
            probe = Metadata(
                id=metadata_id,
                number=number,
                raw=dict(raw or {}),
                field_sources=dict(field_sources or {}),
                locked_fields=list(locked_fields),
                **{name: values[name] for name in names if name in values},
            )
            await apply_facet_rules_in_memory(
                session, probe, rules_by_kind, align_keys=True, tag_glyph_target=tag_glyph_target, split_makers=True
            )
            out = {name: getattr(probe, name) for name in names if name in values}
            if "actors" in values:
                probe.actors = list(values["actors"] or [])
                # (fork) 弱名别名的署名要看影片日期 (``weak_alias_unbacked``): 与写库时用的同一个
                probe.release = values.get("release")
                if probe.release is None and metadata_id is not None:
                    probe.release = (
                        await session.exec(select(Metadata.release).where(col(Metadata.id) == metadata_id))
                    ).first()
                out["actors"] = await clean_actor_names(
                    session, probe, None, rules_by_kind, align_keys=True, legacy_unlink=True, dry_run=True
                )
            return out

    @lineage_entry("upsert")
    async def upsert_metadata(
        self,
        number: str,
        *,
        variant: str = "",
        content_type: ContentType | None = None,
        actor_genders: Mapping[str, ActorGender] | None = None,
        merge_raw: bool = False,
        drop_raw_sites: Collection[str] = (),
        stale: StalePlan | None = None,
        tag_glyph_target: Language | None = None,
        release_locks: Mapping[MetadataField, tuple[object, str | None]] | None = None,
        keep_fields: Collection[MetadataField] = (),  # (fork)
        keep_links: bool = False,  # (fork)
        **kwargs: Unpack[MetadataFields],
    ) -> Metadata:
        """查重按 (number, variant), number 忽略大小写; 已存在时不改写 number 的原始大小写, 也不改写类型.
        自动刮削写入; 锁定行为见 docs/dev/data-model.md.
        判定与写入同处一个写事务, 见 docs/dev/database.md; 临界区内不允许出现等待.
        ``actor_genders`` 只填 ``Actor.gender`` 空位, 不是 Metadata 列.
        ``content_type`` 只在插入时落库, None 按番号推断; 已存在时不改写 (契约见 docs/dev/data-model.md).
        ``merge_raw`` 为真时把传入 ``raw`` 按站点合并进既有快照 (本次未取得的站点保留), 否则整体替换.
        ``drop_raw_sites`` 是要从既有 ``raw`` 里整站删掉的站 (刮削不再用它: 身份核对排除的站改为保留并打 ``_identity`` 标记): 它们的快照 (含带语言的节点) 先从既有 ``raw`` 里删掉, 再按 ``merge_raw`` 合并或替换.
        ``stale`` 说明本次没带来新快照的站怎么处理: 保留旧快照并标 ``_stale`` (原因见 ``aggregate/stale.py``), 缓存命中的原样不动;
        只有 ``drop_raw_sites`` 才删快照 (刮削路径不传). 仅 ``merge_raw`` 为真时生效.
        ``tag_glyph_target`` 为开了标签翻译时的中文目标语言, 标签只归到已是该字形的同键实体, 见 ``align_facets_to_existing``.
        ``release_locks`` 是字段 -> 规划解锁时的 (值, 来源): 已存在条目里这些字段的值与来源仍是它, 且来源不是手动标记时, 锁先解开再写值
        (同一个事务: 写库失败时锁也不会丢; 规划之后被用户改过的不解锁也不写).
        ``keep_fields`` / ``keep_links`` (fork) 按部分重刮: 这些字段 (``keep_links`` 为真时含外部 ID 与来源网址) 已存在的条目保持库里现值, 不改锁; 新建条目不受影响.
        """
        fields = _without_user_rating(_normalize_text_fields(kwargs))
        changed = False
        async with self._write_session() as session, staged(session) as records:  # (fork)
            # pysqlite 只在 DML 之前发出 BEGIN, 查号落在事务之外时并发同号写入会双双判定为「无行」,
            # 后者在插入时违反 ix_metadata_number. 手工取得写锁后判定与写入同处一个事务.
            await acquire_write_lock(session)
            stmt = select(Metadata).where(metadata_number_predicate(number), col(Metadata.variant) == variant)
            result = await session.exec(stmt)
            existing = result.first()
            if existing:
                before = _image_signature(existing)
                if release_locks:
                    manual_reviews = (
                        await session.exec(
                            select(col(NfoFieldReview.field)).where(
                                col(NfoFieldReview.metadata_id) == existing.id,
                                col(NfoFieldReview.status) == NfoReviewStatus.MANUAL,
                            )
                        )
                    ).all()
                    drop = _unchanged_since_plan(existing, release_locks, [str(f) for f in manual_reviews])
                    _set_locks(existing, [f for f in existing.locked_fields or [] if f not in drop])
                fields = _filter_locked(fields, _locked_fields_of(existing), existing.field_sources or {})
                if keep_fields or keep_links:  # (fork)
                    fields = _keep_fields(fields, keep_fields, keep_links, existing.field_sources or {})
                incoming_raw = fields.get("raw")
                kept_raw = _without_raw_sites(existing.raw or {}, drop_raw_sites)
                if merge_raw and incoming_raw is not None:
                    fields["raw"] = merge_raw_keep_stale(
                        kept_raw, incoming_raw, stale or StalePlan(at=_utcnow().isoformat())
                    )
                elif incoming_raw is None and kept_raw != (existing.raw or {}):
                    fields["raw"] = kept_raw
                # 快照被覆盖 / 整份替换 / 错片站删除之前先归档 (内容没变不写).
                archive_raw_changes(
                    kind="metadata",
                    subject_id=existing.id,
                    subject=existing.number,
                    old=existing.raw,
                    new=fields.get("raw", existing.raw),
                    drop_sites=drop_raw_sites,
                )
                prior_names = film_facet_names(existing)
                if added := _new_cast_names(existing.raw, fields.get("raw")):  # (fork, Q601)
                    session.info.setdefault(CAST_CREDITS_KEY, {}).setdefault(existing.id, set()).update(added)
                _write_columns(existing, fields)
                existing.content_type = retyped(existing.content_type, existing.number, existing.raw)  # (fork)
                existing.rating = _derive_rating(existing, self._current_rating_config())
                existing.updated_at = _utcnow()
                session.add(existing)
                await session.flush()
                rules_by_kind = await load_all_rules(session)
                await clean_actor_names(
                    session, existing, actor_genders, rules_by_kind, align_keys=True, legacy_unlink=True
                )
                await apply_facet_rules_to_metadata(
                    session,
                    existing,
                    rules_by_kind,
                    align_keys=True,
                    tag_glyph_target=tag_glyph_target,
                    split_makers=True,  # (fork)
                )
                await sync_metadata_facets(session, existing)
                await prune_dropped_facets(session, records, prior_names, existing)
                # 刮削路径: 新演员的 ACTOR_SCRAPE 由刮削任务的后继统一排 (_actor_scrape_followups), 这里不重复入队.
                session.info.pop(CREATED_ACTORS_KEY, None)
                await records.commit()
                await session.refresh(existing)
                assert existing.id is not None
                changed = _image_signature(existing) != before
                metadata_id = existing.id
            else:
                typed = content_type or infer_content_type(number)
                meta = Metadata(
                    number=number,
                    variant=variant,
                    content_type=retyped(typed, number, fields.get("raw")),  # (fork)
                    **fields,
                )
                meta.rating = _derive_rating(meta, self._current_rating_config())
                session.add(meta)
                await session.flush()
                rules_by_kind = await load_all_rules(session)
                await clean_actor_names(
                    session, meta, actor_genders, rules_by_kind, align_keys=True, legacy_unlink=True
                )
                await apply_facet_rules_to_metadata(
                    session,
                    meta,
                    rules_by_kind,
                    align_keys=True,
                    tag_glyph_target=tag_glyph_target,
                    split_makers=True,  # (fork)
                )
                await sync_metadata_facets(session, meta)
                session.info.pop(CREATED_ACTORS_KEY, None)
                await session.commit()
                await session.refresh(meta)
                assert meta.id is not None
                changed = any(_image_signature(meta))
                metadata_id = meta.id
        # 通知须在会话关闭之后: 其实现在写事务里另开连接, 留在事务内会让一次写入同时占两条连接,
        # 并发写入互相等对方的第二条连接, 直到连接池超时 (见 docs/dev/database.md).
        if changed:
            await self.notify_media_changed(metadata_id)
        return existing if existing is not None else meta

    @lineage_entry("write_fields")
    async def _write_metadata_fields(
        self,
        session: AsyncSession,
        metadata: Metadata,
        updates: MetadataFields,
        *,
        mode: WriteMode,
        records: Staged,  # (fork)
        actor_genders: Mapping[str, ActorGender] | None = None,
        bypass_locks: bool = False,
        tag_glyph_target: Language | None = None,
        align_keys: bool | None = None,
    ) -> tuple[list[str], list[str], list[tuple[str, list[str]]]]:
        """在调用方的写事务里写入字段并重建投影, 不提交. 返回写入前的图片签名.

        (fork) 顺手清掉的空条目记进 ``records``: 调用方用 ``records.commit()`` 提交 (事务由别的记录提交时先 ``records.keep()``, 提交中途被取消也不丢留档).

        ``bypass_locks``: AUTO 写入 (名字按比对键对齐) 但不跳过锁定列, 写入的列并入锁定集 —— 供已被锁定的字段由程序改值.
        ``align_keys``: 名字是否按比对键归到已有实体; 省略时 AUTO 归一、MANUAL 保留用户写的. 人工在字段审核里选定的值不是「用户键入的名字」,
        由 ``resolve_nfo_review`` 显式打开, 免得选了 NFO 里的写法 (``北條麻妃``) 就在库里新建一个与已有演员同键的实体.
        """
        before = _image_signature(metadata)
        prior_names = film_facet_names(metadata)
        locked = _locked_fields_of(metadata)
        if mode is WriteMode.AUTO and not bypass_locks:
            updates = _filter_locked(_without_user_rating(updates), locked, metadata.field_sources or {})
        else:
            merged = _merge_auto_locks(updates, locked)
            # 手动写入随之加的锁是用户的; 程序改值 (bypass_locks) 加的不是.
            written = {str(_LOCK_COLUMN_FIELD[key]) for key in updates if key in _LOCK_COLUMN_FIELD}
            _set_locks(metadata, merged, user_added=written if mode is WriteMode.MANUAL else ())
        if mode is WriteMode.MANUAL:
            # 手动写入的字段 (含合并对话框选定的来源值) 一律记 manual 来源, 与站点来源区分; 合并带来的来源名在此被覆盖.
            marked = {str(_LOCK_COLUMN_FIELD[column]) for column in updates if column in _LOCK_COLUMN_FIELD}
            if marked:
                updates = cast(  # ty: ignore[redundant-cast]  # pyright 需要 cast; ty 能推断出 TypedDict
                    "MetadataFields",
                    {
                        **updates,
                        "field_sources": {
                            **(updates.get("field_sources", metadata.field_sources or {})),
                            **dict.fromkeys(marked, MANUAL_FIELD_SOURCE),
                        },
                    },
                )
        # 显式赋值, 禁止 setattr; 字段集由 MetadataFields 与 Metadata 静态对齐.
        if "title" in updates:
            metadata.title = updates["title"]
        if "actors" in updates:
            metadata.actors = updates["actors"]
        if "studio" in updates:
            metadata.studio = updates["studio"]
        if "publisher" in updates:
            metadata.publisher = updates["publisher"]
        if "release" in updates:
            metadata.release = updates["release"]
        if "release_physical" in updates:
            metadata.release_physical = updates["release_physical"]
        if "release_digital" in updates:
            metadata.release_digital = updates["release_digital"]
        if "runtime" in updates:
            metadata.runtime = updates["runtime"]
        if "tags" in updates:
            metadata.tags = updates["tags"]
        if "series" in updates:
            metadata.series = updates["series"]
        if "plot" in updates:
            metadata.plot = updates["plot"]
        if "directors" in updates:
            metadata.directors = updates["directors"]
        if "poster_urls" in updates:
            metadata.poster_urls = updates["poster_urls"]
        if "thumb_urls" in updates:
            metadata.thumb_urls = updates["thumb_urls"]
        if "trailer_urls" in updates:
            metadata.trailer_urls = updates["trailer_urls"]
        if "extrafanart_urls" in updates:
            metadata.extrafanart_urls = updates["extrafanart_urls"]
        if "scores" in updates:
            metadata.scores = updates["scores"]
        if "user_rating" in updates:
            metadata.user_rating = updates["user_rating"]
        if "external_ids" in updates:
            metadata.external_ids = updates["external_ids"]
        if "source_urls" in updates:
            metadata.source_urls = updates["source_urls"]
        if "field_sources" in updates:
            metadata.field_sources = updates["field_sources"]
        if "raw" in updates:
            archive_raw_changes(
                kind="metadata",
                subject_id=metadata.id,
                subject=metadata.number,
                old=metadata.raw,
                new=updates["raw"],
            )
            metadata.raw = updates["raw"]
        _flag_ordered(metadata, updates)
        metadata.rating = _derive_rating(metadata, self._current_rating_config())
        metadata.updated_at = _utcnow()
        session.add(metadata)
        await session.flush()
        rules_by_kind = await load_all_rules(session)
        if align_keys is None:
            align_keys = mode is WriteMode.AUTO
        written_fields = (  # (fork) 手动 / 点名写入的字段照常归一; 别的用户锁住的字段不动 (A-18)
            {str(_LOCK_COLUMN_FIELD[key]) for key in updates if key in _LOCK_COLUMN_FIELD}
            if mode is WriteMode.MANUAL or bypass_locks
            else set()
        )
        # 旧 NFO 独有的人不建实体 (Q185) 只在自动写入、或写入里没有演员名单时 (保持现状) 适用; 手动写入 / 人工选定的名单照常建实体.
        await clean_actor_names(
            session,
            metadata,
            actor_genders,
            rules_by_kind,
            align_keys=align_keys,
            legacy_unlink=("actors" not in updates) or (mode is WriteMode.AUTO and not bypass_locks),
            rewrite_locked="actors" in written_fields,
        )
        if mode is WriteMode.MANUAL and metadata.id is not None:
            # 手动写入片商 / 厂牌: 用户的决定取代系统按片的结论 (删掉这部片这个字段的逐片结论); 手动写入也不套逐片结论.
            manual_kinds = [kind for kind in (FacetKind.STUDIO, FacetKind.PUBLISHER) if str(kind) in updates]
            if manual_kinds:
                gone = (
                    await session.exec(
                        select(FacetFilmRule).where(
                            col(FacetFilmRule.metadata_id) == metadata.id, col(FacetFilmRule.kind).in_(manual_kinds)
                        )
                    )
                ).all()
                for row in gone:
                    logger.info(
                        "facet film rule removed by a manual write",
                        number=metadata.number,
                        kind=str(row.kind),
                        source=row.source_name,
                        target=row.target_name,
                    )
                    # 第二层记录: 每删一条逐片结论写一条 (番号、字段、来源名、旧目标; 原因 manual).
                    record_field_change(
                        kind="facet_film_rule",
                        subject_id=metadata.id,
                        subject=metadata.number,
                        field=str(row.kind),
                        before={"source": row.source_name, "target": row.target_name},
                        after=None,
                        source="manual",
                    )
                    await session.delete(row)
                # 撤回要补回的被删兄弟结论也作废 (用户的决定取代系统按片的结论).
                await session.exec(
                    sqla_delete(FacetFilmRuleRemoval).where(
                        col(FacetFilmRuleRemoval.metadata_id) == metadata.id,
                        col(FacetFilmRuleRemoval.kind).in_(manual_kinds),
                    )
                )
        await apply_facet_rules_to_metadata(
            session,
            metadata,
            rules_by_kind,
            align_keys=align_keys,
            tag_glyph_target=tag_glyph_target,
            film_rules=mode is not WriteMode.MANUAL,
            written=written_fields,
        )
        await sync_metadata_facets(session, metadata)
        await prune_dropped_facets(session, records, prior_names, metadata)
        return before

    async def add_raw_snapshots(self, metadata_id: int, snapshots: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """只合并 ``raw`` 这一列: 把 ``snapshots`` 里库里完全没有的站 (含带语言的节点) 放回去, 返回放回的快照键.

        读与写在同一个 ``BEGIN IMMEDIATE`` 写事务里; 不碰任何别的列: 不重算综合评分、不重跑演员名清洗 / 分类规则 /
        投影同步、不刷新 ``updated_at`` (这是补回原始数据, 不是一次编辑: 刷新会把这部片顶到「最近更新」列表前面).
        已有的站从不覆盖; 影片不存在返回空列表.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            meta = await session.get(Metadata, metadata_id)
            if meta is None:
                return []
            raw = dict(meta.raw or {})
            have = {key.split(":", 1)[0] for key in raw}
            added = [key for key in snapshots if key.split(":", 1)[0] not in have]
            if not added:
                return []
            meta.raw = {**raw, **{key: dict(snapshots[key]) for key in added}}
            session.add(meta)
            await session.commit()
            return added

    async def release_held_snapshots(
        self, metadata_id: int, *, reason: str, include_excluded: bool = False, at: str | None = None
    ) -> list[str]:
        """条目 ``raw`` 里身份未定 (``_identity.state == held``) 的快照改记 ``released`` (并记下内容指纹): 这些站当支持方, 下次刮削不再扣.

        ``include_excluded`` 时被排除的 (``excluded``) 与存疑的 (``disputed``) 快照一并放行 (用户选「是网上那部」). 只写 ``raw`` 一列 (同 ``mark_raw_stale``). 返回被改的快照键.
        """
        stamp = at or _utcnow().isoformat()
        states = (
            {"held", "excluded", IDENTITY_DISPUTED} if include_excluded else {"held"}
        )  # (fork, Q621) 存疑的兜底快照一并放行
        async with self._write_session() as session:
            await acquire_write_lock(session)
            meta = await session.get(Metadata, metadata_id)
            if meta is None or not meta.raw:
                return []
            held = {
                key
                for key, snap in meta.raw.items()
                if isinstance(snap, dict)
                and isinstance(snap.get(IDENTITY_MARK), dict)
                and snap[IDENTITY_MARK].get("state") in states
            }
            if not held:
                return []
            meta.raw = release_identity_marks(
                meta.raw, {k.split(":", 1)[0] for k in held}, stamp, reason, include_excluded=include_excluded
            )
            session.add(meta)
            await session.commit()
            return sorted(held)

    async def clear_released_snapshots(self, metadata_id: int, only: Collection[str] | None = None) -> list[str]:
        """撤销放行: 去掉条目 ``raw`` 里所有 ``released`` 标记 (数据不动, 下次刮削重新核对); 返回被撤销的快照键."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            meta = await session.get(Metadata, metadata_id)
            if meta is None or not meta.raw:
                return []
            raw, cleared = clear_released_marks(meta.raw, only)
            if not cleared:
                return []
            meta.raw = raw
            session.add(meta)
            await session.commit()
            return cleared

    async def mark_raw_stale(self, number: str, *, variant: str = "", plan: StalePlan) -> list[str]:
        """条目存在时, 给 ``raw`` 里没有新快照的站标 ``_stale`` (刮削全部失败、提前返回的路径用); 只写 ``raw`` 一列.

        同 ``add_raw_snapshots``: 一个写事务, 不重算评分、不刷新 ``updated_at``. 返回被标记的快照键 (本次 ``plan.at`` 标的).
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = select(Metadata).where(metadata_number_predicate(number), col(Metadata.variant) == variant)
            meta = (await session.exec(stmt)).first()
            if meta is None or not meta.raw:
                return []
            merged = merge_raw_keep_stale(meta.raw, {}, plan)
            if merged != meta.raw:
                meta.raw = merged
                session.add(meta)
                await session.commit()
            return stale_sites(merged, plan.at)

    @lineage_entry("update_metadata")
    async def update_metadata(
        self,
        metadata_id: int,
        *,
        mode: WriteMode = WriteMode.AUTO,
        actor_genders: Mapping[str, ActorGender] | None = None,
        tag_glyph_target: Language | None = None,
        derive: Callable[[Metadata], MetadataFields] | None = None,
        undo: bool = True,  # (fork, Q627)
        **updates: Unpack[MetadataFields],
    ) -> Metadata | None:
        """不存在返回 None; 写入策略见 WriteMode. 个人评分越界抛 ``ValueError``. ``tag_glyph_target`` 同 ``upsert_metadata``.

        (fork) ``derive``: 写锁内按读到的行算要写的字段, 代替 ``updates``; 它抛的异常原样传出, 什么都不写.
        手动写入记进修改记录; 已经包在别的修改记录里的调用方给 ``undo=False``."""
        if "user_rating" in updates:
            check_user_rating(updates["user_rating"])
        updates = _normalize_text_fields(updates)
        if mode is WriteMode.MANUAL:
            set_decided_by("user")
        async with self._write_session() as session, staged(session) as records:  # (fork)
            # 读改写须同事务: 锁定集合合并、投影重建都依据本次读到的值, 见 docs/dev/database.md.
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None:
                return None
            if derive is not None:  # (fork)
                updates = _normalize_text_fields(derive(metadata))
            # 手改字段留改前改后记录 (自动写入由各任务自己记).
            tracked = [key for key in updates if key not in _UNTRACKED_FIELDS] if mode is WriteMode.MANUAL else []
            old_values = {key: copy.deepcopy(getattr(metadata, key)) for key in tracked}
            entry = None
            if undo and mode is WriteMode.MANUAL:  # (fork, Q627)
                entry = records.new(**_film_change(metadata, "film_edit", "手改影片"))
                await _keep_film(entry, metadata_id)
            before = await self._write_metadata_fields(
                session,
                metadata,
                updates,
                mode=mode,
                records=records,
                actor_genders=actor_genders,
                tag_glyph_target=tag_glyph_target,
            )
            for key in tracked:
                record_field_change(
                    kind="metadata",
                    subject_id=metadata.id,
                    subject=metadata.number,
                    field=key,
                    before=old_values[key],
                    after=getattr(metadata, key),
                    source="manual",
                )
            if entry is not None:
                await entry.stage()
            await records.commit()
            await session.refresh(metadata)
            changed = _image_signature(metadata) != before
        # 与 upsert_metadata 同一约束: 通知须在会话关闭之后.
        if changed:
            await self.notify_media_changed(metadata_id)
        return metadata

    async def plot_entity_candidates(self) -> list[tuple[int, str]]:
        """(fork) 未弃置、简介里可能有字符实体 (含全角写错的) 的 ``(id, 简介)``: 只做 SQL 粗筛, 是不是实体由调用方判."""
        plot = col(Metadata.plot)
        async with self._session() as session:
            rows = await session.exec(
                select(col(Metadata.id), plot).where(
                    metadata_not_discarded(),
                    or_(plot.like("%&%"), plot.like("%＆%")),
                    or_(plot.like("%;%"), plot.like("%；%")),
                )
            )
            return [(i, text) for i, text in rows.all() if i is not None and text]

    async def replace_plot_if_unchanged(self, metadata_id: int, expected: str, plot: str | None) -> bool:
        """(fork) 简介还是 ``expected`` 且没锁定才写成 ``plot``; 核对与写入在同一个写事务里. 返回写了没有."""
        async with self._write_session() as session, staged(session) as records:  # (fork)
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if (
                metadata is None
                or metadata.plot != expected
                or str(MetadataField.PLOT) in (metadata.locked_fields or [])
            ):
                return False
            await self._write_metadata_fields(session, metadata, {"plot": plot}, mode=WriteMode.AUTO, records=records)
            await records.commit()
            return True

    async def settle_nfo_review(
        self,
        review_id: int,
        *,
        metadata_id: int,
        status: NfoReviewStatus,
        choice: NfoReviewChoice | None,
        confidence: float | None,
        reason: str,
        updates: MetadataFields | None = None,
        source: tuple[str, str | None] | None = None,
        actor_genders: Mapping[str, ActorGender] | None = None,
        unlock: bool = False,
        evidence: Mapping[str, Any] | None = None,
        rejudge: RejudgeSettleHook | None = None,  # (fork) 冲突审核重审: 行版本核对 / 旧值读取 / 日志都在同一写事务里
    ) -> NfoFieldReview | None:
        """重试大模型判定的落库: 同一个写事务里确认记录仍待审 (且仍属于该条目) -> 写字段值 -> 更新记录状态.

        写值与刮削的 ``upsert_metadata`` 一致 (名字按比对键对齐, 演员带性别), 但不跳过该字段的锁 (旧版本导入留下的锁), 写入后锁定状态回到写入前;
        ``unlock`` 为真 (按来源顺序规则定值的字段) 时写入后解开该字段的锁. 该字段被用户锁着 (``_user_locked_names``) 而本次要写值或解锁时什么都不改, 返回 None;
        ``field_sources`` 只改 ``source`` 给出的那一个键 (站点为 None 时删除该键). 记录已不是待审 (被人工处理或重刮替换)
        或条目不存在时什么都不改, 返回 None; 任何一步失败整体回滚.
        """
        async with self._write_session() as session, staged(session) as records:  # (fork)
            await acquire_write_lock(session)
            review = await session.get(NfoFieldReview, review_id)
            if review is None or review.status is not NfoReviewStatus.PENDING or review.metadata_id != metadata_id:
                return None
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None:
                return None
            if (updates or unlock) and str(review.field) in await _user_locked_names(session, metadata):
                # 用户锁着 (界面设锁 / 手改 / 人工判定): 不写值、不解锁, 记录也不动, 上层记为跳过 (只改理由状态的调用不受影响).
                return None
            if rejudge is not None and not rejudge.begin(review, metadata):  # (fork) 写锁内核对行版本并读旧值
                return None
            before = None
            prior_locks = list(metadata.locked_fields or [])
            if updates:
                fields = dict(_normalize_text_fields(updates))
                if source is not None:
                    key, site = source
                    sources = dict(metadata.field_sources or {})
                    if site is None:
                        sources.pop(key, None)
                    else:
                        sources[key] = site
                    fields["field_sources"] = sources
                async with lineage_write("write_fields"):  # (fork, Q336) 程序按旧 NFO 审核定值, 不是手改
                    if "actors" in fields:
                        note = {
                            "reason": "nfo_review",
                            "refs": {"program": "settle_nfo_review", "review_id": review_id},
                        }
                        await annotate_cast_films(session, {metadata_id: note})
                    before = await self._write_metadata_fields(
                        session,
                        metadata,
                        cast("MetadataFields", fields),
                        mode=WriteMode.AUTO,
                        records=records,
                        actor_genders=actor_genders,
                        bypass_locks=True,
                    )
            # 程序按判定改值不是用户加锁: 锁定状态回到写入前 (写入时已被锁的仍锁着), ``unlock`` 为真时再解开该字段.
            _set_locks(metadata, [f for f in prior_locks if not (unlock and f == str(review.field))])
            session.add(metadata)
            review.status = status
            review.choice = choice
            review.confidence = confidence
            review.reason = reason
            if evidence is not None:
                review.evidence = dict(evidence)
            review.updated_at = _utcnow()
            session.add(review)
            if rejudge is not None:  # (fork) 日志与审核行 / 影片取值同一事务
                session.add(rejudge.finish(review, metadata))
            await records.commit()
            await session.refresh(review)
            await session.refresh(metadata)
            changed = before is not None and _image_signature(metadata) != before
        if changed:
            await self.notify_media_changed(metadata_id)
        return review

    @lineage_entry("nfo_review", decided_by="user")
    async def resolve_nfo_review(
        self, review_id: int, choice: NfoReviewChoice, updates: MetadataFields
    ) -> tuple[Metadata, NfoFieldReview] | None:
        """人工选定取值的落库: 同一个写事务里手动写入字段 (随之锁定) 并把记录记为人工判定.

        与 ``settle_nfo_review`` 同在写锁内串行, 重试不会在两步之间插进来. 记录或条目不存在时返回 None.
        """
        async with (  # (fork)
            self._write_session() as session,
            reviewing(session, "review_nfo") as keep,
            staged(session) as records,
        ):
            await acquire_write_lock(session)
            review = await session.get(NfoFieldReview, review_id)
            if review is None:
                return None
            metadata = await session.get(Metadata, review.metadata_id)
            if metadata is None:
                return None
            await keep.watch("metadata", metadata.id or 0)
            await keep.watch("nfo_field_reviews", review_id)
            before = await self._write_metadata_fields(
                session,
                metadata,
                _normalize_text_fields(updates),
                mode=WriteMode.MANUAL,
                records=records,
                align_keys=True,
            )
            review.status = NfoReviewStatus.MANUAL
            review.choice = choice
            review.updated_at = _utcnow()
            session.add(review)
            records.keep()  # (fork) 清空条目的记录随下面这次提交落库
            await keep.commit(f"NFO 判定: {metadata.number}", "metadata", metadata.id)  # (fork)
            await session.refresh(review)
            await session.refresh(metadata)
            changed = _image_signature(metadata) != before
        if changed:
            await self.notify_media_changed(metadata.id or 0)
        return metadata, review

    def _current_rating_config(self) -> RatingConfig:
        """未注入读取器时按 priority 派生, 与引入综合评分之前的取值一致."""
        if self._rating_config is None:
            return RatingConfig(mode=RatingMode.PRIORITY)
        return self._rating_config()

    async def recompute_ratings(self, cfg: RatingConfig) -> int:
        """按 ``cfg`` 重算全库综合评分, 返回值发生变化的行数.

        每批至多 ``_RATING_BATCH_SIZE`` 行, 每批单独取得写锁并提交, 批间释放写锁以免阻塞抓取任务的写入;
        只写值变化的行, 不修改 ``updated_at``, 也不触发图片变化通知.
        """
        changed = 0
        last_id = 0
        while True:
            async with self._write_session() as session:
                await acquire_write_lock(session)
                stmt = (
                    sa_select(  # (fork) 只取算分要的列, 整行带 raw 读出太慢
                        col(Metadata.id),
                        col(Metadata.scores),
                        col(Metadata.locked_fields),
                        col(Metadata.rating),
                        literal_column(_SCORE_COUNTS_SQL),
                    )
                    .where(col(Metadata.id) > last_id)
                    .order_by(col(Metadata.id))
                    .limit(_RATING_BATCH_SIZE)
                )
                batch = (await (await session.connection()).execute(stmt)).all()
                for film_id, scores, locked_fields, old_rating, counts_json in batch:
                    last_id = film_id
                    counts = json.loads(counts_json) if counts_json else {}
                    rating = compute_rating(
                        scores or {},
                        {site: valid_score_count(value) for site, value in counts.items()},
                        cfg,
                        locked=MetadataField.SCORE in _valid_locked_fields(locked_fields),
                    )
                    if rating != old_rating:
                        await session.exec(update(Metadata).where(col(Metadata.id) == film_id).values(rating=rating))
                        changed += 1
                await session.commit()
            if len(batch) < _RATING_BATCH_SIZE:
                return changed

    @lineage_entry("merge_entries")
    async def merge_metadata_entries(self, target_id: int, source_ids: Sequence[int]) -> Metadata | None:
        """把来源条目的 raw 快照补入目标, 迁移关联记录后删除来源.

        目标字段与锁定集合不变: raw 以目标为准, 来源按传入顺序补入目标缺失的站点, 不重新聚合.
        个人评分同理: 目标为空时取第一个有值的来源, 目标已有则不变.
        媒体文件 / 评论 / 用户标签改挂目标 (标签去重), 分类投影随来源删除.
        target 不存在返回 None; 来源为空 / 含 target / 不存在则抛 ``ValueError``.
        """
        source_id_list = list(dict.fromkeys(source_ids))
        if target_id in source_id_list:
            raise ValueError("合并目标不能是来源之一")
        if not source_id_list:
            raise ValueError("未提供要合并的影片")

        async with self._write_session() as session:
            # 来源判定、raw 合并与关联迁移同处一个写事务: 否则会按旧快照整体写回 raw.
            await acquire_write_lock(session)
            target = await session.get(Metadata, target_id)
            if target is None:
                return None
            sources: list[Metadata] = []
            for source_id in source_id_list:
                source = await session.get(Metadata, source_id)
                if source is None:
                    raise ValueError(f"影片 {source_id} 不存在")
                sources.append(source)
            # 弃置状态跟着条目的压缩包位置走, 合并会把它丢掉; 先撤销弃置再合并.
            if target.discarded_at is not None or any(source.discarded_at is not None for source in sources):
                raise ValueError("已弃置的影片不能合并, 请先撤销弃置")

            async with (
                recording(  # (fork) 来源条目整行与改挂走的评论、文件、标签都能放回
                    session,
                    kind="film_merge",
                    title=f"合并影片 {'、'.join(s.number for s in sources[:3])} 到 {target.number}",
                    action="merge_metadata",
                    entity="metadata",
                    entity_id=target_id,
                ) as rec
            ):
                await rec.capture("metadata", [target_id, *source_id_list])
                await self._merge_into(session, target, sources)
                await rec.commit()
            await session.refresh(target)
        await self._drop_embeddings(source_id_list)
        return target

    async def list_discarded_ids(self) -> list[int]:
        """(fork) 全部已弃置影片的 id."""
        async with self._session() as session:
            rows = (await session.exec(select(Metadata.id).where(col(Metadata.discarded_at).is_not(None)))).all()
        return [i for i in rows if i is not None]

    async def _merge_into(self, session: AsyncSession, target: Metadata, sources: list[Metadata]) -> None:
        target_id = target.id
        assert target_id is not None
        # 目标已有同站而内容不同的来源快照会被丢弃 (先到先得): 先归档.
        seen: dict[str, Any] = dict(target.raw or {})
        for source in sources:
            for site, snapshot in (source.raw or {}).items():
                if site not in seen:
                    seen[site] = snapshot
                elif seen[site] != snapshot:
                    archive_snapshot(
                        kind="metadata",
                        subject_id=target.id,
                        subject=target.number,
                        site=site,
                        reason=REASON_MERGE_DISCARDED,
                        payload=snapshot,
                        extra={"source_id": source.id, "source_number": source.number},
                    )
        target.raw = _merge_raw_snapshots(target.raw or {}, [source.raw or {} for source in sources])
        if target.user_rating is None:
            target.user_rating = next((s.user_rating for s in sources if s.user_rating is not None), None)
        target.updated_at = _utcnow()
        session.add(target)

        target_tag_ids = set(
            (
                await session.exec(
                    select(MetadataUserTag.user_tag_id).where(col(MetadataUserTag.metadata_id) == target_id)
                )
            ).all()
        )
        now = _utcnow()
        for source in sources:
            assert source.id is not None
            source_id = source.id
            await session.exec(
                update(Comment).where(col(Comment.metadata_id) == source_id).values(metadata_id=target_id)
            )
            await session.exec(
                update(MediaFile)
                .where(col(MediaFile.metadata_id) == source_id)
                .values(metadata_id=target_id, updated_at=now)
            )
            source_tag_ids = set(
                (
                    await session.exec(
                        select(MetadataUserTag.user_tag_id).where(col(MetadataUserTag.metadata_id) == source_id)
                    )
                ).all()
            )
            for tag_id in source_tag_ids - target_tag_ids:
                session.add(MetadataUserTag(metadata_id=target_id, user_tag_id=tag_id))
                target_tag_ids.add(tag_id)
            await session.exec(sqla_delete(MetadataUserTag).where(col(MetadataUserTag.metadata_id) == source_id))
            await cascade_delete_metadata(session, source)

        # 目标与来源的 VR 状态可能不同: 迁来的文件按目标重算有效分辨率.
        moved = await session.exec(select(MediaFile).where(col(MediaFile.metadata_id) == target_id))
        for media in moved.all():
            await sync_definition(session, media)
            session.add(media)

    async def list_discarded_video_dirs(self) -> list[str]:
        """全部已弃置条目记录的原视频所在目录 (去重); 弃置记录损坏的条目跳过.

        清理清单据此不把这些目录判为残留: 弃置后它们只剩 NFO 与图片, 用户要留着, 以后放回视频即可播放.
        """
        async with self._session() as session:
            rows = (await session.exec(select(Metadata.discard).where(col(Metadata.discarded_at).is_not(None)))).all()
        folders: dict[str, None] = {}
        for raw in rows:
            try:
                record = DiscardRecord.model_validate(raw or {})
            except ValueError:
                continue
            for archive in record.archives:
                folders[str(PurePath(archive.video.path).parent)] = None
        return list(folders)

    async def apply_metadata_discard(
        self,
        metadata_id: int,
        record: DiscardRecord,
        media_file_ids: Sequence[int],
        *,
        at: datetime | None = None,
        packs: Mapping[str, PackFile] | None = None,
    ) -> Metadata | None:
        """弃置落库: 同一事务里写弃置状态并删除已被移走的视频的文件行. (fork) ``packs``: 这次写出的包的大小与 SHA-1.

        条目不存在或已处于弃置状态返回 None, 什么也不写; 这两种情形调用方先于动文件检查过,
        走到这里只可能是并发改动, 此时文件已移走, 由调用方放回.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None or metadata.discarded_at is not None:
                return None
            note_series(
                session, [metadata.series]
            )  # (fork, 12-21 系列门槛) 部数变了: 提交前判断 (只升不降, 弃置不会降级)
            now = _utcnow()
            # (fork) ``at``: 调用方已写进 ``.data`` 包的弃置时间, 库里与包里同一个时刻
            metadata.discarded_at = at if at is not None else now
            metadata.discard = record.model_dump(mode="json")
            metadata.updated_at = now
            session.add(metadata)
            await _register_packs(session, metadata, record, packs)
            for chunk in chunks(list(media_file_ids)):
                gone = (
                    await session.exec(
                        sqla_delete(MediaFile)
                        .where(col(MediaFile.id).in_(chunk), col(MediaFile.metadata_id) == metadata_id)
                        .returning(col(MediaFile.id), col(MediaFile.created_at))
                    )
                ).all()
                for row_id, created in gone:  # (fork)
                    record_media(row_id, created)
            await session.commit()
            await session.refresh(metadata)
            return metadata

    async def sync_discard_packs(self) -> None:
        """(fork) 启动对账 (可重复跑): 按现有弃置记录把包登记补齐 (大小与 SHA-1 留空, 不读包); 打包中断留下、文件也不在的占位删掉.
        别的行从不删, 本机那份已移走 (上传后清掉) 的也留着."""
        # 查盘放在写锁外 (文件可能在慢盘或网络盘上)
        async with self._session() as session:
            stmt = select(col(DiscardPack.id), col(DiscardPack.path)).where(col(DiscardPack.state) == "writing")
            writing = list((await session.exec(stmt)).all())
        missing = await asyncio.to_thread(lambda: {i for i, path in writing if not Path(path).is_file()})
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for film in (await session.exec(select(Metadata).where(col(Metadata.discarded_at).is_not(None)))).all():
                if record := _discard_record(film):
                    await _register_packs(session, film, record)
            for row in (await session.exec(select(DiscardPack).where(col(DiscardPack.state) == "writing"))).all():
                if row.id in missing:
                    await session.delete(row)
            await session.commit()

    async def reserve_discard_packs(
        self, number: str, variant: str, packs: Sequence[tuple[str, str, str | None]]
    ) -> None:
        """(fork) 打包前把 ``(种类, 路径, 钥匙编号)`` 占住: 包还没进记录时钥匙也删不掉. 已有同路径同钥匙的行不再插."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for kind, path, key_id in packs:
                stmt = select(DiscardPack).where(col(DiscardPack.path) == path)
                if any(row.key_id == key_id for row in (await session.exec(stmt)).all()):
                    continue
                session.add(
                    DiscardPack(number=number, variant=variant, kind=kind, path=path, key_id=key_id, state="writing")
                )
            await session.commit()

    async def activate_discard_packs(self, packs: Sequence[DiscardPack]) -> None:
        """(fork) 刚写好并核对过的包 (带着大小与 SHA-1) 转成正式登记, 一个事务; 不经弃置记录的包 (如网盘原档) 用."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for pack in packs:
                await _register_pack(session, pack, PackFile(pack.size, pack.sha1))
            await session.commit()

    async def release_discard_packs(self, paths: Sequence[str]) -> None:
        """(fork) 撤掉这些路径上还没转正的占位."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(
                sqla_delete(DiscardPack).where(col(DiscardPack.path).in_(paths), col(DiscardPack.state) == "writing")
            )
            await session.commit()

    async def retire_discard_packs(self, ids: Collection[int]) -> int:
        """(fork) 用户确认这些包在 115 上已删除: 记退役时间, 不删行."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            now, retired = _utcnow(), 0
            for part in chunks(list(ids)):
                result = await session.exec(
                    update(DiscardPack)
                    .where(col(DiscardPack.id).in_(part), col(DiscardPack.retired_at).is_(None))
                    .values(retired_at=now)
                )
                retired += result.rowcount
            await session.commit()
            return retired

    async def record_discard_pack_upload(
        self,
        pack_id: int,
        *,
        written_at: datetime,
        sha1: str,
        size: int,
        remote_id: str,
        remote_path: str,
        uploaded_at: datetime,
    ) -> bool:
        """(fork) 上传到 115 并核对后回填; 返回假表示没有填.

        ``written_at`` 传上传之前读到的那一行的值, ``sha1``、``size`` 传**实际上传的那个文件**的 SHA-1 (大小写不论) 与字节数: 和这一行现在的
        不同就不填 (其间包重新写过, 或传的不是登记的那个文件). 正在写的、已被替换的行也不收.

        登记里没有 SHA-1 的是旧包 (新写的包都有): 只比字节数, 字节数也没登记就只认 ``written_at``. 不把上传的 SHA-1 补进登记 ——
        登记里有 SHA-1 表示包里有 ``SHA1SUMS``, 旧包没有, 补了以后还原会当成缺清单拒绝.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(DiscardPack, pack_id)
            if row is None or row.state not in ("active", "restore_pending") or row.written_at != written_at:
                return False
            if row.sha1 is None:
                if row.size is not None and row.size != size:
                    return False
            elif row.sha1.upper() != sha1.upper():
                return False
            row.remote_id, row.remote_path, row.uploaded_at = remote_id, remote_path, uploaded_at
            session.add(row)
            await session.commit()
            return True

    async def discard_pack_files(self, paths: Collection[str]) -> dict[str, PackFile]:
        """(fork) 这些登记路径上现在那个包登记的字节数、SHA-1 与在 115 上的位置; 没有登记行的不在结果里."""
        async with self._session() as session:
            rows = await session.exec(
                select(DiscardPack.path, DiscardPack.size, DiscardPack.sha1, DiscardPack.remote_path).where(
                    col(DiscardPack.path).in_(list(paths)), col(DiscardPack.state).in_(("active", "restore_pending"))
                )
            )
            return {path: PackFile(size, sha1, remote_path) for path, size, sha1, remote_path in rows.all()}

    async def import_discard_packs(self, packs: Sequence[DiscardPack]) -> int:
        """(fork) 导入的包登记: 缺的补上 (按路径加钥匙认), 已有的不动. 返回新增行数."""
        added = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            seen = {
                (row.path, row.key_id or row.password_id) for row in (await session.exec(select(DiscardPack))).all()
            }
            for pack in packs:
                identity = (pack.path, pack.key_id or pack.password_id)
                if identity not in seen:
                    seen.add(identity)
                    session.add(pack)
                    added += 1
            await session.commit()
        return added

    async def set_internal_pack_state(self, number: str, variant: str, state: str) -> None:
        """(fork) 这部片的 ``.internal`` 登记行在 ``active`` / ``restore_pending`` 之间切换 (被替换的旧行不动)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(
                update(DiscardPack)
                .where(
                    col(DiscardPack.number) == number,
                    col(DiscardPack.variant) == variant,
                    col(DiscardPack.kind) == "internal",
                    col(DiscardPack.state).in_(("active", "restore_pending")),
                )
                .values(state=state)
            )
            await session.commit()

    async def list_discard_packs(self) -> list[DiscardPack]:
        async with self._session() as session:
            return list((await session.exec(select(DiscardPack))).all())

    async def list_film_numbers(self) -> list[tuple[int, str]]:
        """(fork) 全部影片条目的 ``(id, 番号)``."""
        async with self._session() as session:
            rows = (await session.exec(select(col(Metadata.id), col(Metadata.number)))).all()
        return [(film_id, number) for film_id, number in rows if film_id is not None]

    async def numbers_present(self, numbers: Collection[str]) -> set[str]:
        """(fork) 这些番号 (忽略大小写) 里库里还有条目的那些 (返回大写)."""
        wanted = sorted({n.upper() for n in numbers})
        if not wanted:
            return set()
        async with self._session() as session:
            found: set[str] = set()
            for chunk in chunks(wanted):
                # 走 ix_metadata_number
                stmt = select(Metadata.number).where(col(Metadata.number).collate("NOCASE").in_(chunk))
                found.update(n.upper() for n in (await session.exec(stmt)).all())
            return found

    async def set_discard_record(
        self, metadata_id: int, record: DiscardRecord, packs: Mapping[str, PackFile] | None = None
    ) -> Metadata | None:
        """(fork) 只改已弃置片的弃置记录 (如补写 ``.data`` 包后登记路径); 没弃置或不存在返回 None. 不动弃置时间.
        ``packs``: 这次写出的包的大小与 SHA-1."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None or metadata.discarded_at is None:
                return None
            metadata.discard = record.model_dump(mode="json")
            session.add(metadata)
            await _register_packs(session, metadata, record, packs)
            await session.commit()
            await session.refresh(metadata)
            return metadata

    async def clear_metadata_discard(self, metadata_id: int) -> Metadata | None:
        """清除弃置状态. 条目不存在返回 None; 本来就不是弃置状态时原样返回."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None:
                return None
            if metadata.discarded_at is not None:
                metadata.discarded_at = None
                metadata.discard = None
                note_series(session, [metadata.series])  # (fork, 12-21 系列门槛) 取消弃置: 部数回升, 可能激活
                metadata.updated_at = _utcnow()
                session.add(metadata)
                await session.commit()
                await session.refresh(metadata)
            return metadata

    async def live_resource_columns(self) -> tuple[list[FilmResourceRefs], list[list[str]]]:
        """(fork) 没弃置的影片与全部演员引用的资源地址. 只取地址那几列: 整行读全库要一分钟, 而启动对账和每次弃置都要这一份."""
        async with self._session() as session:
            films = await session.exec(
                select(
                    col(Metadata.poster_urls),
                    col(Metadata.thumb_urls),
                    col(Metadata.trailer_urls),
                    col(Metadata.extrafanart_urls),
                ).where(metadata_not_discarded())
            )
            refs = [FilmResourceRefs(p or [], t or [], v or [], e or {}) for p, t, v, e in films.all()]
            actors = await session.exec(select(col(Actor.image_urls)))
            return refs, [urls for urls in actors.all() if urls]

    async def film_resource_ref_page(self, after_id: int, limit: int) -> list[tuple[int, FilmResourceRefs]]:
        """(fork) 按 id 分批: ``(id, 引用的资源地址)``, 只取地址那几列. 含弃置的全部影片
        (与 ``live_resource_columns`` 不同: 清理孤儿资源时弃置片引用的也算仍被引用)."""
        stmt = (
            sa_select(
                col(Metadata.id),
                col(Metadata.poster_urls),
                col(Metadata.thumb_urls),
                col(Metadata.trailer_urls),
                col(Metadata.extrafanart_urls),
            )
            .where(col(Metadata.id) > after_id)
            .order_by(col(Metadata.id))
            .limit(limit)
        )
        async with self._session() as session:
            rows = (await (await session.connection()).execute(stmt)).all()
            return [
                (int(row[0] or 0), FilmResourceRefs(row[1] or [], row[2] or [], row[3] or [], row[4] or {}))
                for row in rows
            ]

    async def list_metadata_raw(self, *, offset: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        """站点快照状态用 (只读, 按 id 分页, 不含已弃置的): 条目的身份键、内容类型与全部站点快照 ``raw``."""
        async with self._session() as session:
            result = await session.exec(
                select(Metadata).where(metadata_not_discarded()).order_by(col(Metadata.id)).offset(offset).limit(limit)
            )
            return [
                {
                    "id": m.id,
                    "number": m.number,
                    "variant": m.variant,
                    "content_type": m.content_type,
                    "raw": m.raw or {},
                }
                for m in result.all()
            ]

    async def list_metadata_values(self, *, offset: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        """第二层自检用: 条目的身份键、第二层指针与全部登记的值列 (只读, 按 id 分页)."""
        from ...lineage.fields import RECORDED

        names = ["id", "number", "variant", "lineage_judgment_id", *sorted(RECORDED - {"rating"})]
        async with self._session() as session:
            result = await session.exec(
                select(*[getattr(Metadata, n) for n in names]).order_by(col(Metadata.id)).offset(offset).limit(limit)
            )
            return [dict(zip(names, row, strict=True)) for row in result.all()]

    @lineage_entry("choose_source", decided_by="user")
    async def choose_field_source(
        self,
        metadata_id: int,
        field: MetadataField,
        site: str,
        value: Any,
        *,
        payload_sha256: str | None,
        keep_locked: bool,
    ) -> Metadata | None:
        """用户在详情页给一个字段换来源站 (或对锁定值的来源已被判成另一部的字段改用另一个站): 写入该站快照里的值,
        ``field_sources`` 记这个站, 第二层记 ``decided_by=user``. ``keep_locked`` 为假时写完解开该字段的锁 (来源站正常了, 之后随刮削更新).

        不存在返回 None. 写值同 ``settle_nfo_review``: 不跳过锁定、名字按比对键对齐.
        """
        async with self._write_session() as session, staged(session) as records:  # (fork)
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None:
                return None
            name = str(field)
            old_value = copy.deepcopy(getattr(metadata, name, None))
            sources = {**(metadata.field_sources or {}), name: site}
            entry = records.new(**_film_change(metadata, "film_source", "换来源站"))  # (fork, Q627)
            await _keep_film(entry, metadata_id)
            await self._write_metadata_fields(
                session,
                metadata,
                cast("MetadataFields", {name: value, "field_sources": sources}),  # ty: ignore[redundant-cast]
                mode=WriteMode.AUTO,
                records=records,
                bypass_locks=True,
                align_keys=True,
            )
            if not keep_locked:
                _set_locks(metadata, [f for f in (metadata.locked_fields or []) if f != name])
            else:
                # 用户选了来源并要求保持锁定: 这把锁是用户的.
                _set_locks(metadata, {*(metadata.locked_fields or []), name}, user_added=[name])
            session.add(metadata)
            note_source(
                metadata.number,
                metadata.variant or "",
                name,
                origin="site",
                source_key=site,
                payload_sha256=payload_sha256,
                steps='["user_chose_source"]',
                locked=1 if keep_locked else 0,
            )
            record_field_change(
                kind="metadata",
                subject_id=metadata.id,
                subject=metadata.number,
                field=name,
                before=old_value,
                after=getattr(metadata, name, None),
                source="manual",
            )
            await entry.stage()
            await records.commit()
            await session.refresh(metadata)
            return metadata

    async def set_lineage_judgment(self, metadata_id: int, judgment_id: int | None) -> None:
        """第二层记录写好后更新指针 (``metadata.lineage_judgment_id``); 不动 ``updated_at``."""
        async with self._write_session() as session:
            await session.exec(
                update(Metadata).where(col(Metadata.id) == metadata_id).values(lineage_judgment_id=judgment_id)
            )
            await session.commit()

    async def set_metadata_locks(
        self,
        metadata_id: int,
        fields: Collection[MetadataField],
        *,
        by_user: bool = True,
        mark_user: Collection[MetadataField] = (),
    ) -> Metadata | None:
        """整体替换锁定字段集合, 不修改 ``updated_at``. 不存在返回 None.

        ``by_user`` (默认; 界面与助手工具走这里) 为真时, 相对现有锁**新增**的字段记入 ``user_locked_fields`` (重导时据此保留);
        原来就锁着的不改记录 (整体替换时界面会把现有锁一并发回来). ``mark_user`` 里的字段 (界面「全部锁定」这类明确要锁住的动作) 不论原来是否已锁
        都记为用户锁, 旧版本导入留下的锁也因此转成用户锁. 去掉的锁一并从记录里去掉. 程序自己调时传 ``by_user=False``.
        先取写锁: 要读出现有的锁才算得出新增了哪些, 读写同在一个事务里, 不与刮削解锁、手改写入交错.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None:
                return None
            wanted = {str(field) for field in fields}
            added = (
                (wanted - set(metadata.locked_fields or []) | {str(f) for f in mark_user}) & wanted
                if by_user
                else set()
            )
            async with recording(session, **_film_change(metadata, "film_locks", "改字段锁")) as rec:  # (fork, Q627)
                await rec.capture_rows("metadata", "id", [metadata_id], full=True)
                _set_locks(metadata, wanted, user_added=added)
                session.add(metadata)
                await rec.commit()
            await session.refresh(metadata)
            return metadata

    async def release_stale_locks(self, metadata_id: int, fields: Collection[MetadataField]) -> set[str]:
        """程序解开 ``fields`` 里已过时的锁 (旧译文留下的), 返回实际解开的字段名; 不修改 ``updated_at``.

        在写事务里**重读**这一行: 只去掉 ``fields`` 里此刻没有用户证据的锁 (口径见 ``user_evidence_fields``), 别的锁与用户记录一概不动.
        规划到写入之间用户新加的锁 (或把旧锁标成用户锁) 因此不会被覆盖. 条目不存在时返回空集.
        """
        wanted = {str(field) for field in fields}
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None:
                return set()
            drop = (wanted & set(metadata.locked_fields or [])) - await _user_locked_names(session, metadata)
            if not drop:
                return set()
            _set_locks(metadata, [name for name in metadata.locked_fields or [] if name not in drop])
            session.add(metadata)
            await session.commit()
            return drop

    async def delete_metadata(self, metadata_id: int) -> bool:
        """级联见 ``cascade_delete_metadata``. 不存在返回 False."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            metadata = await session.get(Metadata, metadata_id)
            if metadata is None:
                return False
            async with recording(session, **_film_record([metadata], "delete_metadata", None)) as rec:  # (fork)
                await rec.capture("metadata", [metadata_id])
                _archive_deleted_film(metadata)
                await cascade_delete_metadata(session, metadata)
                await rec.commit()
        await self._drop_embeddings([metadata_id])
        return True

    async def delete_discarded_metadata(
        self,
        metadata_id: int | None = None,
        *,
        expect_count: int | None = None,
        only_ids: Collection[int] | None = None,
        batch: str | None = None,
    ) -> list[DeletedFilm]:
        """(fork) 删除弃置片的数据库数据 (影片行、关联、挂在它名下的审核等记录), 只对已弃置的片生效.

        ``metadata_id`` 给出时只删这一部 (不存在或没弃置返回空表); ``None`` 时删全部弃置片, 此时 ``expect_count``
        必须等于事务内数出的弃置片数量, 否则抛 ``DiscardedCountMismatch``、什么也不删.
        是否弃置、数量都在写事务里重新判定: 判定之后被撤销弃置的片不会被删. 返回删掉的片的快照 (按 id).
        不碰任何文件: 数据目录的缓存文件与第二层记录由调用方在这之后清, NAS / 115 上的文件不属于这里.
        删前的各站快照照常归档 (同普通删除), 编号与数量先写一行日志.

        删全部时必须给 ``expect_count`` (缺了抛 ``ValueError``, 默认参数不能等于「不确认删全部」); 给了 ``only_ids``
        (已写进备份的那一批) 时事务内的弃置片集合必须与它完全一致.
        """
        if metadata_id is None and expect_count is None:
            raise ValueError("删除全部弃置片必须给出确认数量")
        async with self._write_session() as session:
            await acquire_write_lock(session)
            if metadata_id is None:
                rows = list(
                    (
                        await session.exec(
                            select(Metadata).where(col(Metadata.discarded_at).is_not(None)).order_by(col(Metadata.id))
                        )
                    ).all()
                )
                if len(rows) != expect_count or (only_ids is not None and {m.id for m in rows} != set(only_ids)):
                    raise DiscardedCountMismatch(len(rows))
            else:
                one = await session.get(Metadata, metadata_id)
                rows = [one] if one is not None and one.discarded_at is not None else []
            if not rows:
                return []
            for film in rows:  # 包还在 115 上: 删影片数据前确保登记齐
                if record := _discard_record(film):
                    await _register_packs(session, film, record)
            snapshots = [
                DeletedFilm(
                    id=int(m.id),
                    number=m.number,
                    variant=m.variant,
                    poster_urls=list(m.poster_urls or []),
                    thumb_urls=list(m.thumb_urls or []),
                    trailer_urls=list(m.trailer_urls or []),
                    extrafanart_urls={k: list(v) for k, v in (m.extrafanart_urls or {}).items()},
                )
                for m in rows
                if m.id is not None
            ]
            logger.warning(
                "discarded films data deleting",
                count=len(snapshots),
                numbers=[f"{f.number}|{f.variant}" if f.variant else f.number for f in snapshots],
            )
            ids = [f.id for f in snapshots]
            batch = batch or (new_batch() if len(rows) > 1 else None)  # (fork)
            async with staged(session) as records:  # (fork) 一个事务, 记录每 200 部一条
                for start in range(0, len(rows), BATCH_SIZE):
                    part = rows[start : start + BATCH_SIZE]
                    part_ids = [int(m.id) for m in part if m.id is not None]
                    rec = records.new(**_film_record(part, "delete_discarded", batch))
                    await rec.capture("metadata", part_ids)
                    for m in part:
                        _archive_deleted_film(m)
                        await cascade_delete_metadata(session, m)
                    await _delete_cascading_children(session, part_ids)
                    await rec.stage()
                await records.commit()
        await self._drop_embeddings(ids)
        return snapshots

    async def batch_delete_metadata(self, ids: list[int]) -> tuple[int, int]:
        """级联与 :meth:`delete_metadata` 一致. 不存在的 id 计入 missing.

        (fork) 每 200 部一个写事务、一条撤销记录 (同一批次号): 几千部时写锁不长占, 中途出错时已删的那几批都能整批恢复.
        """
        wanted = unique_ids(ids)
        batch = new_batch() if len(wanted) > 1 else None
        total = missing = 0
        for start in range(0, len(wanted), BATCH_SIZE):
            part = wanted[start : start + BATCH_SIZE]
            async with self._write_session() as session:
                await acquire_write_lock(session)
                films = [f for i in part if (f := await session.get(Metadata, i)) is not None]
                missing += len(part) - len(films)
                if not films:
                    continue
                removed = [int(f.id) for f in films if f.id is not None]
                async with recording(session, **_film_record(films, "batch_delete_metadata", batch)) as rec:
                    await rec.capture("metadata", removed)
                    for film in films:
                        _archive_deleted_film(film)
                        await cascade_delete_metadata(session, film)
                    await rec.commit()
            await self._drop_embeddings(removed)
            total += len(removed)
            if start + BATCH_SIZE < len(wanted):  # (fork) 给别的进程留写库的空当
                await asyncio.sleep(YIELD_SECONDS)
        return total, missing

    async def _drop_embeddings(self, metadata_ids: list[int]) -> None:
        """主库提交之后清除 sidecar: 跨库没有事务, 先删除向量会在主库回滚时丢弃仍有效的数据.
        清理失败只留下孤儿行: 检索侧回查主库时会将其过滤, 下次全量索引再删除, 因此仅记录日志."""
        if self._embeddings is None or not metadata_ids:
            return
        try:
            with failures.watch("embedding_cleanup", "已删影片的向量清不掉"):
                await self._embeddings.delete_metadata(metadata_ids)
        except Exception:
            logger.warning("embedding cleanup failed", metadata_ids=metadata_ids, exc_info=True)
