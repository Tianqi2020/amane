"""无前缀名为包内公开 API; 不经 ``amane.db.repos`` 导出面暴露."""

import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, cast

import structlog
from sqlalchemy import and_, bindparam, distinct, exists, literal, tuple_, update
from sqlalchemy import delete as sqla_delete
from sqlalchemy.orm import Mapped, aliased
from sqlalchemy.sql.functions import count
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ...aggregate.actor_identity_rules import FEMALE_CAST_EVIDENCE  # (fork)
from ...aggregate.actor_merge import costar_pieces, is_note_word, legacy_only_names
from ...aggregate.actor_site_ids import person_ids_by_name
from ...aggregate.given_name import web_credits  # (fork)
from ...aggregate.maker_composite import parse_composite  # (fork)
from ...enums import ActorField, ActorGender, Language
from ...lineage.guard import (
    annotate_cast_films,
    lineage_entry,
    lineage_write,
    note_cast_links,
    note_changes,
    note_scalar_rewrite,
    paired_renames,
)
from ...parsing import is_vr_tag, split_actor_aliases
from ...utils.collections import unique_ids
from ...utils.glyphs import is_target_glyph
from ...utils.name_key import has_han_or_kana, is_placeholder_name
from ...utils.name_key import match_key as compute_match_key
from ...utils.name_variant_key import same_only_by_phrase
from .. import rules_cache  # (fork)
from ..actor_lookup import (
    RELINK_NAMES_KEY,
    generic_witness,
    list_actor_aliases,
    resolve_actor_by_name,
    weak_alias_unbacked,
)
from ..actor_person import locked_fields_of, merge_person_fields_into_target
from ..alias_films import alias_holders_by_name, alias_owner
from ..facet_rules import (
    BRAND_ID_KEYS,
    PRIMARY_NAME_SITES,
    FacetFieldValues,
    RuleEntry,
    RuleRow,
    RulesByKind,
    RulesBySource,
    apply_metadata_facet_fields,
    drop_foreign_brand_rules,
    empty_rules_by_kind,
    facet_field_values,
    r18_ids_from_snapshots,
    resolve_name,
    rules_from_rows,
    write_facet_field_values,
)
from ..locked_skip_models import FacetLockedSkip  # (fork)
from ..maker_lexicon import split_composite_makers  # (fork)
from ..models import (
    FAVORITE_FACET_ENTITIES,
    SCRAPE_FACET_KINDS,
    Actor,
    ActorAlias,
    ActorUserTag,
    Comment,
    CostarRecord,
    CostarStatus,
    Director,
    FacetFilmRule,
    FacetFilmRuleRemoval,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    FacetRuleOrigin,
    FacetSortField,
    MediaFile,
    MediaFileStatus,
    Metadata,
    MetadataActor,
    MetadataDirector,
    MetadataTag,
    MetadataUserTag,
    Publisher,
    Series,
    SortOrder,
    Studio,
    Tag,
    UserTag,
    metadata_not_discarded,
)
from ..orphan_requests import request_orphan_sweep  # (fork)
from ..performer_flag_models import ActorPerformerFlag, MoviePerformerFlag  # (fork)
from ..release_version_models import MetadataReleaseVersion  # (fork)
from ..removal_log import record_entity, record_film
from ..repo_types import (
    FacetBatchResult,
    FacetChange,
    FacetItem,
    FacetRename,
    MetadataFacetChange,
    RuleChange,
    UndoConflictError,
    UserTagLinkAction,
    UserTagLinkResult,
    UserTagScope,
    _facet_primary_order,
    _utcnow,
)
from ..series_state import carry_activation, note_series  # (fork)
from .actor_merge_memory import merged_actor_names  # (fork)
from .actor_overview import move_overview_records
from .actor_protections import move_actor_protections  # (fork)
from .base import PERFORMER_FLAG_PENDING_KEY, chunks  # (fork)
from .compilations import detach_compilation  # (fork)
from .costars import APPROVED
from .director_align import align_directors_to_existing  # (fork)
from .facet_locks import FACET_LOCK_COLUMN, keep_locked, user_locked_facets  # (fork)
from .localized_names import FACET_NAME_KINDS  # (fork)
from .manual_rules import KEY_MATCH_KINDS, add_manual_key_rules  # (fork)
from .media import sync_definition
from .name_search import actor_match, matched_other_names, name_match  # (fork)
from .series_catalog_links import carry_links_on_merge  # (fork)
from .series_namesakes import namesake_series  # (fork)

if TYPE_CHECKING:
    from ...undo import Recorder

logger = structlog.get_logger()

FILM_CAST_GENDER_SOURCE = "film_cast"
"""``Actor.field_sources['gender']`` 的取值: 性别只来自影片出演名单 (未经演员资料站证实); 没有任何来源记录的存量按「未证实」看."""
FILM_SIDE_GENDER_PREFIX = "film_side:"
"""影片侧推断出的女性依据 (DMM 女优编号 / 官方出演者栏 / JavLibrary 演员栏) 写进 ``field_sources['gender']`` 时加的前缀: 它们来自影片名单,
不是演员资料站对这个人的证实, 同样按「未证实」看 (角色名保护、官方名单对账都不能把它当成查得到的真人)."""
FILM_SIDE_GENDER_EVIDENCE = frozenset({"dmm_actress_id", "official_cast", "javlibrary_cast", FEMALE_CAST_EVIDENCE})
"""``infer_gender`` 里影片侧依据的名字; 没加前缀的存量记录也按未证实看."""


def gender_source_label(evidence: str) -> str:
    """``resolution.female_evidence`` -> ``field_sources['gender']`` 的取值: 影片侧依据加 ``FILM_SIDE_GENDER_PREFIX``, 站点依据照旧."""
    return f"{FILM_SIDE_GENDER_PREFIX}{evidence}" if evidence in FILM_SIDE_GENDER_EVIDENCE else evidence


def gender_source_confirmed(source: str | None) -> bool:
    """性别来源是否经演员资料站证实 (影片名单 / 旧 NFO / 影片侧推断 / 自动判成虚拟 / 没有记录都不算)."""
    value = str(source or "")
    return not (
        value in {FILM_CAST_GENDER_SOURCE, "local_nfo", "legacy_nfo", "auto_virtual", ""}
        or value.startswith(FILM_SIDE_GENDER_PREFIX)
        or value in FILM_SIDE_GENDER_EVIDENCE
    )


def select_facet_link_ids(
    entity_column: Mapped[int], facet_column: Mapped[int], facet_ids: Sequence[int] | None, *, match_all: bool
) -> SelectOfScalar[int] | None:
    """每组至多生成一条子查询, 避免表达式深度随 id 数增长."""
    ids = unique_ids(facet_ids)
    if not ids:
        return None
    matched = select(entity_column).where(facet_column.in_(ids))
    if match_all and len(ids) > 1:
        matched = matched.group_by(entity_column).having(count(distinct(facet_column)) == len(ids))
    return matched


# 关联表投影: Metadata list JSON 为真值 (actor/director/tag), 或纯挂载 (user_tag).
# 标量投影: Metadata.studio/publisher/series 字符串为真值, 实体表按 name 对齐.
type _NamedEntity = Actor | Director | Tag | UserTag | Studio | Publisher | Series

_LOCKED_KIND: dict[str, FacetKind] = {column: kind for kind, column in FACET_LOCK_COLUMN.items()}  # (fork)

# 关联表投影对应的三个分类; 批量治理按 kind 分组重建.
LINK_KINDS: tuple[FacetKind, ...] = (FacetKind.ACTOR, FacetKind.DIRECTOR, FacetKind.TAG)


@dataclass(frozen=True, slots=True)
class _LinkFacetSpec:
    kind: FacetKind
    entity: type[Actor] | type[Director] | type[Tag] | type[UserTag]
    link: type[MetadataActor] | type[MetadataDirector] | type[MetadataTag] | type[MetadataUserTag]
    link_fk: Any
    #: 关联表的 position 列; 用户标签挂载不保序, 没有该列.
    link_position: Any = None
    label: str = ""
    get_names: Callable[[Metadata], list[str]] | None = None
    set_names: Callable[[Metadata, list[str]], None] | None = None
    #: 关联行工厂, 批量重建投影时按下标写 position.
    build: Callable[[int, int, int], MetadataActor | MetadataDirector | MetadataTag] | None = None
    alias_model: type[ActorAlias] | None = None  # 仅 Actor 搜索一并命中别名行


@dataclass(frozen=True, slots=True)
class _ScalarFacetSpec:
    kind: FacetKind
    entity: type[Studio] | type[Publisher] | type[Series]
    meta_col: Mapped
    label: str


def _get_actors(m: Metadata) -> list[str]:
    return m.actors


def _set_actors(m: Metadata, names: list[str]) -> None:
    m.actors = names


def _get_directors(m: Metadata) -> list[str]:
    return m.directors


def _set_directors(m: Metadata, names: list[str]) -> None:
    m.directors = names


def _get_tags(m: Metadata) -> list[str]:
    return m.tags


def _set_tags(m: Metadata, names: list[str]) -> None:
    m.tags = names


LINK_FACETS: dict[FacetKind, _LinkFacetSpec] = {
    FacetKind.ACTOR: _LinkFacetSpec(
        kind=FacetKind.ACTOR,
        entity=Actor,
        link=MetadataActor,
        link_fk=MetadataActor.actor_id,
        link_position=MetadataActor.position,
        label="演员",
        get_names=_get_actors,
        set_names=_set_actors,
        build=lambda metadata_id, actor_id, position: MetadataActor(
            metadata_id=metadata_id, actor_id=actor_id, position=position
        ),
        alias_model=ActorAlias,
    ),
    FacetKind.DIRECTOR: _LinkFacetSpec(
        kind=FacetKind.DIRECTOR,
        entity=Director,
        link=MetadataDirector,
        link_fk=MetadataDirector.director_id,
        link_position=MetadataDirector.position,
        label="导演",
        get_names=_get_directors,
        set_names=_set_directors,
        build=lambda metadata_id, director_id, position: MetadataDirector(
            metadata_id=metadata_id, director_id=director_id, position=position
        ),
    ),
    FacetKind.TAG: _LinkFacetSpec(
        kind=FacetKind.TAG,
        entity=Tag,
        link=MetadataTag,
        link_fk=MetadataTag.tag_id,
        link_position=MetadataTag.position,
        label="标签",
        get_names=_get_tags,
        set_names=_set_tags,
        build=lambda metadata_id, tag_id, position: MetadataTag(
            metadata_id=metadata_id, tag_id=tag_id, position=position
        ),
    ),
    FacetKind.USER_TAG: _LinkFacetSpec(
        kind=FacetKind.USER_TAG,
        entity=UserTag,
        link=MetadataUserTag,
        link_fk=MetadataUserTag.user_tag_id,
        label="用户标签",
    ),
}

SCALAR_FACETS: dict[FacetKind, _ScalarFacetSpec] = {
    FacetKind.STUDIO: _ScalarFacetSpec(
        kind=FacetKind.STUDIO,
        entity=Studio,
        meta_col=col(Metadata.studio),
        label="片商",
    ),
    FacetKind.PUBLISHER: _ScalarFacetSpec(
        kind=FacetKind.PUBLISHER,
        entity=Publisher,
        meta_col=col(Metadata.publisher),
        label="发行商",
    ),
    FacetKind.SERIES: _ScalarFacetSpec(
        kind=FacetKind.SERIES,
        entity=Series,
        meta_col=col(Metadata.series),
        label="系列",
    ),
}

# 真值列: kind → (Metadata 列名, 取值函数). 批量写回按变化列分组, 组内一条 executemany.
_SCALAR_COLUMN = {FacetKind.STUDIO: "studio", FacetKind.PUBLISHER: "publisher", FacetKind.SERIES: "series"}

_FACET_COLUMNS: tuple[tuple[FacetKind, str, Callable[[FacetFieldValues], object]], ...] = (
    (FacetKind.ACTOR, "actors", lambda values: values.actors),
    (FacetKind.DIRECTOR, "directors", lambda values: values.directors),
    (FacetKind.TAG, "tags", lambda values: values.tags),
    (FacetKind.STUDIO, "studio", lambda values: values.studio),
    (FacetKind.PUBLISHER, "publisher", lambda values: values.publisher),
    (FacetKind.SERIES, "series", lambda values: values.series),
)


@dataclass(frozen=True, slots=True)
class _UserTagLinkSpec:
    """用户标签挂载的目标实体与关联表.

    影片与演员的挂载关系结构相同, 差异只在实体模型、关联模型与对应列.
    """

    entity: type[Metadata] | type[Actor]
    link: type[MetadataUserTag] | type[ActorUserTag]
    entity_col: Any
    build: Callable[[int, int], MetadataUserTag | ActorUserTag]


_METADATA_USER_TAG_LINK = _UserTagLinkSpec(
    entity=Metadata,
    link=MetadataUserTag,
    entity_col=col(MetadataUserTag.metadata_id),
    build=lambda entity_id, tag_id: MetadataUserTag(metadata_id=entity_id, user_tag_id=tag_id),
)

_ACTOR_USER_TAG_LINK = _UserTagLinkSpec(
    entity=Actor,
    link=ActorUserTag,
    entity_col=col(ActorUserTag.actor_id),
    build=lambda entity_id, tag_id: ActorUserTag(actor_id=entity_id, user_tag_id=tag_id),
)


async def purge_user_tag_links(session: AsyncSession, user_tag_ids: Sequence[int]) -> None:
    """按标签显式删除两张关联表的挂载行, 不依赖 SQLite FK pragma. 提交由调用方负责."""
    ids = unique_ids(user_tag_ids)
    if not ids:
        return
    await session.exec(sqla_delete(MetadataUserTag).where(col(MetadataUserTag.user_tag_id).in_(ids)))
    await session.exec(sqla_delete(ActorUserTag).where(col(ActorUserTag.user_tag_id).in_(ids)))


async def known_entity_ids(session: AsyncSession, spec: _UserTagLinkSpec, entity_ids: Sequence[int]) -> set[int]:
    """这批 id 里真实存在的实体; 挂载判定与「是否值得建标签」共用同一次查询."""
    if not entity_ids:
        return set()
    stmt = select(spec.entity.id).where(col(spec.entity.id).in_(list(entity_ids)))
    return {row for row in (await session.exec(stmt)).all() if row is not None}


async def any_entity_exists(session: AsyncSession, entity_ids: Sequence[int], scope: UserTagScope) -> bool:
    """这批 id 里是否有真实存在的实体; 功能标签据此决定要不要建出标签行, 不把内部分派暴露给调用方."""
    spec = _METADATA_USER_TAG_LINK if scope == "metadata" else _ACTOR_USER_TAG_LINK
    return bool(await known_entity_ids(session, spec, entity_ids))


async def _apply_user_tags(
    session: AsyncSession,
    spec: _UserTagLinkSpec,
    ids: Sequence[int],
    user_tag_ids: Sequence[int],
    action: UserTagLinkAction,
) -> UserTagLinkResult:
    """把一组用户标签应用到一组条目: attach 为并入, detach 为移除, 两者均幂等.

    未知标签 id 抛 ``ValueError`` (请求级错误); 不存在的条目 id 计入 ``missing``, 其余照常处理.
    提交由调用方负责.
    """
    entity_ids = unique_ids(ids)
    tag_ids = unique_ids(user_tag_ids)
    known_tags: set[int] = set()
    if tag_ids:
        tag_rows = (await session.exec(select(UserTag.id).where(col(UserTag.id).in_(tag_ids)))).all()
        known_tags = {row for row in tag_rows if row is not None}
    unknown = [tag_id for tag_id in tag_ids if tag_id not in known_tags]
    if unknown:
        raise ValueError(f"用户标签不存在: {', '.join(str(tag_id) for tag_id in unknown)}")

    known_entities = await known_entity_ids(session, spec, entity_ids)

    linked: set[tuple[int, int]] = set()
    if known_entities and tag_ids:
        link_rows = (
            await session.exec(
                select(col(spec.entity_col), col(spec.link.user_tag_id)).where(
                    col(spec.entity_col).in_(list(known_entities)),
                    col(spec.link.user_tag_id).in_(tag_ids),
                )
            )
        ).all()
        linked = {(entity_id, tag_id) for entity_id, tag_id in link_rows}

    if action == "detach":
        if linked:
            # 已取回的行覆盖了该筛选的全部组合, 因此按两列投影删除不会多删.
            await session.exec(
                sqla_delete(spec.link).where(
                    col(spec.entity_col).in_([entity_id for entity_id, _tag_id in linked]),
                    col(spec.link.user_tag_id).in_([tag_id for _entity_id, tag_id in linked]),
                )
            )
        changed = len({entity_id for entity_id, _tag_id in linked})
    else:
        changed = 0
        for entity_id in known_entities:
            added = False
            for tag_id in tag_ids:
                if (entity_id, tag_id) in linked:
                    continue
                session.add(spec.build(entity_id, tag_id))
                added = True
            if added:
                changed += 1

    return UserTagLinkResult(
        changed=changed,
        unchanged=len(known_entities) - changed,
        missing=len(entity_ids) - len(known_entities),
    )


async def apply_user_tags_to_metadata(
    session: AsyncSession,
    metadata_ids: Sequence[int],
    user_tag_ids: Sequence[int],
    action: UserTagLinkAction,
) -> UserTagLinkResult:
    return await _apply_user_tags(session, _METADATA_USER_TAG_LINK, metadata_ids, user_tag_ids, action)


async def apply_user_tags_to_actors(
    session: AsyncSession,
    actor_ids: Sequence[int],
    user_tag_ids: Sequence[int],
    action: UserTagLinkAction,
) -> UserTagLinkResult:
    return await _apply_user_tags(session, _ACTOR_USER_TAG_LINK, actor_ids, user_tag_ids, action)


async def list_user_tag_marked_ids(
    session: AsyncSession,
    *,
    user_tag_id: int,
    entity_ids: Sequence[int],
    scope: UserTagScope,
) -> set[int]:
    """这批条目中挂载了该标签的 id; 供列表与详情一次查完 ``is_favorite``."""
    ids = unique_ids(entity_ids)
    if not ids:
        return set()
    spec = _METADATA_USER_TAG_LINK if scope == "metadata" else _ACTOR_USER_TAG_LINK
    stmt = select(spec.entity_col).where(
        col(spec.entity_col).in_(ids),
        col(spec.link.user_tag_id) == user_tag_id,
    )
    return {row for row in (await session.exec(stmt)).all() if row is not None}


async def _move_links_for_target_tag(
    session: AsyncSession,
    spec: _UserTagLinkSpec,
    target_tag_id: int,
    source_tag_ids: set[int],
) -> None:
    """源标签的挂载行并入 target 并按条目去重; 源行删除."""
    target_entities = set(
        (await session.exec(select(spec.entity_col).where(col(spec.link.user_tag_id) == target_tag_id))).all()
    )
    rows = (
        await session.exec(
            select(col(spec.entity_col), col(spec.link.user_tag_id)).where(
                col(spec.link.user_tag_id).in_(source_tag_ids)
            )
        )
    ).all()
    for entity_id, _tag_id in rows:
        if entity_id in target_entities:
            continue
        session.add(spec.build(entity_id, target_tag_id))
        target_entities.add(entity_id)
    if rows:
        await session.exec(sqla_delete(spec.link).where(col(spec.link.user_tag_id).in_(source_tag_ids)))
    await session.flush()


async def move_user_tag_links(
    session: AsyncSession,
    target_tag_id: int,
    source_tag_ids: set[int],
) -> None:
    """合并用户标签时迁移两张关联表的挂载行; 调用方须在删除源标签实体之前执行."""
    await _move_links_for_target_tag(session, _METADATA_USER_TAG_LINK, target_tag_id, source_tag_ids)
    await _move_links_for_target_tag(session, _ACTOR_USER_TAG_LINK, target_tag_id, source_tag_ids)


async def move_actor_user_tag_links(
    session: AsyncSession,
    target_actor_id: int,
    source_actor_ids: set[int],
) -> None:
    """合并演员时迁移标签挂载: 源演员的每个标签并入 target 并按标签去重, 源行删除.

    调用方须在删除源演员实体之前执行.
    """
    spec = _ACTOR_USER_TAG_LINK
    target_tag_ids = {
        row
        for row in (
            await session.exec(select(spec.link.user_tag_id).where(col(spec.entity_col) == target_actor_id))
        ).all()
        if row is not None
    }
    rows = (
        await session.exec(
            select(col(spec.link.user_tag_id), col(spec.entity_col)).where(col(spec.entity_col).in_(source_actor_ids))
        )
    ).all()
    for tag_id, _actor_id in rows:
        if tag_id in target_tag_ids:
            continue
        session.add(spec.build(target_actor_id, tag_id))
        target_tag_ids.add(tag_id)
    if rows:
        await session.exec(sqla_delete(spec.link).where(col(spec.entity_col).in_(source_actor_ids)))
    await session.flush()


async def _get_or_create_named[T: _NamedEntity](session: AsyncSession, model: type[T], name: str) -> T:
    existing = (await session.exec(select(model).where(model.name == name))).first()
    if existing is not None:
        return existing
    obj = model(name=name)
    session.add(obj)
    await session.flush()
    return obj


async def _named_entity_ids[T: _NamedEntity](
    session: AsyncSession, model: type[T], names: Iterable[str]
) -> dict[str, int]:
    """按名字批量取回实体 id; 不存在的名字不出现在结果里."""
    found: dict[str, int] = {}
    for chunk in chunks(sorted({name for name in names if name})):
        rows = (await session.exec(select(model.name, model.id).where(col(model.name).in_(chunk)))).all()
        found.update({str(name): int(entity_id) for name, entity_id in rows if entity_id is not None})
    return found


async def _ensure_named_entities[T: _NamedEntity](
    session: AsyncSession, model: type[T], names: Iterable[str]
) -> dict[str, int]:
    """按名字批量 get-or-create: 缺失的名字一次插入后回读, 不逐名往返."""
    wanted = {name for name in names if name}
    found = await _named_entity_ids(session, model, wanted)
    missing = sorted(wanted - found.keys())
    if not missing:
        return found
    session.add_all([model(name=name) for name in missing])
    await session.flush()
    found.update(await _named_entity_ids(session, model, missing))
    return found


async def _load_linked_facet_values(
    session: AsyncSession, spec: _LinkFacetSpec, link_ids: Sequence[int]
) -> list[tuple[int, FacetFieldValues]]:
    """受影响的影片真值六字段.

    只读治理需要的列: 逐部取 ``Metadata`` 会把 ``raw`` 等宽列一并读入, 万级关联时即成倍放大.
    同一影片可命中多个来源分块, 按影片 id 去重.
    """
    loaded: dict[int, FacetFieldValues] = {}
    for chunk in chunks(list(unique_ids(link_ids))):
        relevant = col(Metadata.id).in_(select(spec.link.metadata_id).where(col(spec.link_fk).in_(chunk)))
        list_rows = (
            await session.exec(
                select(col(Metadata.id), col(Metadata.actors), col(Metadata.directors), col(Metadata.tags)).where(
                    relevant
                )
            )
        ).all()
        scalars = (
            await session.exec(
                select(
                    col(Metadata.id),
                    col(Metadata.studio),
                    col(Metadata.publisher),
                    col(Metadata.series),
                ).where(relevant)
            )
        ).all()
        scalar_rows = {
            metadata_id: (studio, publisher, series)
            for metadata_id, studio, publisher, series in scalars
            if metadata_id is not None
        }
        for metadata_id, actors, directors, tags in list_rows:
            if metadata_id is None or metadata_id not in scalar_rows:
                continue
            studio, publisher, series = scalar_rows[metadata_id]
            loaded[metadata_id] = FacetFieldValues(
                actors=list(actors or []),
                directors=list(directors or []),
                tags=list(tags or []),
                studio=studio,
                publisher=publisher,
                series=series,
            )
    return list(loaded.items())


@lineage_entry("facet_rewrite")
async def _write_facet_values(
    session: AsyncSession,
    rows: Sequence[tuple[int, FacetFieldValues, FacetFieldValues]],
    now: datetime,
) -> None:
    """按变化列分组批量写回真值; 组内一条 executemany, 不逐行 flush."""
    groups: dict[tuple[str, ...], list[dict[str, object]]] = {}
    noted: dict[int, dict[str, Any]] = {}
    noted_before: dict[int, dict[str, Any]] = {}
    for metadata_id, before, after in rows:
        changed = tuple(
            (column, fetch) for kind, column, fetch in _FACET_COLUMNS if before.names(kind) != after.names(kind)
        )
        if not changed:
            continue
        noted[metadata_id] = {column: fetch(after) for column, fetch in changed}
        noted_before[metadata_id] = {column: fetch(before) for column, fetch in changed}
        groups.setdefault(tuple(column for column, _fetch in changed), []).append(
            {
                "b_metadata_id": metadata_id,
                "b_updated_at": now,
                **{f"b_{column}": fetch(after) for column, fetch in changed},
            }
        )
    await note_changes(session, noted, noted, noted_before)
    note_series(  # (fork, 系列门槛) 改写后的系列部数可能到 2 部: 提交前判断是否激活
        session, [after.series for _id, before, after in rows if after.series != before.series]
    )
    connection = await session.connection()
    for columns, params in groups.items():
        statement = (
            update(Metadata)
            .where(col(Metadata.id) == bindparam("b_metadata_id"))
            .values(
                {
                    **{column: bindparam(f"b_{column}") for column in columns},
                    "updated_at": bindparam("b_updated_at"),
                }
            )
        )
        await connection.execute(statement, params)


async def _actor_alias_owners(
    session: AsyncSession, names: Collection[str], exclude_ids: Collection[int] = ()
) -> dict[str, int]:
    """名字 -> 唯一拥有这条别名的演员 id (只读); 多个实体共用的别名、只在 ``exclude_ids`` 里的实体上的别名不在结果里."""
    owners: dict[str, set[int]] = {}
    excluded = set(exclude_ids)
    for chunk in chunks(sorted({name for name in names if name})):
        rows = (
            await session.exec(select(ActorAlias.name, ActorAlias.actor_id).where(col(ActorAlias.name).in_(chunk)))
        ).all()
        for name, actor_id in rows:
            if int(actor_id) not in excluded:
                owners.setdefault(str(name), set()).add(int(actor_id))
    return {name: next(iter(ids)) for name, ids in owners.items() if len(ids) == 1}


async def _actor_key_owners(
    session: AsyncSession, names: Collection[str], exclude_ids: Collection[int] = ()
) -> dict[str, int]:
    """名字 -> 展示名或别名的比对键与它相同的唯一演员 id (只读; 名字含汉字或假名才比, 与 ``resolve_actor_by_name`` 同一口径)."""
    excluded = set(exclude_ids)
    out: dict[str, int] = {}
    for name in names:
        key = compute_match_key(name) if has_han_or_kana(name) else ""
        if not key:
            continue
        ids = {int(i) for i in (await session.exec(select(Actor.id).where(Actor.match_key == key))).all() if i}
        ids |= {
            int(i) for i in (await session.exec(select(ActorAlias.actor_id).where(ActorAlias.match_key == key))).all()
        }
        ids -= excluded
        if len(ids) == 1:
            out[name] = next(iter(ids))
    return out


async def _link_entity_ids(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    names: Iterable[str],
    *,
    alias_names: Collection[str] = (),
    exclude_ids: Collection[int] = (),
) -> dict[str, int]:
    """关联行用的「名字 -> 实体 id」: 展示名精确命中, 找不到就新建 (``_ensure_named_entities``).

    唯一的例外由调用方显式给出: ``alias_names`` 里的演员名 (这部片采纳过的「另一个人」, 见 ``_adopted_link_names``)
    没有自己的展示名实体时, 挂到唯一拥有这条别名的实体上, 再不行挂到比对键唯一相同的实体上, 都没有才新建.
    这样不为采纳的写法建展示名实体 (建了会让别的片里这个别名都解析到新实体上, 展示名优先). 默认为空: 撤销合并
    (``restore_facet_values``)、规则改写之类的路径不传, 名字一律按展示名精确找或新建, 不会无声地挂到别人名下.
    ``exclude_ids`` 是这次要删掉的实体 (合并的源、删除的分类), 它们身上的别名与比对键不算.
    """
    wanted = {name for name in names if name}
    lookup = wanted & set(alias_names)
    if spec.entity is not Actor or not lookup:
        return await _ensure_named_entities(session, spec.entity, wanted)
    found = await _named_entity_ids(session, Actor, wanted)
    found.update(await _actor_alias_owners(session, lookup - found.keys(), exclude_ids))
    found.update(await _actor_key_owners(session, lookup - found.keys(), exclude_ids))
    if missing := wanted - found.keys():
        found.update(await _ensure_named_entities(session, Actor, missing))
    return found


def _costar_keys(name: str) -> set[str]:
    """名字的共演比对键: 原写法、规范名与括号别名 (``costar_pieces``), 与 ``costars._keys`` / ``conflict_rules.is_adopted`` 同一口径."""
    return {key for piece in costar_pieces(name) if (key := compute_match_key(piece))}


async def _approved_costar_keys_by_film(session: AsyncSession, metadata_ids: Collection[int]) -> dict[int, set[str]]:
    """影片 id -> 这部片里用户在共演待审里采纳的名字的比对键 (只读; 没有采纳的片不在结果里).

    只认用户的决定: ``reason`` 为 ``approved`` 的 ``ADOPTED`` (含采纳后来源已无的 ``SOURCE_GONE``);
    机器按规则补入的 ``ADOPTED`` (``reason`` 为空) 不算.
    """
    out: dict[int, set[str]] = {}
    for chunk in chunks(sorted(set(metadata_ids))):
        rows = await session.exec(
            select(col(CostarRecord.metadata_id), col(CostarRecord.name)).where(
                col(CostarRecord.metadata_id).in_(chunk),
                col(CostarRecord.status).in_([CostarStatus.ADOPTED, CostarStatus.SOURCE_GONE]),
                col(CostarRecord.reason) == APPROVED,
            )
        )
        for metadata_id, name in rows.all():
            if keys := _costar_keys(str(name)):
                out.setdefault(int(metadata_id), set()).update(keys)
    return out


async def _adopted_link_names(
    session: AsyncSession, spec: _LinkFacetSpec, rows: Sequence[tuple[int, Sequence[str]]]
) -> dict[int, set[str]]:
    """影片 id -> 真值里这部片采纳过的演员名 (可按别名挂到已有实体的名字, 传给 ``_link_entity_ids`` 的 ``alias_names``).

    只有演员有; 只看这部片自己的采纳记录, 别的片不受影响. 名字已有自己的展示名实体时照常精确命中, 用不到别名.
    """
    if spec.entity is not Actor or not rows:
        return {}
    keys_by_film = await _approved_costar_keys_by_film(session, [metadata_id for metadata_id, _ in rows])
    out: dict[int, set[str]] = {}
    for metadata_id, names in rows:
        keys = keys_by_film.get(metadata_id)
        if keys and (adopted := {name for name in names if name and _costar_keys(name) & keys}):
            out[metadata_id] = adopted
    return out


async def _legacy_only_unlinked(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    rows: Sequence[tuple[int, Sequence[str]]],
    adopted: Mapping[int, Collection[str]],
) -> dict[int, set[str]]:
    """影片 id -> 这部片里不该新建实体的演员名 (Q185): 库里没有同名展示名实体, 且只出现在旧 NFO 快照、网上来源的名单里没有
    (``legacy_only_names``). 这些名字留在 ``Metadata.actors`` 里, 不挂关联行; 有实体的名字、用户采纳过的名字不受影响.

    只在有名字缺实体时才读影片的 ``raw``; 演员名单被锁定的影片不适用 (名单是用户定的); 所有写关联行的路径 (刮削写入、合并、撤销、改名) 都经 ``_link_ids_by_film``, 口径一致.
    """
    if spec.entity is not Actor or not rows:
        return {}
    wanted = {name for _metadata_id, names in rows for name in names if name}
    missing = wanted - (await _named_entity_ids(session, Actor, wanted)).keys()
    if not missing:
        return {}
    films = sorted({metadata_id for metadata_id, names in rows if missing.intersection(names)})
    raws: dict[int, dict[str, Any]] = {}
    for chunk in chunks(films):
        for metadata_id, raw, locked in (
            await session.exec(
                select(col(Metadata.id), col(Metadata.raw), col(Metadata.locked_fields)).where(
                    col(Metadata.id).in_(chunk)
                )
            )
        ).all():
            # 演员名单被用户锁定 (手动写入 / 字段审核里人工选定): 名单是用户的决定, 名单里的人照常建实体.
            if metadata_id is not None and "actors" not in (locked or []):
                raws[int(metadata_id)] = dict(raw or {})
    out: dict[int, set[str]] = {}
    for metadata_id, names in rows:
        pending = [n for n in names if n in missing and n not in adopted.get(metadata_id, ())]
        if pending and (only := legacy_only_names(raws.get(metadata_id), pending)):
            out[metadata_id] = only
    return out


async def _link_ids_by_film(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    rows: Sequence[tuple[int, Sequence[str]]],
    *,
    alias_names: Mapping[int, Collection[str]] | None = None,
    exclude_ids: Collection[int] = (),
) -> dict[int, list[int]]:
    """影片 id -> 关联实体 (按真值顺序, 保序去重: 两个写法挂到同一个实体时只留一行, 主键是影片 + 实体).

    ``alias_names`` 按片给出可按别名挂的名字 (``_adopted_link_names``); 同一个名字在别的片里不在集合里时,
    那些片照旧按展示名精确找或新建. 省略 = 全部照旧.
    """
    allowed = alias_names or {}
    unlinked = await _legacy_only_unlinked(session, spec, rows, allowed)
    adopted_in = [name for metadata_id, names in rows for name in names if name in allowed.get(metadata_id, ())]
    plain_in = [
        name
        for metadata_id, names in rows
        for name in names
        if name not in allowed.get(metadata_id, ()) and name not in unlinked.get(metadata_id, ())
    ]
    by_alias = (
        await _link_entity_ids(session, spec, adopted_in, alias_names=adopted_in, exclude_ids=exclude_ids)
        if adopted_in
        else {}
    )
    plain = await _link_entity_ids(session, spec, plain_in) if plain_in else {}
    return {
        metadata_id: list(
            dict.fromkeys(
                (by_alias if name in allowed.get(metadata_id, ()) else plain)[name]
                for name in normalize_names(list(names))
                if name not in unlinked.get(metadata_id, ())
            )
        )
        for metadata_id, names in rows
    }


async def _rebuild_link_projections(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    rows: Sequence[tuple[int, list[str]]],
    *,
    alias_names: Mapping[int, Collection[str]] | None = None,
) -> None:
    """按最终真值整体重写某个 kind 的关联行: 一次删除、一次批量插入, position 取列表下标.

    ``alias_names`` 见 ``_link_ids_by_film``; 撤销合并 (``restore_facet_values``) 不传.
    """
    if not rows or spec.build is None:
        return
    films = [metadata_id for metadata_id, _names in rows] if spec.kind == FacetKind.ACTOR else []
    await note_cast_links(session, films, before=True)  # (fork, Q336)
    ids_by_film = await _link_ids_by_film(session, spec, rows, alias_names=alias_names)
    for chunk in chunks([metadata_id for metadata_id, _names in rows]):
        await session.exec(sqla_delete(spec.link).where(col(spec.link.metadata_id).in_(chunk)))
    session.add_all(
        spec.build(metadata_id, entity_id, position)
        for metadata_id in dict.fromkeys(metadata_id for metadata_id, _names in rows)
        for position, entity_id in enumerate(ids_by_film[metadata_id])
    )
    await session.flush()
    await note_cast_links(session, films, before=False)  # (fork, Q336)


async def _align_link_positions(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    rows: Sequence[tuple[int, list[str]]],
    *,
    alias_names: Mapping[int, Collection[str]] | None = None,
    exclude_ids: Collection[int] = (),
) -> None:
    """按最终真值校正合并后的关联行: 顺序与真值不符的行整体重写, 其余保持原行.

    批量 ``UPDATE OR IGNORE`` 只保证去重, 同一影片同时挂源与目标时保留下来的 position
    不一定是真值里的位置; 只重写这部分行. ``alias_names`` / ``exclude_ids`` 见 ``_link_ids_by_film``.
    """
    if not rows or spec.build is None or spec.link_position is None:
        return
    films = [metadata_id for metadata_id, _names in rows] if spec.kind == FacetKind.ACTOR else []
    await note_cast_links(session, films, before=True)  # (fork, Q336)
    desired = await _link_ids_by_film(session, spec, rows, alias_names=alias_names, exclude_ids=exclude_ids)
    actual: dict[int, list[tuple[int, int]]] = {}
    for chunk in chunks(list(desired)):
        stmt = select(col(spec.link.metadata_id), col(spec.link_fk), col(spec.link_position)).where(
            col(spec.link.metadata_id).in_(chunk)
        )
        for metadata_id, entity_id, position in (await session.exec(stmt)).all():
            actual.setdefault(int(metadata_id), []).append((int(position), int(entity_id)))
    # position 与真值列表下标逐项对应, 不只是 id 顺序相同.
    rewrite = [
        metadata_id
        for metadata_id, entity_ids in desired.items()
        if sorted(actual.get(metadata_id, [])) != list(enumerate(entity_ids))
    ]
    if not rewrite:
        await note_cast_links(session, films, before=False)  # (fork, Q336)
        return
    for chunk in chunks(rewrite):
        await session.exec(sqla_delete(spec.link).where(col(spec.link.metadata_id).in_(chunk)))
    session.add_all(
        spec.build(metadata_id, entity_id, position)
        for metadata_id in rewrite
        for position, entity_id in enumerate(desired[metadata_id])
    )
    await session.flush()
    await note_cast_links(session, films, before=False)  # (fork, Q336)


async def _ensure_scalar_entities(
    session: AsyncSession, rows: Sequence[tuple[int, FacetFieldValues, FacetFieldValues]], *, carry: bool = True
) -> None:
    """规则可能把标量分类改成还没建过的新名字; 标量投影没有关联行, 只需补实体.

    (fork) ``carry``: 系列被规则改派到另一个名字时, 新名继承旧名的激活时间; 撤销合并 (改回旧名) 不继承."""
    for kind, model in ((FacetKind.STUDIO, Studio), (FacetKind.PUBLISHER, Publisher), (FacetKind.SERIES, Series)):
        names = {after.names(kind)[0] for _metadata_id, _before, after in rows if after.names(kind)}
        if names:
            await _ensure_named_entities(session, model, names)
    if carry:
        await _carry_series_activation(
            session, {(b.series, a.series) for _id, b, a in rows if b.series and a.series and b.series != a.series}
        )


async def _carry_series_activation(session: AsyncSession, moves: Collection[tuple[str, str]]) -> None:
    """(fork, 系列门槛) 规则把影片的系列从旧名改派到新名 (``moves``: 旧名, 新名): 新名继承激活时间."""
    names = sorted({name for move in moves for name in move})
    found: dict[str, Series] = {}
    for chunk in chunks(names):
        found.update({s.name: s for s in (await session.exec(select(Series).where(col(Series.name).in_(chunk)))).all()})
    for old, new in sorted(moves):
        if old in found and new in found:
            carry_activation(session, found[new], [found[old]])


def _is_in_place_rename(
    before: FacetFieldValues,
    after: FacetFieldValues,
    kind: FacetKind,
    old_name: str,
    new_name: str,
    kind_rules: Mapping[str, RuleEntry],
) -> bool:
    """本 kind 是否为原位改名: 只有 ``old_name`` 换成 ``new_name``, 其余字段与顺序都不变.

    还要求新名经规则解析后仍是它自己: 新名已被 alias 指向别的实体时, 真值里留下的名字
    对应另一个实体, 投影必须重建. 满足条件时关联行的实体 id 与 position 都不变
    (旧名与新名指向同一实体), 只需改写真值列.
    """
    if not before.same_except(kind, after):
        return False
    if resolve_name(new_name, kind_rules) != new_name:
        return False
    old_names = before.names(kind)
    new_names = after.names(kind)
    if len(old_names) != len(new_names) or new_names.count(new_name) != old_names.count(old_name):
        return False
    if new_name in old_names:
        # 列表里本就有目标名: 该位置原本指向另一个实体, 改名后要合并, 投影必须重建.
        return False
    return all(
        before_name == after_name or (before_name == old_name and after_name == new_name)
        for before_name, after_name in zip(old_names, new_names, strict=True)
    )


async def load_all_rules(session: AsyncSession) -> RulesByKind:
    """全表读取治理规则; 返回值只读.

    只有批量治理 (改名 / 合并 / 删除) 用它: 它们要按任意旧名反查入边, 候选名无法预先枚举.
    刮削取值走 ``load_rules_for_names`` (只查候选名); 条目写入仍读全表, 那里要判解析后的展示名, 候选名无法预先枚举.
    """
    return await rules_cache.cached_rules(session, _read_all_rules)  # (fork) 规则没变时不重读


async def _read_all_rules(session: AsyncSession) -> RulesByKind:
    out = empty_rules_by_kind()
    stored: list[tuple[FacetKind, str, FacetRuleAction, str | None]] = []
    brand_ids: dict[tuple[FacetKind, str], tuple[list[int], bool]] = {}
    stmt = select(  # (fork) 只取要用的列, 不建 ORM 对象
        col(FacetRule.kind),
        col(FacetRule.source_name),
        col(FacetRule.action),
        col(FacetRule.target_name),
    ).add_columns(
        col(FacetRule.origin),
        col(FacetRule.evidence),
    )
    for kind, source_name, action, target_name, origin, evidence in (await session.exec(cast("Any", stmt))).all():
        stored.append((kind, source_name, action, target_name))
        if ids := _brand_ids_of(origin, kind, evidence):
            brand_ids[kind, source_name] = ids, bool((evidence or {}).get("ids_only"))
    # 目标行的 action 从同一份结果里取, 与定向读取的外连接一致: 两条路径产出同一份 RuleEntry.
    action_of = {(kind, name): action for kind, name, action, _ in stored}
    rows: list[RuleRow] = [
        (kind, name, action, target, action_of.get((kind, target)) if target else None)
        for kind, name, action, target in stored
    ]
    for kind, rules in rules_from_rows(rows).items():
        out[kind].update(rules)
    for (kind, name), (ids, ids_only) in brand_ids.items():
        _attach_brand_ids(out, kind, name, ids, ids_only)
    return out


def _brand_ids_of(origin: FacetRuleOrigin, kind: FacetKind, evidence: dict[str, Any] | None) -> list[int]:
    """名字级自动规则的依据里记的 r18dev 牌子编号 (只有片商 / 发行商的自动规则有)."""
    if origin != FacetRuleOrigin.R18DEV or kind not in BRAND_ID_KEYS:
        return []
    ids = (evidence or {}).get("ids")
    return [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else []


def _attach_brand_ids(
    out: dict[FacetKind, dict[str, RuleEntry]], kind: FacetKind, name: str, ids: list[int], ids_only: bool
) -> None:
    """牌子编号挂到规则条目上 (刮削写库套用前核对牌子用)."""
    entry = out.get(kind, {}).get(name)
    if entry is None or entry.action != FacetRuleAction.ALIAS or not ids:
        return
    out[kind][name] = replace(entry, brand_ids=tuple(ids), ids_only=ids_only)


async def load_rules_for_names(session: AsyncSession, names: Mapping[FacetKind, Collection[str]]) -> RulesByKind:
    """按候选名定向读取治理数据; 单跳在同一次查询内判完.

    每次探测走 ``(kind, source_name)`` 唯一索引, 因此代价随候选名个数线性增长、随规则表规模对数增长, 不做全表扫.
    外连接把 alias 目标的 action 一并取回, 目标被 block 的别名在结果里直接收敛为 block.
    候选名总数超过一条语句的绑定上限时才分批.
    """
    out = empty_rules_by_kind()
    pairs = [(kind, name) for kind, found in names.items() for name in sorted(set(found))]
    target = aliased(FacetRule)
    for batch in chunks(pairs):
        # 命中行连同 alias 目标行的 action 一起取回; 目标行不存在时该列为 None.
        stmt = (
            select(FacetRule, col(target.action).label("target_action"))
            .outerjoin(
                target,
                and_(col(target.kind) == col(FacetRule.kind), col(target.source_name) == col(FacetRule.target_name)),
            )
            .where(tuple_(col(FacetRule.kind), col(FacetRule.source_name)).in_([(k, n) for k, n in batch]))
        )
        hits = (await session.exec(stmt)).all()
        rows: list[RuleRow] = [
            (rule.kind, rule.source_name, rule.action, rule.target_name, target_action) for rule, target_action in hits
        ]
        for row_kind, rules in rules_from_rows(rows).items():
            out[row_kind].update(rules)
        for rule, _target_action in hits:
            if ids := _brand_ids_of(rule.origin, rule.kind, rule.evidence):
                ids_only = bool((rule.evidence or {}).get("ids_only"))
                _attach_brand_ids(out, rule.kind, rule.source_name, ids, ids_only)
    return await add_manual_key_rules(session, out, names)  # (fork) 手动规则按比对键也认 (db/repos/manual_rules.py)


async def _existing_entity_name(
    session: AsyncSession,
    entity: type[Studio] | type[Publisher] | type[Series] | type[Tag],
    count_of: Callable[[int, str], Any],
    value: str,
    rules: Mapping[str, RuleEntry],
    *,
    keep: Callable[[str], bool] | None = None,
    prefer: Callable[[str], bool] | None = None,
    only: Callable[[str], bool] | None = None,
) -> str:
    """``_existing_entity_lookup`` 只要名字的版本."""
    return (
        await _existing_entity_lookup(session, entity, count_of, value, rules, keep=keep, prefer=prefer, only=only)
    )[0]


async def _existing_entity_lookup(
    session: AsyncSession,
    entity: type[Studio] | type[Publisher] | type[Series] | type[Tag],
    count_of: Callable[[int, str], Any],
    value: str,
    rules: Mapping[str, RuleEntry],
    *,
    keep: Callable[[str], bool] | None = None,
    prefer: Callable[[str], bool] | None = None,
    only: Callable[[str], bool] | None = None,
) -> tuple[str, bool]:
    """库里没有同名实体、但有比对键相同的实体时, 改用那个实体的名字 (再套一次规则).

    同键有多个实体时取关联影片最多的, 打平取 id 最小; 解析后被剔除时保留原值.
    ``keep`` 判为真的写法不归并 (VR 标签只认固定写法); 同键候选里有 ``prefer`` 的写法时只在它们里挑.
    ``only`` 非空时候选只认它判为真的写法 (挑完 ``prefer`` 之后再筛), 一个都没有就保留原值.

    返回 ``(名字, 是否有同名或同键的实体)``: 第二项为假说明库里没有这个写法的任何落点, 调用方可以再按别的办法找.
    """
    if keep is not None and keep(value):
        return value, True
    if (await session.exec(select(entity.id).where(entity.name == value).limit(1))).first() is not None:
        return value, True
    rows = (
        await session.exec(select(entity.id, entity.name).where(entity.match_key == compute_match_key(value)))
    ).all()
    if prefer is not None and any(prefer(name) for _id, name in rows):
        rows = [row for row in rows if prefer(row[1])]
    if only is not None:
        rows = [row for row in rows if only(row[1])]
    rows = [row for row in rows if not same_only_by_phrase(value, row[1])]  # (fork) 「仲介」不归到「中介」
    if not rows:
        return value, False
    if len(rows) == 1:
        chosen = rows[0][1]
    else:
        counted = [
            (-(await session.exec(count_of(entity_id, name))).one(), entity_id, name)
            for entity_id, name in rows
            if entity_id is not None
        ]
        chosen = min(counted)[2]
    resolved = resolve_name(chosen, rules)
    return (value if resolved is None else resolved), True


_R18DEV_NAME_KINDS = frozenset({FacetKind.STUDIO, FacetKind.PUBLISHER})
"""「同步片商 / 厂牌名」写自动规则的分类."""


async def _name_by_auto_rule_key(
    session: AsyncSession,
    kind: FacetKind,
    entity: type[Studio] | type[Publisher] | type[Series] | type[Tag],
    value: str,
    rules: Mapping[str, RuleEntry],
    *,
    skip_keys: Collection[tuple[FacetKind, str]] = (),
) -> str:
    """精确规则与实体表 (同名、同键) 都没命中的片商 / 发行商写法 (调用方已确认库里没有同名、同键实体):
    按比对键找 origin=r18dev 规则的来源名, 唯一命中才用它的目标.

    日文实体被「同步片商 / 厂牌名」改成显示名之后, 同键的其他写法 (只差全半角、标点) 在实体表里没有落点,
    这里让它们落到同一个显示名, 不多造一种写法.
    """
    key = compute_match_key(value)
    if (kind, key) in skip_keys:  # 刮削核对牌子时已丢掉的规则 (r18dev 说这部片属于别的牌子): 按键也不归过去
        return value
    targets = {
        target
        for target in (
            await session.exec(
                select(FacetRule.target_name).where(
                    col(FacetRule.kind) == kind,
                    col(FacetRule.origin) == FacetRuleOrigin.R18DEV,
                    col(FacetRule.source_key) == key,
                )
            )
        ).all()
        if target
    }
    if len(targets) != 1:
        return value
    resolved = resolve_name(next(iter(targets)), rules)
    return value if resolved is None else resolved


def _is_target_glyph(name: str, *, target: Language) -> bool:
    return is_target_glyph(name, target)


async def align_facets_to_existing(
    session: AsyncSession,
    meta: Metadata,
    rules_by_kind: RulesByKind,
    *,
    tag_glyph_target: Language | None = None,
    skip_keys: Collection[tuple[FacetKind, str]] = (),
) -> None:
    """片商 / 发行商 / 系列 / 标签按比对键归到库里已有的实体名, 避免写出只差全半角、空白、标点的重名实体.

    只在自动写入 (刮削) 时调用. 标签逐个归并后去重保序; 属于 ``VR_TAGS`` 的写法保持原样, 同键候选里有 VR 写法时只归到它.
    ``tag_glyph_target`` 非空 (开了标签翻译且目标是中文) 时, 标签只归到已是该目标字形的同键实体: 比对键会把繁体转简体,
    日文字形的旧实体不能把新写入的中文标签改回日文字形; 没有这样的实体就保留新值.
    """
    for kind, spec in SCALAR_FACETS.items():
        value = facet_field_values(meta).names(kind)
        if not value:
            continue

        def scalar_count(_entity_id: int, name: str, column: Any = spec.meta_col) -> Any:
            return select(count()).where(column == name)

        aligned, has_entity = await _existing_entity_lookup(
            session, spec.entity, scalar_count, value[0], rules_by_kind.get(kind, {})
        )
        if aligned == value[0] and not has_entity and kind in _R18DEV_NAME_KINDS:
            aligned = await _name_by_auto_rule_key(
                session, kind, spec.entity, value[0], rules_by_kind.get(kind, {}), skip_keys=skip_keys
            )
        if kind == FacetKind.SERIES:  # (fork) 同名但是别家片商的系列分开存
            separate = await namesake_series(session, meta, aligned)
            if separate != aligned:
                aligned = resolve_name(separate, rules_by_kind.get(kind, {})) or aligned
        if aligned != value[0]:
            write_facet_field_values(meta, facet_field_values(meta).with_names(kind, [aligned]))
    await align_directors_to_existing(session, meta, rules_by_kind.get(FacetKind.DIRECTOR, {}))  # (fork)
    tags = facet_field_values(meta).names(FacetKind.TAG)
    if not tags:
        return

    def tag_count(entity_id: int, _name: str) -> Any:
        return select(count()).select_from(MetadataTag).where(col(MetadataTag.tag_id) == entity_id)

    aligned_tags = [
        await _existing_entity_name(
            session,
            Tag,
            tag_count,
            tag,
            rules_by_kind.get(FacetKind.TAG, {}),
            keep=is_vr_tag,
            prefer=is_vr_tag,
            only=None if tag_glyph_target is None else partial(_is_target_glyph, target=tag_glyph_target),
        )
        for tag in tags
    ]
    aligned_tags = list(dict.fromkeys(aligned_tags))
    if aligned_tags != tags:
        write_facet_field_values(meta, facet_field_values(meta).with_names(FacetKind.TAG, aligned_tags))


async def apply_facet_rules_to_metadata(
    session: AsyncSession,
    meta: Metadata,
    rules_by_kind: RulesByKind,
    *,
    align_keys: bool = False,
    tag_glyph_target: Language | None = None,
    film_rules: bool = True,
    split_makers: bool = False,  # (fork)
    written: Collection[str] = (),  # (fork) 本次手动 / 点名写入的字段: 照常套规则, 不按用户锁挡
) -> None:
    """就地执行治理规则并落在当前事务; 规则表由调用方一次读好后复用. ``film_rules`` 为假 (手动写入) 时不套逐片结论.

    ``align_keys`` 只在自动写入 (刮削) 打开: 规则之后, 标量分类与标签再按比对键归到库里已有的同键实体;
    须在投影重建之前, 投影按最终真值建实体. 手动写入保留用户写的值. ``tag_glyph_target`` 见 ``align_facets_to_existing``.
    """
    await apply_facet_rules_in_memory(
        session,
        meta,
        rules_by_kind,
        align_keys=align_keys,
        tag_glyph_target=tag_glyph_target,
        film_rules=film_rules,
        split_makers=split_makers,
        written=written,
    )
    session.add(meta)
    await session.flush()


async def apply_facet_rules_in_memory(
    session: AsyncSession,
    meta: Metadata,
    rules_by_kind: RulesByKind,
    *,
    align_keys: bool = False,
    tag_glyph_target: Language | None = None,
    film_rules: bool = True,
    split_makers: bool = False,  # (fork)
    written: Collection[str] = (),  # (fork) 见 ``apply_facet_rules_to_metadata``
) -> None:
    """``apply_facet_rules_to_metadata`` 的计算部分: 只读库、只改传进来的 ``meta`` 对象 (不 add、不 flush). 离线重算用它在不写库的前提下预演写库时的名字规整."""
    # (fork) 用户锁住的字段原样放回 (A-18)
    locked = (await user_locked_facets(session, [meta.id])).get(meta.id, set()) if meta.id is not None else set()
    held = {name: getattr(meta, name) for name in locked.difference(written)}
    # 名字级自动规则套用前核对牌子: r18dev 快照 (这次刮削本来就读了那一行) 说这部片属于别的牌子时, 这条规则不套用, 保留原名.
    sources = meta.field_sources or {}
    r18_ids = {
        kind: found
        for kind, found in r18_ids_from_snapshots(meta.raw or {}).items()
        if str(sources.get(str(kind), "")).split(":", 1)[0] not in PRIMARY_NAME_SITES  # 取值站是 dmm / r18dev 的照常套
    }
    rules_by_kind, dropped = drop_foreign_brand_rules(rules_by_kind, r18_ids)
    current_names = facet_field_values(meta)
    rules_by_kind = await add_manual_key_rules(  # (fork) 手动规则按比对键也认 (db/repos/manual_rules.py)
        session, rules_by_kind, {kind: current_names.names(kind) for kind in KEY_MATCH_KINDS}
    )
    for dropped_kind, source, target in dropped:
        if getattr(meta, str(dropped_kind), None) == source:
            logger.info(
                "facet rule skipped: r18dev puts this film under another brand",
                number=meta.number,
                kind=str(dropped_kind),
                source=source,
                target=target,
            )
    if film_rules:
        await apply_film_name_rules(session, meta)
    before_rules = {"studio": meta.studio, "publisher": meta.publisher}  # (fork)
    apply_metadata_facet_fields(meta, rules_by_kind)
    if (
        split_makers
    ):  # (fork) 只在刮削写入时, 规则目标是 DMM 复合写法的再拆一次; 手动写入 / 字段审核不动 (见 db/maker_lexicon.py)
        await split_composite_makers(session, meta, rules_by_kind, before_rules)
    if align_keys:
        skip_keys = {(dropped_kind, compute_match_key(source)) for dropped_kind, source, _target in dropped}
        await align_facets_to_existing(
            session, meta, rules_by_kind, tag_glyph_target=tag_glyph_target, skip_keys=skip_keys
        )
    for name, value in held.items():  # (fork)
        value = _without_blocked(value, rules_by_kind.get(_LOCKED_KIND[name], {}))  # 剔除规则不是统一写法, 照常生效
        if getattr(meta, name) != value:
            setattr(meta, name, value)


def _without_blocked(value: Any, rules: RulesBySource) -> Any:
    """(fork) 只去掉规则剔除的名字, 别的写法原样."""
    if isinstance(value, list):
        return [name for name in value if resolve_name(name, rules) is not None]
    return None if value and resolve_name(value, rules) is None else value


async def apply_film_name_rules(session: AsyncSession, meta: Metadata) -> None:
    """逐片结论 (``facet_film_rules``: 影片 + 字段 + 来源名 → 显示名) 套用到这部片的片商 / 发行商. 只管这一部片的这个来源名, 不影响同名的别的片."""
    if meta.id is None:
        return
    rows = (
        await session.exec(
            select(FacetFilmRule).where(
                col(FacetFilmRule.metadata_id) == meta.id,
                col(FacetFilmRule.kind).in_([FacetKind.STUDIO, FacetKind.PUBLISHER]),
            )
        )
    ).all()
    for row in rows:
        field = str(row.kind)
        value = getattr(meta, field, None)
        if value and value != row.target_name and (value == row.source_name):
            setattr(meta, field, row.target_name)


async def _get_facet_rule(session: AsyncSession, kind: FacetKind, source_name: str) -> FacetRule | None:
    return (
        await session.exec(
            select(FacetRule).where(col(FacetRule.kind) == kind, col(FacetRule.source_name) == source_name)
        )
    ).first()


def _rule_origin(rule: FacetRule | None) -> dict[str, Any]:
    """(fork) 记进 ``RuleChange`` 的改前出处, 撤销时原样放回."""
    if rule is None:
        return {}
    return {"before_origin": rule.origin, "before_evidence": rule.evidence, "before_source_key": rule.source_key}


def _restore_origin(rule: FacetRule, change: RuleChange) -> bool:
    """(fork) 合并把自动规则改成了手动时放回原来的出处与依据; 出处没变的 (只改指) 不动, 依据可能已被自动同步更新.
    旧记录没记出处. 返回改没改."""
    if change.before_origin is None or change.before_origin == rule.origin:
        return False
    rule.origin = change.before_origin
    rule.evidence, rule.source_key = change.before_evidence, change.before_source_key
    return True


async def _set_facet_rule(
    session: AsyncSession,
    kind: FacetKind,
    source_name: str,
    action: FacetRuleAction,
    target_name: str | None,
    journal: list[RuleChange] | None = None,
) -> FacetRule:
    """规则行唯一写入点. actor 不允许 alias 规则, 由 ActorAlias 承担. ``journal`` 非空时记下这次变化."""
    if kind == FacetKind.ACTOR and action == FacetRuleAction.ALIAS:
        raise ValueError("演员别名规则已由 actor_aliases 表取代")
    existing = await _get_facet_rule(session, kind, source_name)
    now = _utcnow()
    if journal is not None:
        journal.append(
            RuleChange(
                source_name=source_name,
                before_action=existing.action if existing else None,
                before_target=existing.target_name if existing else None,
                **_rule_origin(existing),
                after_action=action,
                after_target=target_name,
            )
        )
    if existing is None:
        rule = FacetRule(
            kind=kind,
            source_name=source_name,
            action=action,
            target_name=target_name,
            created_at=now,
            updated_at=now,
        )
        session.add(rule)
        await session.flush()
        return rule
    if (existing.action, existing.target_name) != (action, target_name):
        # 人改了自动规则的去向: 这条从此是手动规则, 自动重算不再动它.
        existing.origin = FacetRuleOrigin.MANUAL
        existing.evidence = None
        existing.source_key = None
    existing.action = action
    existing.target_name = target_name
    existing.updated_at = now
    session.add(existing)
    await session.flush()
    return existing


async def _upsert_alias(
    session: AsyncSession, kind: FacetKind, source: str, target: str, journal: list[RuleChange] | None = None
) -> None:
    """写入单跳 alias 并压缩入边; 目标已被 block 时改为 block source. 禁止 actor kind.

    ``journal`` 非空时按顺序记下所有被写、被改写 (入边压缩) 或被删的规则, 撤销合并时倒着还原.
    """
    if kind == FacetKind.ACTOR:
        raise ValueError("演员别名规则已由 actor_aliases 表取代")
    if kind not in SCRAPE_FACET_KINDS:
        raise ValueError(f"facet kind {kind} 不支持别名规则")
    if source == target:
        raise ValueError("别名源与目标不能相同")

    target_rule = await _get_facet_rule(session, kind, target)
    if target_rule is not None and target_rule.action == FacetRuleAction.BLOCK:
        await _upsert_block(session, kind, source, journal)
        return

    final_target = target
    if target_rule is not None and target_rule.action == FacetRuleAction.ALIAS:
        if target_rule.target_name is None:
            await _upsert_block(session, kind, source, journal)
            return
        final_target = target_rule.target_name

    if source == final_target:
        existing = await _get_facet_rule(session, kind, source)
        if existing is not None:
            if journal is not None:
                journal.append(
                    RuleChange(
                        source_name=source,
                        before_action=existing.action,
                        before_target=existing.target_name,
                        **_rule_origin(existing),
                    )
                )
            await session.delete(existing)
            await session.flush()
        # (fork) 指向 source 的别的规则 (如 r18dev 的「来源名 → 品牌/上级」) 并进 target 后改指 target (journal 记下, 撤销合并时还原).
        if parse_composite(source) is not None:  # 只有复合名 (片商 / 发行商) 并入拆好的名字时改指; 其它分类保持原样
            for rule in (
                await session.exec(
                    select(FacetRule).where(
                        col(FacetRule.kind) == kind,
                        col(FacetRule.action) == FacetRuleAction.ALIAS,
                        col(FacetRule.target_name) == source,
                        col(FacetRule.source_name) != target,
                    )
                )
            ).all():
                if journal is not None:
                    journal.append(
                        RuleChange(
                            source_name=rule.source_name,
                            before_action=rule.action,
                            before_target=rule.target_name,
                            **_rule_origin(rule),
                            after_action=FacetRuleAction.ALIAS,
                            after_target=target,
                        )
                    )
                rule.target_name = target
                rule.updated_at = _utcnow()
                session.add(rule)
        await session.flush()
        return

    await _set_facet_rule(session, kind, source, FacetRuleAction.ALIAS, final_target, journal)

    inbound = list(
        (
            await session.exec(
                select(FacetRule).where(
                    col(FacetRule.kind) == kind,
                    col(FacetRule.action) == FacetRuleAction.ALIAS,
                    col(FacetRule.target_name) == source,
                )
            )
        ).all()
    )
    for rule in inbound:
        if journal is not None:
            journal.append(
                RuleChange(
                    source_name=rule.source_name,
                    before_action=rule.action,
                    before_target=rule.target_name,
                    **_rule_origin(rule),
                    after_action=None if rule.source_name == final_target else FacetRuleAction.ALIAS,
                    after_target=None if rule.source_name == final_target else final_target,
                )
            )
        if rule.source_name == final_target:
            await session.delete(rule)
        else:
            rule.target_name = final_target
            rule.updated_at = _utcnow()
            session.add(rule)
    await session.flush()


async def _upsert_block(
    session: AsyncSession, kind: FacetKind, name: str, journal: list[RuleChange] | None = None
) -> set[str]:
    """写 block 并将指向 name 的 alias 压成 block; 返回全部变为 block 的名字.

    入边别名随之失效, 调用方必须把这些名字一并从真值剔除, 否则规则与真值不一致.
    """
    if kind not in SCRAPE_FACET_KINDS:
        raise ValueError(f"facet kind {kind} 不支持剔除规则")
    blocked: set[str] = {name}
    await _set_facet_rule(session, kind, name, FacetRuleAction.BLOCK, None, journal)

    inbound = list(
        (
            await session.exec(
                select(FacetRule).where(
                    col(FacetRule.kind) == kind,
                    col(FacetRule.action) == FacetRuleAction.ALIAS,
                    col(FacetRule.target_name) == name,
                )
            )
        ).all()
    )
    for rule in inbound:
        blocked.add(rule.source_name)
        if journal is not None:
            journal.append(
                RuleChange(
                    source_name=rule.source_name,
                    before_action=rule.action,
                    before_target=rule.target_name,
                    **_rule_origin(rule),
                    after_action=FacetRuleAction.BLOCK,
                )
            )
        rule.action = FacetRuleAction.BLOCK
        rule.target_name = None
        rule.origin = FacetRuleOrigin.MANUAL  # 自动规则被人的剔除连带压成 block: 从此是手动的结果
        rule.evidence = None
        rule.source_key = None
        rule.updated_at = _utcnow()
        session.add(rule)
    await session.flush()
    return blocked


async def _strip_names_from_link_metadata(session: AsyncSession, spec: _LinkFacetSpec, names: set[str]) -> None:
    """从真值剔除名字并删除对应关联行; 不逐部影片重建投影.

    剔除只会让名字从列表里消失, 剩余名字的相对顺序不变: 关联行按实体整体删除,
    真值按变化列批量写回, 代价与命中的影片数无关.
    """
    if not names or spec.get_names is None or spec.build is None:
        return
    entity_ids = list((await _named_entity_ids(session, spec.entity, names)).values())
    if not entity_ids:
        return
    loaded = await _load_linked_facet_values(session, spec, entity_ids)
    rewrites = [
        (metadata_id, before, before.with_names(spec.kind, [n for n in before.names(spec.kind) if n not in names]))
        for metadata_id, before in loaded
    ]
    films = [metadata_id for metadata_id, _before in loaded] if spec.kind == FacetKind.ACTOR else []
    async with lineage_write("facet_rewrite"):  # (fork, Q336) 删演员分类: 原因不是改名; 范围到关联行改完为止
        if spec.kind == FacetKind.ACTOR:
            note = {"reason": "facet_delete", "refs": {"removed_names": sorted(names)}}
            await annotate_cast_films(session, {metadata_id: note for metadata_id, _b, _a in rewrites})
            await note_cast_links(session, films, before=True)
        await _write_facet_values(session, rewrites, _utcnow())
        await session.exec(sqla_delete(spec.link).where(col(spec.link_fk).in_(entity_ids)))
        await session.flush()
        # 关联行已删, 剩下的 position 出现空位; 按最终真值下标补齐, 与其它写入路径保持同一形态.
        # 只有这部片采纳过的名字可按别名挂 (要删的实体不算); 其余照旧按展示名精确找或新建.
        rows = [(metadata_id, after.names(spec.kind)) for metadata_id, _before, after in rewrites]
        await _align_link_positions(
            session, spec, rows, alias_names=await _adopted_link_names(session, spec, rows), exclude_ids=entity_ids
        )
        await note_cast_links(session, films, before=False)


@lineage_entry("facet_delete", decided_by="user")
async def _strip_names_from_scalar_metadata(session: AsyncSession, kind: FacetKind, names: set[str]) -> None:
    if not names:
        return
    now = _utcnow()
    await note_scalar_rewrite(session, _SCALAR_COLUMN[kind], names, None)
    if kind == FacetKind.STUDIO:
        await session.exec(
            update(Metadata).where(col(Metadata.studio).in_(list(names))).values(studio=None, updated_at=now)
        )
    elif kind == FacetKind.PUBLISHER:
        await session.exec(
            update(Metadata).where(col(Metadata.publisher).in_(list(names))).values(publisher=None, updated_at=now)
        )
    elif kind == FacetKind.SERIES:
        await session.exec(
            update(Metadata).where(col(Metadata.series).in_(list(names))).values(series=None, updated_at=now)
        )
    else:
        raise ValueError(f"not a scalar facet kind: {kind}")
    await session.flush()


async def _actor_delete_block_names(session: AsyncSession, actor: Actor, batch_ids: set[int]) -> set[str]:
    """删除演员时写入剔除规则的名字: 展示名 + 未被其它演员引用的别名行.

    共享别名 (其它演员的别名行 / 展示名也在用) 不剔除, 避免误伤仍有效的身份;
    实体删除后其独有名行随级联消失, 不剔除则重刮会把名字复活为新实体.

    ``batch_ids`` 是同批一起删除的演员: 它们此刻仍在库中, 但随后全部消失, 因此共享别名的
    判定必须把它们排除在「其它演员」之外, 否则同批演员共用的别名无人写入剔除规则.
    """
    assert actor.id is not None
    blocked: set[str] = {actor.name}
    alias_names = set((await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor.id))).all())
    if not alias_names:
        return blocked
    survivors = col(Actor.id).not_in(batch_ids)
    other_display = set(
        (await session.exec(select(Actor.name).where(col(Actor.name).in_(alias_names), survivors))).all()
    )
    other_rows = set(
        (
            await session.exec(
                select(ActorAlias.name).where(
                    col(ActorAlias.name).in_(alias_names), col(ActorAlias.actor_id).not_in(batch_ids)
                )
            )
        ).all()
    )
    for name in alias_names - other_display - other_rows:
        blocked.add(name)
    return blocked


async def _capture_rules(recorder: Recorder | None, names: Iterable[str]) -> None:
    """(fork) 写剔除规则之前, 把会被改到的规则行记进撤销记录."""
    if recorder is not None:
        for column in ("source_name", "target_name"):
            await recorder.capture_rows("facet_rules", column, names)


async def delete_link_facets(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    facet_ids: Sequence[int],
    *,
    add_rule: bool = False,
    recorder: Recorder | None = None,
    removed_names: dict[str, set[int]] | None = None,  # (fork)
) -> tuple[list[int], set[int]]:
    """批量删除链接型分类; 返回 (实际删除的 id, 请求中不存在的 id 集合).

    一次 ``IN`` 取回实体, 真值剔除按名字合并为一次重写: 逐条删除会把同一部影片反复读入写回.
    提交由调用方负责.
    """
    wanted = unique_ids(facet_ids)
    if not wanted:
        return [], set()
    entities = list((await session.exec(select(spec.entity).where(col(spec.entity.id).in_(wanted)))).all())
    removed = [int(entity.id) for entity in entities if entity.id is not None]
    missing = set(wanted) - set(removed)
    if not removed:
        return [], missing

    if spec.kind in SCRAPE_FACET_KINDS:
        blocked: set[str] = set()
        for entity in entities:
            if spec.kind == FacetKind.ACTOR:
                assert isinstance(entity, Actor)
                blocked |= await _actor_delete_block_names(session, entity, set(removed))
            else:
                blocked.add(entity.name)
        if add_rule:
            await _capture_rules(recorder, blocked)  # (fork)
            # 返回值含被压成 block 的入边别名, 一并剔除 (见 _upsert_block).
            for name in list(blocked):
                blocked |= await _upsert_block(session, spec.kind, name)
        if recorder is not None:  # (fork) 要改写的影片与它们的关联行
            named = list((await _named_entity_ids(session, spec.entity, blocked)).values())
            if named:
                linked = await _load_linked_facet_values(session, spec, named)
                films = [metadata_id for metadata_id, _ in linked]
                if removed_names is not None:
                    for film, values in linked:
                        listed = getattr(values, f"{spec.kind.value}s")
                        for name in blocked.intersection(listed):
                            removed_names.setdefault(name, set()).add(film)
                await recorder.capture_rows("metadata", "id", films)
                await recorder.capture_rows(str(spec.link.__tablename__), "metadata_id", films)
        await _strip_names_from_link_metadata(session, spec, blocked)
    await session.exec(sqla_delete(spec.link).where(col(spec.link_fk).in_(removed)))
    if spec.kind == FacetKind.ACTOR:
        # 显式删除别名行与用户标签挂载, 不依赖 FK pragma.
        await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id).in_(removed)))
        await session.exec(
            sqla_delete(ActorPerformerFlag).where(col(ActorPerformerFlag.actor_id).in_(removed))
        )  # (fork)
        await session.exec(sqla_delete(ActorUserTag).where(col(ActorUserTag.actor_id).in_(removed)))
    for entity in entities:
        record_entity(entity)  # (fork)
        await session.delete(entity)
    return removed, missing


async def delete_scalar_facets(
    session: AsyncSession,
    spec: _ScalarFacetSpec,
    facet_ids: Sequence[int],
    *,
    add_rule: bool = False,
    recorder: Recorder | None = None,
    removed_names: dict[str, set[int]] | None = None,  # (fork)
) -> tuple[list[int], set[int]]:
    """批量删除标量型分类; 一次 ``IN`` 取回实体, 真值按标量列整体清空. 提交由调用方负责."""
    wanted = unique_ids(facet_ids)
    if not wanted:
        return [], set()
    entities = list((await session.exec(select(spec.entity).where(col(spec.entity.id).in_(wanted)))).all())
    removed = [int(entity.id) for entity in entities if entity.id is not None]
    missing = set(wanted) - set(removed)
    if not removed:
        return [], missing

    # 剥离集合含 _upsert_block 返回的入边别名, 不只实体名.
    stripped = {entity.name for entity in entities}
    if add_rule:
        await _capture_rules(recorder, stripped)  # (fork)
        for name in list(stripped):
            stripped |= await _upsert_block(session, spec.kind, name)
    if recorder is not None:  # (fork) 要清掉这一列的影片
        await recorder.capture_rows("metadata", _SCALAR_COLUMN[spec.kind], stripped)
    if removed_names is not None:  # (fork)
        column = col(getattr(Metadata, _SCALAR_COLUMN[spec.kind]))
        for film, name in (await session.exec(select(Metadata.id, column).where(column.in_(stripped)))).all():
            removed_names.setdefault(name, set()).add(film or 0)
    await _strip_names_from_scalar_metadata(session, spec.kind, stripped)
    for entity in entities:
        await session.delete(entity)
    return removed, missing


def normalize_names(names: list[str] | None) -> list[str]:
    if not names:
        return []
    return [n for n in names if isinstance(n, str) and n]


async def resolve_scalar_facet_names(
    session: AsyncSession, model: type[Studio] | type[Publisher] | type[Series], ids: Sequence[int] | None
) -> list[str]:
    """未知 id 跳过."""
    names: list[str] = []
    for facet_id in unique_ids(ids):
        entity = await session.get(model, facet_id)
        if entity is not None:
            names.append(entity.name)
    return names


def _replace_names_in_list(values: list[str], old_names: set[str], new_name: str) -> list[str]:
    """命中 old_names 的元素替换为 new_name, 保序去重."""
    result: list[str] = []
    for v in values:
        replaced = new_name if v in old_names else v
        if replaced not in result:
            result.append(replaced)
    return result


async def cascade_delete_metadata(session: AsyncSession, metadata: Metadata) -> None:
    """不提交事务. 必须 nullify MediaFile.metadata_id 并回 PENDING, 否则留下悬空 FK;
    文件记录本身保留, 有效分辨率随之重算. 分类关联 / 评论 / 用户 tag 须显式删除 (不依赖 FK pragma);
    Actor/Director 等目录实体本身保留.
    """
    assert metadata.id is not None
    metadata_id = metadata.id
    record_film(metadata.number, metadata.variant)  # (fork)
    stmt = select(MediaFile).where(MediaFile.metadata_id == metadata_id)
    result = await session.exec(stmt)
    for mf in result.all():
        mf.metadata_id = None
        mf.status = MediaFileStatus.PENDING
        mf.updated_at = _utcnow()
        await sync_definition(session, mf)  # 不再属于 VR 条目, 有效分辨率按 2D 重算
        session.add(mf)
    await session.exec(sqla_delete(MetadataActor).where(col(MetadataActor.metadata_id) == metadata_id))
    await session.exec(sqla_delete(MetadataDirector).where(col(MetadataDirector.metadata_id) == metadata_id))
    await session.exec(sqla_delete(MetadataTag).where(col(MetadataTag.metadata_id) == metadata_id))
    await session.exec(sqla_delete(MetadataUserTag).where(col(MetadataUserTag.metadata_id) == metadata_id))
    await session.exec(sqla_delete(Comment).where(col(Comment.metadata_id) == metadata_id))
    # 逐片结论按影片 id 记: 编号会被复用, 不删会套到不相干的新片上.
    await session.exec(sqla_delete(FacetFilmRule).where(col(FacetFilmRule.metadata_id) == metadata_id))
    await session.exec(sqla_delete(FacetFilmRuleRemoval).where(col(FacetFilmRuleRemoval.metadata_id) == metadata_id))
    await session.exec(sqla_delete(FacetLockedSkip).where(col(FacetLockedSkip.metadata_id) == metadata_id))  # (fork)
    await session.exec(
        sqla_delete(MoviePerformerFlag).where(col(MoviePerformerFlag.metadata_id) == metadata_id)
    )  # (fork)
    await session.exec(
        sqla_delete(MetadataReleaseVersion).where(col(MetadataReleaseVersion.metadata_id) == metadata_id)
    )  # (fork)
    await detach_compilation(session, metadata_id)  # (fork)
    await session.delete(metadata)
    request_orphan_sweep()  # (fork) 这部片的演员 / 分类可能没有片了


# 展示名不入表. 空名或与展示名相同的项丢弃; 幂等可重复调用.


def _alias_spelling(name: str) -> str:
    """(fork) 只差大小写、全角半角的是同一个写法."""
    return unicodedata.normalize("NFKC", name).casefold()


def _normalize_alias_names(names: Sequence[str], display_name: str) -> list[str]:
    out: list[str] = []
    seen = {_alias_spelling(display_name)}  # (fork) 同一个写法只留第一个
    for n in names:
        n = (n or "").strip()
        # (fork) 纯数字 (年份 / 编号) 与占位词 (出所不明) 不是别名
        if not n or _alias_spelling(n) in seen or n.isdigit() or is_placeholder_name(n):
            continue
        seen.add(_alias_spelling(n))
        out.append(n)
    return out


async def _max_alias_position(session: AsyncSession, actor_id: int) -> int:
    last = (
        await session.exec(
            select(ActorAlias.position)
            .where(col(ActorAlias.actor_id) == actor_id)
            .order_by(col(ActorAlias.position).desc())
            .limit(1)
        )
    ).first()
    return int(last) if last is not None else -1


async def _drop_opposite_gender_aliases(session: AsyncSession, actor: Actor, names: list[str]) -> list[str]:
    """别名不得与异性演员同键: 这位演员性别已知时, 名字的比对键与另一位 **性别相反** 演员的展示名 / 别名相同的, 不写成别名 (记日志留痕).

    例: 女演员的别名「井上亮太」是男演员的名字. 性别未知的演员不查 (没有依据); 同性别、性别未知的另一位不挡 (可能是同一人的重复实体, 走合并)."""
    if actor.gender == ActorGender.UNKNOWN or not names:
        return names
    opposite = ActorGender.MALE if actor.gender == ActorGender.FEMALE else ActorGender.FEMALE
    keys = {n: compute_match_key(n) for n in names}
    wanted = {k for k in keys.values() if k}
    if not wanted:
        return names
    own = col(Actor.id) != actor.id
    by_name = select(Actor.match_key).where(own, col(Actor.gender) == opposite, col(Actor.match_key).in_(wanted))
    by_alias = (
        select(ActorAlias.match_key)
        .join(Actor, col(Actor.id) == col(ActorAlias.actor_id))
        .where(own, col(Actor.gender) == opposite, col(ActorAlias.match_key).in_(wanted))
    )
    clash = set((await session.exec(by_name)).all()) | set((await session.exec(by_alias)).all())
    if not clash:
        return names
    kept = [n for n in names if keys[n] not in clash]
    logger.warning(
        "actor alias skipped: same key as an opposite-gender actor",
        actor_id=actor.id,
        skipped=[n for n in names if keys[n] in clash],
    )
    return kept


async def add_actor_aliases(session: AsyncSession, actor: Actor, names: Sequence[str]) -> None:
    """去重去空并跳过展示名; 无新行时不做任何写."""
    assert actor.id is not None
    candidates = _normalize_alias_names(names, actor.name)
    if not candidates:
        return
    existing = set((await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor.id))).all())
    spelled = {_alias_spelling(n) for n in existing}  # (fork)
    missing = [n for n in candidates if _alias_spelling(n) not in spelled]
    missing = await _drop_opposite_gender_aliases(session, actor, missing)
    if not missing:
        return
    position = await _max_alias_position(session, actor.id)
    now = _utcnow()
    for name in missing:
        position += 1
        session.add(ActorAlias(actor_id=actor.id, name=name, position=position, created_at=now, updated_at=now))
    session.info.setdefault(RELINK_NAMES_KEY, set()).update(
        missing
    )  # 提交前给名单里有这个名字却没挂上的影片补挂 (Q185)
    await session.flush()


async def replace_actor_aliases(session: AsyncSession, actor: Actor, names: Sequence[str]) -> None:
    """整表替换别名行 (保序写入 position); 不动 person 字段. (fork) 结果与现有行一样时不删不插, 后续动作照记."""
    assert actor.id is not None
    session.info.setdefault(PERFORMER_FLAG_PENDING_KEY, set()).add(
        actor.id
    )  # (fork) 提交前记「待重算」 (旧标记留着, 重算覆盖)
    if (kept := await _unchanged_aliases(session, actor, names)) is not None:  # (fork)
        if kept:
            session.info.setdefault(RELINK_NAMES_KEY, set()).update(kept)
        await session.flush()
        return
    await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id) == actor.id))
    await session.flush()
    await add_actor_aliases(session, actor, names)


async def _unchanged_aliases(session: AsyncSession, actor: Actor, names: Sequence[str]) -> list[str] | None:  # (fork)
    """按 ``names`` 重写出来的别名行与现有行 (名字、顺序、比对键) 完全一样时返回这些名字, 否则 None."""
    stmt = (
        select(col(ActorAlias.name), col(ActorAlias.position), col(ActorAlias.match_key))
        .where(col(ActorAlias.actor_id) == actor.id)
        .order_by(col(ActorAlias.position), col(ActorAlias.id))
    )
    existing = [tuple(row) for row in (await session.exec(stmt)).all()]
    candidates = _normalize_alias_names(names, actor.name)
    # 先比写法再查异性同键: 写法本来就不同的走整表重写, 不在这里多查一遍.
    if [row[0] for row in existing] != candidates:
        return None
    wanted = await _drop_opposite_gender_aliases(session, actor, candidates)
    if existing != [(name, position, compute_match_key(name)) for position, name in enumerate(wanted)]:
        return None
    return wanted


async def add_one_actor_alias(session: AsyncSession, actor: Actor, name: str) -> bool:
    """幂等追加单个别名行; 空名 / 与展示名相同 / 已存在 → False."""
    candidates = _normalize_alias_names([name], actor.name)
    if not candidates:
        return False
    existing = set((await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor.id))).all())
    if _alias_spelling(candidates[0]) in {_alias_spelling(n) for n in existing}:  # (fork)
        return False
    await add_actor_aliases(session, actor, [name])
    # 与异性演员同键的别名不写入 (``_drop_opposite_gender_aliases``): 以实际有没有这一行为准.
    return candidates[0] in set(
        (await session.exec(select(ActorAlias.name).where(col(ActorAlias.actor_id) == actor.id))).all()
    )


async def remove_one_actor_alias(session: AsyncSession, actor_id: int, name: str) -> bool:
    """名字为空或行不存在 → False. 展示名本身不在行内."""
    name = (name or "").strip()
    row = (
        await session.exec(
            select(ActorAlias.id).where(col(ActorAlias.actor_id) == actor_id, col(ActorAlias.name) == name)
        )
    ).first()
    if row is None:
        return False
    await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.id) == row))
    await session.flush()
    return True


async def swap_actor_display_name(session: AsyncSession, actor: Actor, old_name: str, new_name: str) -> None:
    """新名行出表, 旧展示名入表 (追加末尾). 不修改 ``Actor.name``; 须在展示名尚未修改时调用."""
    assert actor.id is not None
    await session.exec(
        sqla_delete(ActorAlias).where(col(ActorAlias.actor_id) == actor.id, col(ActorAlias.name) == new_name)
    )
    exists = (
        await session.exec(
            select(ActorAlias.id).where(col(ActorAlias.actor_id) == actor.id, col(ActorAlias.name) == old_name)
        )
    ).first()
    if exists is None:
        position = (await _max_alias_position(session, actor.id)) + 1
        now = _utcnow()
        session.add(ActorAlias(actor_id=actor.id, name=old_name, position=position, created_at=now, updated_at=now))
        session.info.setdefault(RELINK_NAMES_KEY, set()).add(old_name)
    await session.flush()


async def move_actor_alias_rows(session: AsyncSession, target: Actor, sources: Sequence[Actor]) -> None:
    """源展示名与别名行并入 target. 已有行在前; target 展示名不入表."""
    names: list[str] = list(await list_actor_aliases(session, target.id or 0))
    for src in sources:
        names.append(src.name)
        names.extend(await list_actor_aliases(session, src.id or 0))
    await replace_actor_aliases(session, target, names)


def _is_blocked(rules: Mapping[str, RuleEntry], name: str) -> bool:
    """仅认 block 行."""
    rule = rules.get(name)
    return rule is not None and rule.action == FacetRuleAction.BLOCK


async def approved_costar_keys(session: AsyncSession, metadata_id: int | None) -> set[str]:
    """这部片里用户在共演待审里采纳的名字的比对键 (只读; 口径见 ``_approved_costar_keys_by_film``)."""
    if metadata_id is None:
        return set()
    return (await _approved_costar_keys_by_film(session, [metadata_id])).get(metadata_id, set())


_FORMER_PREFIX = "元"


def _snapshot_actor_names(raw: object) -> set[str]:
    """各来源快照里的演员名 (含括号拆出的写法), 只作「在别站名单里出现过」的核对用."""
    names: set[str] = set()
    for snapshot in raw.values() if isinstance(raw, Mapping) else ():
        actors = snapshot.get("actors") if isinstance(snapshot, Mapping) else None
        for item in actors if isinstance(actors, list) else ():
            name = item.get("name") if isinstance(item, Mapping) else item
            if isinstance(name, str) and name:
                canonical, aliases = split_actor_aliases(name)
                names.update(n for n in (canonical, *aliases) if n)
    return names


async def _strip_former_prefix(session: AsyncSession, actor: Actor, alias: str, other_names: set[str]) -> str:
    """(fork) 括号里的「元」前缀别名 (``森沢かな(元飯岡かなこ)`` 的 ``元飯岡かなこ``) 剥成旧名 ``飯岡かなこ``, 只在能确认时才剥, 否则原样:

    - 只剥括号里的别名开头的「元」(调用方传来的都是括号别名), 剥完不能为空;
    - 整串本身不是演员库里的名字或别名 (``元木小夜`` 之类真有人叫这个名字的不动);
    - 剥完的部分正好是这个演员的名字 / 别名, 或库里没有这个名字、但在别站的名单里出现过; 它是另一个演员的名字 / 别名时不剥."""
    if not alias.startswith(_FORMER_PREFIX):
        return alias
    rest = alias[len(_FORMER_PREFIX) :].strip()
    if not rest or await resolve_actor_by_name(session, alias, create=False) is not None:
        return alias
    owner = await resolve_actor_by_name(session, rest, create=False)
    if owner is not None:
        return rest if owner.id == actor.id else alias
    return rest if rest in other_names else alias


async def clean_actor_names(
    session: AsyncSession,
    meta: Metadata,
    actor_genders: Mapping[str, ActorGender] | None = None,
    rules_by_kind: RulesByKind | None = None,
    *,
    align_keys: bool = False,
    legacy_unlink: bool = False,
    dry_run: bool = False,
    rewrite_locked: bool = False,  # (fork) 本次写入的就是这份名单: 照常归一
) -> list[str]:
    """拆 ``name(alias1, alias2)``: 展示名留真值, 别名并入 ActorAlias.
    须在 ``apply_facet_rules_to_metadata`` 之前运行. block 在解析前查原始名、解析后查展示名.
    名单不变时不改 ``Metadata.actors``. ``Actor.gender`` 为 ``unknown`` 且入参给出
    ``female`` / ``male`` 时填空; 不覆盖已有性别, 不写入 ``field_sources``; 性别已锁则跳过.
    别名并入同样跳过别名已锁的演员.

    ``legacy_unlink`` (Q185): 只在自动刮削写入时打开. 打开时, 只出现在旧 NFO 名单里 (网上来源的名单里没有) 而库里没有实体的名字不新建实体,
    照原写法留在名单里 (顺序不变). 手动写入 / 字段审核人工选定的名单 (含 Q178 里选「保留 NFO」) 不打开: 用户亲手定的人照常建实体.

    ``rules_by_kind`` 是调用方按本行候选名定向读取的规则, 覆盖原始名、``name(alias)`` 拆出的展示名
    省略时现读规则表. ``align_keys`` 只在刮削 (自动写入) 打开: 名字按比对键归到已有演员, 手动写入保留用户写的名字.

    用户在共演待审里采纳的人 (``approved_costar_keys``, 采纳 = 他是另一个人; 比对键按 ``costar_pieces`` 口径, 含括号写法)
    如果只靠别名或比对键归到了这部片名单里另一个名字的实体上, 就照原写法留在这部片的名单里, 不归并、不当重复去掉,
    也不为他建展示名实体 (关联行见 ``_adopted_link_names`` / ``_link_entity_ids``): 这只是这一部片的人工结论,
    演员库与别的片里这个别名的归并不变; 撤回后下一次写入照常归并. 归到被屏蔽实体上的名字先按屏蔽去掉, 不保留原写法.

    已知限制 (L1): 这样保留的写法在关联行里没有自己的一行 (挂到别名主人上, 同一部片已挂着主人时去重成一行),
    所以按演员筛选看不到「他」这一行, 只看得到别名主人; NFO 按真值 (``Metadata.actors``) 写, 名单里有他.

    ``dry_run`` (离线重算比较用): 只算、不写 —— 不建演员实体、不填性别、不并别名、不改 ``Metadata.actors``、不 flush; 名字解析不到实体时
    按「写库时会以该名字新建展示名实体」处理 (名单里留原名). 返回规整后的名单 (非 dry_run 时也返回, 即写进 ``Metadata.actors`` 的值).
    """
    raw_names = normalize_names(meta.actors)
    if not raw_names:
        return []
    genders = actor_genders or {}
    rules = rules_by_kind if rules_by_kind is not None else await load_all_rules(session)
    actor_rules = rules.get(FacetKind.ACTOR, {})
    adopted_keys = await approved_costar_keys(session, meta.id)
    # 只在旧 NFO 里出现、网上来源的名单里没有的人 (Q185): 库里没有对应实体时不新建, 名字照原写法留在名单里.
    legacy_only = (
        legacy_only_names(meta.raw, [split_actor_aliases(raw)[0] for raw in raw_names]) if legacy_unlink else set()
    )
    resolved: list[tuple[str, str, list[str], Actor | None]] = []
    merged = await merged_actor_names(session, meta.id)  # (fork)
    # (fork) 同片网上来源 (不含旧 NFO) 名单里别的署名: 泛称署名靠它定人 (``generic_witness``)
    heads = {split_actor_aliases(raw)[0] for raw in raw_names}
    credited = web_credits(meta.raw or {})
    person_ids = person_ids_by_name(meta.raw)  # (fork) 署名带的官方女优编号
    alias_holders = await alias_holders_by_name(session, heads)  # (fork)
    for raw in raw_names:
        name, aliases = split_actor_aliases(raw)
        if not name or _is_blocked(actor_rules, name):
            continue
        # (fork) 「（仮）」「（20歳）」之类注记不是写法, 不定人、不进别名
        aliases = [a for a in aliases if not is_note_word(a)]
        # (fork) 这部片里被演员合并并掉的写法先归给合并成的演员 (``actor_merge_memory``); 括号里的别的写法帮共用的别名定人,
        # 没有括号时先看别的来源给同一个写法加的括号, 再看同片别的来源写的名字.
        co_names = aliases or [s for credit in credited if credit[0] == name for s in credit[1:] if s not in heads]
        if not co_names:
            others = [credit for credit in credited if credit[0] not in heads]
            co_names = [w for w in [await generic_witness(session, name, others, heads - {name})] if w]
        actor = (
            await resolve_actor_by_name(session, merged[name], create=False) if name in merged else None
        ) or await resolve_actor_by_name(
            session,
            name,
            by_key=align_keys,
            create=name not in legacy_only and not dry_run,
            co_names=co_names,
            person_ids=set().union(*(person_ids.get(n, set()) for n in (name, *co_names))),
        )
        if (
            actor is not None
            and name not in merged
            and await weak_alias_unbacked(session, actor, name, meta.number, str(meta.release or ""), co_names)
        ):  # (fork) 太短的别名、她的页面都不支持这部片: 不归她, 以署名本身建实体
            actor = None
            if name not in legacy_only and not dry_run:
                actor = Actor(name=name)
                session.add(actor)
                await session.flush()
        if name not in merged and name not in legacy_only:  # (fork) 别名带适用范围、或作品表反证 (``alias_owner``)
            owner, excluded = await alias_owner(
                session, meta, name, actor, co_names, holders=alias_holders, record_review=not dry_run
            )
            if excluded is not None and owner is None and not dry_run:
                owner = Actor(name=name)
                session.add(owner)
                await session.flush()
            actor = owner
        resolved.append((raw, name, aliases, actor))
    claims: dict[int | None, int] = {}
    for *_, actor in resolved:
        if actor is not None:
            claims[actor.id] = claims.get(actor.id, 0) + 1
    seen: set[str] = set()
    canonical: list[str] = []
    alias_targets: dict[int, list[str]] = {}
    for raw, name, aliases, actor in resolved:
        if actor is None:  # 不建实体的名字 (dry_run 时是将要新建的, 展示名就是原名): 照原写法留在原来的位置
            if name not in seen:
                seen.add(name)
                canonical.append(name)
            continue
        if _is_blocked(actor_rules, actor.name):
            continue  # 先于采纳: 归到被屏蔽实体上的名字 (含采纳过的别名写法) 不保留原写法
        if actor.name != name and claims[actor.id] > 1 and _costar_keys(raw) & adopted_keys:
            if name not in seen:
                seen.add(name)
                canonical.append(name)
            continue
        seed = genders.get(raw) or genders.get(name)
        if (
            not dry_run
            and seed is not None
            and seed != ActorGender.UNKNOWN
            and actor.gender == ActorGender.UNKNOWN
            and ActorField.GENDER not in locked_fields_of(actor)
        ):
            actor.gender = seed
            if not (actor.field_sources or {}).get(str(ActorField.GENDER)):
                # 性别只来自影片名单 (不少爬虫的名单默认标女), 没有演员资料站证实: 记来源 ``film_cast``, 值不变 (只加「未证实」标记).
                actor.field_sources = {**(actor.field_sources or {}), str(ActorField.GENDER): FILM_CAST_GENDER_SOURCE}
            session.add(actor)
        if actor.name not in seen:
            seen.add(actor.name)
            canonical.append(actor.name)
        if aliases and not dry_run:
            assert actor.id is not None
            # (fork) 按括号写法归到展示名是它的演员时, 括号外的名字也是她的署名写法, 一并进别名
            spelled = [name] if actor.name != name and actor.name in aliases else []
            alias_targets.setdefault(actor.id, []).extend([*spelled, *aliases])
    other_names = _snapshot_actor_names(meta.raw)
    for actor_id, aliases in alias_targets.items():
        actor = await session.get(Actor, actor_id)
        if actor is not None and ActorField.ALIASES not in locked_fields_of(actor):
            aliases = [await _strip_former_prefix(session, actor, a, other_names) for a in aliases]
            await add_actor_aliases(session, actor, aliases)
    film = None if dry_run or rewrite_locked else meta.id
    if film is not None and "actors" in (await user_locked_facets(session, [film])).get(film, ()):  # (fork) A-18
        return list(meta.actors)
    if dry_run or canonical == meta.actors:
        return canonical
    meta.actors = canonical
    session.add(meta)
    await session.flush()
    return canonical


async def film_ids_with_actor_names(session: AsyncSession, names: Collection[str]) -> list[int]:
    """``Metadata.actors`` 名单里含 ``names`` 中任一名字的影片 id (只读)."""
    wanted = sorted({name for name in names if name})
    found: set[int] = set()
    for chunk in chunks(wanted):
        entries = func.json_each(col(Metadata.actors)).table_valued("value")
        rows = await session.exec(
            select(col(Metadata.id)).where(exists().where(entries.c.value.in_(chunk)).correlate(Metadata))
        )
        found.update(int(i) for i in rows.all() if i is not None)
    return sorted(found)


async def film_ids_with_unlinked_actor_names(session: AsyncSession) -> list[int]:
    """演员名单的人数多于关联行数的影片 id (只读): 名单里有名字没挂上演员实体 (Q185 旧 NFO 独有的名字留在名单里不挂关联行).

    两个写法挂到同一个实体时也会少一行, 所以这只是候选, 逐部核对 (``relink_unlinked_actor_films``) 后才知道有没有真补上.
    """
    links = select(func.count()).where(col(MetadataActor.metadata_id) == col(Metadata.id)).scalar_subquery()
    rows = await session.exec(select(col(Metadata.id)).where(func.json_array_length(col(Metadata.actors)) > links))
    return sorted(int(i) for i in rows.all() if i is not None)


@lineage_entry("actor_relink")
async def relink_unlinked_actor_films(session: AsyncSession, film_ids: Collection[int]) -> list[int]:
    """对这些影片重做一遍「名单 -> 演员实体」: 名字现在能解析到演员了 (后来加了别名、建了实体、做了演员合并),
    原来因为只出现在旧 NFO 里 (Q185) 而没挂上的就挂上; 返回关联行或名单真有变化的影片 id.

    与刮削写入同一套规则 (``clean_actor_names(align_keys=True, legacy_unlink=True)`` 再按名单重建演员关联行), 不联网、不重刮;
    演员名单被用户锁定的影片不动 (名单是用户定的). 须在写事务内调用; 名单里的名字按展示名归一后会改写 ``Metadata.actors``
    (别名写法换成展示名), 变化记入溯源 (``note_changes``).
    """
    ids = sorted({int(i) for i in film_ids})
    if not ids:
        return []
    rules_by_kind = await load_all_rules(session)
    spec = LINK_FACETS[FacetKind.ACTOR]
    changed: list[int] = []
    for chunk in chunks(ids):
        await note_cast_links(session, chunk, before=True)  # (fork, Q336)
        for meta in (await session.exec(select(Metadata).where(col(Metadata.id).in_(chunk)))).all():
            if meta.id is None or "actors" in (meta.locked_fields or []) or not meta.actors:
                continue
            before = list(meta.actors)
            await clean_actor_names(session, meta, None, rules_by_kind, align_keys=True, legacy_unlink=True)
            rows = [(meta.id, list(meta.actors))]
            adopted = await _adopted_link_names(session, spec, rows)
            desired = (await _link_ids_by_film(session, spec, rows, alias_names=adopted))[meta.id]
            current = [
                int(a)
                for a in (
                    await session.exec(
                        select(col(MetadataActor.actor_id))
                        .where(col(MetadataActor.metadata_id) == meta.id)
                        .order_by(col(MetadataActor.position))
                    )
                ).all()
            ]
            if desired != current:
                await _rebuild_link_projections(session, spec, rows, alias_names=adopted)
            if desired != current or meta.actors != before:
                changed.append(meta.id)
                if meta.actors != before:
                    meta.updated_at = _utcnow()
                    session.add(meta)
                    await note_changes(
                        session,
                        {meta.id: None},
                        {meta.id: {"actors": list(meta.actors)}},
                        {meta.id: {"actors": before}},
                    )
                    await annotate_cast_films(  # (fork, Q336)
                        session,
                        {
                            meta.id: {
                                "renames": paired_renames(before, meta.actors),
                                "refs": {"actor_ids": desired},
                            }
                        },
                    )
    await note_cast_links(session, changed, before=False)  # (fork, Q336) 名单没变的补挂靠它记
    await session.flush()
    return changed


async def relink_unlinked_actor_names(session: AsyncSession, names: Collection[str]) -> list[int]:
    """名字 ``names`` 刚能解析到演员实体 (新建实体 / 加别名 / 展示名互换 / 合并): 名单里有这些名字的影片重做关联 (见 ``relink_unlinked_actor_films``)."""
    return await relink_unlinked_actor_films(session, await film_ids_with_actor_names(session, names))


async def sync_metadata_facets(session: AsyncSession, meta: Metadata) -> None:
    """按 Metadata JSON/标量列重建分类投影. 不触碰 UserTag / Comment."""
    assert meta.id is not None
    metadata_id = meta.id

    await note_cast_links(session, [metadata_id], before=True)  # (fork, Q336)
    await session.exec(sqla_delete(MetadataActor).where(col(MetadataActor.metadata_id) == metadata_id))
    actor_spec, actor_rows = LINK_FACETS[FacetKind.ACTOR], [(metadata_id, list(meta.actors))]
    actor_ids = await _link_ids_by_film(
        session, actor_spec, actor_rows, alias_names=await _adopted_link_names(session, actor_spec, actor_rows)
    )
    for position, actor_id in enumerate(actor_ids[metadata_id]):
        session.add(MetadataActor(metadata_id=metadata_id, actor_id=actor_id, position=position))
    await note_cast_links(session, [metadata_id], before=False)  # (fork, Q336)

    await session.exec(sqla_delete(MetadataDirector).where(col(MetadataDirector.metadata_id) == metadata_id))
    for position, name in enumerate(normalize_names(meta.directors)):
        director = await _get_or_create_named(session, Director, name)
        assert director.id is not None
        session.add(MetadataDirector(metadata_id=metadata_id, director_id=director.id, position=position))

    await session.exec(sqla_delete(MetadataTag).where(col(MetadataTag.metadata_id) == metadata_id))
    for position, name in enumerate(normalize_names(meta.tags)):
        tag = await _get_or_create_named(session, Tag, name)
        assert tag.id is not None
        session.add(MetadataTag(metadata_id=metadata_id, tag_id=tag.id, position=position))

    if meta.studio:
        await _get_or_create_named(session, Studio, meta.studio)
    if meta.publisher:
        await _get_or_create_named(session, Publisher, meta.publisher)
    if meta.series:
        await _get_or_create_named(session, Series, meta.series)
        note_series(session, [meta.series])  # (fork, 12-21 系列门槛) 提交前判断是否激活


async def _load_named_sources[T: _NamedEntity](
    session: AsyncSession,
    model: type[T],
    source_ids: set[int],
    label: str,
) -> list[T]:
    """按 id 批量取回来源实体; 缺失时抛 ``ValueError``."""
    found: dict[int, T] = {}
    ordered = sorted(source_ids)
    for chunk in chunks(ordered):
        rows = (await session.exec(select(model).where(col(model.id).in_(chunk)))).all()
        found.update({int(row.id): row for row in rows if row.id is not None})
    missing = [sid for sid in ordered if sid not in found]
    if missing:
        raise ValueError(f"来源{label} {missing[0]} 不存在")
    return [found[sid] for sid in ordered]


@lineage_entry("facet_rename", decided_by="user")
async def _bulk_set_scalar_field(
    session: AsyncSession,
    kind: FacetKind,
    old_names: Sequence[str],
    new_name: str,
    skip_ids: Collection[int] = (),  # (fork) 用户锁住这一字段的影片
) -> None:
    if not old_names:
        return
    names = list(old_names)
    now = _utcnow()
    kept = col(Metadata.id).not_in(sorted(skip_ids))  # (fork)
    await note_scalar_rewrite(session, _SCALAR_COLUMN[kind], names, new_name, skip_ids=skip_ids)
    if kind == FacetKind.STUDIO:
        await session.exec(
            update(Metadata).where(col(Metadata.studio).in_(names), kept).values(studio=new_name, updated_at=now)
        )
    elif kind == FacetKind.PUBLISHER:
        await session.exec(
            update(Metadata).where(col(Metadata.publisher).in_(names), kept).values(publisher=new_name, updated_at=now)
        )
    elif kind == FacetKind.SERIES:
        await session.exec(
            update(Metadata).where(col(Metadata.series).in_(names), kept).values(series=new_name, updated_at=now)
        )
        note_series(session, [new_name])  # (fork, 系列门槛)
    else:
        raise ValueError(f"not a scalar facet kind: {kind}")


async def _rewrite_renamed_metadata(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    loaded: Sequence[tuple[int, FacetFieldValues]],
    old_name: str,
    new_name: str,
    rules_by_kind: RulesByKind,
) -> list[tuple[int, FacetFieldValues, FacetFieldValues]]:
    """改写真值, 按最终实体与顺序重建投影; 返回真值有变化的影片 (改写前, 改写后).

    实体已经改名, 即使规则执行后的真值未变, 关联行也可能指向错误的名字;
    本分类仅在原位改名仍满足最终真值时保留投影, 其它分类按真值变化重建.
    """
    rewrites: list[tuple[int, FacetFieldValues, FacetFieldValues]] = []
    rebuild: dict[FacetKind, list[tuple[int, list[str]]]] = {}
    locked = await user_locked_facets(session, [metadata_id for metadata_id, _ in loaded])  # (fork)
    for metadata_id, before in loaded:
        mine = locked.get(metadata_id, set())
        after = before.with_names(
            spec.kind, _replace_names_in_list(before.names(spec.kind), {old_name}, new_name)
        ).apply_rules(rules_by_kind)
        after = keep_locked(before, after, mine)  # (fork)
        if after != before:
            rewrites.append((metadata_id, before, after))
        # (fork) 锁住的本分类: 真值不改, 关联行照旧指向改了名的同一实体
        in_place = FACET_LOCK_COLUMN[spec.kind] in mine or _is_in_place_rename(
            before, after, spec.kind, old_name, new_name, rules_by_kind.get(spec.kind, {})
        )
        for kind in LINK_KINDS:
            needs_rebuild = not in_place if kind == spec.kind else before.names(kind) != after.names(kind)
            if needs_rebuild:
                rebuild.setdefault(kind, []).append((metadata_id, after.names(kind)))
    films = [metadata_id for metadata_id, _ in loaded] if spec.kind == FacetKind.ACTOR else []
    async with lineage_write("facet_rewrite"):  # (fork, Q336) 演员改名: 旧名 → 新名记进演员表改动
        if spec.kind == FacetKind.ACTOR:
            note = {"renames": {old_name: new_name}, "refs": {"old_name": old_name, "new_name": new_name}}
            await annotate_cast_films(session, {metadata_id: note for metadata_id, _b, _a in rewrites})
            await note_cast_links(session, films, before=True)
        await _write_facet_values(session, rewrites, _utcnow())
        for kind, rows in rebuild.items():
            link = LINK_FACETS[kind]
            await _rebuild_link_projections(
                session, link, rows, alias_names=await _adopted_link_names(session, link, rows)
            )
        await note_cast_links(session, films, before=False)
    await _ensure_scalar_entities(session, rewrites)
    return rewrites


def _kind_changes(
    kind: FacetKind, rewrites: Iterable[tuple[int, FacetFieldValues, FacetFieldValues]]
) -> list[MetadataFacetChange]:
    """本 kind 真值确有变化的影片."""
    return [
        MetadataFacetChange(metadata_id=metadata_id, before=before.names(kind), after=after.names(kind))
        for metadata_id, before, after in rewrites
        if before.names(kind) != after.names(kind)
    ]


async def _locked_scalar_films(session: AsyncSession, spec: _ScalarFacetSpec, names: Sequence[str]) -> set[int]:
    """(fork) 写着这些名字、且用户锁住这一字段的影片."""
    column = FACET_LOCK_COLUMN[spec.kind]
    locked = [mid for mid, fields in (await user_locked_facets(session)).items() if column in fields]
    if not locked:
        return set()
    written = set(names)
    found: set[int] = set()
    for chunk in chunks(sorted(locked)):
        query = select(Metadata.id, spec.meta_col).where(col(Metadata.id).in_(chunk))
        found.update(int(mid) for mid, name in (await session.exec(query)).all() if mid is not None and name in written)
    return found


async def _scalar_changes(
    session: AsyncSession, spec: _ScalarFacetSpec, old_names: Sequence[str], new_name: str
) -> list[MetadataFacetChange]:
    """标量分类批量改写前, 取下命中旧名的影片."""
    changes: list[MetadataFacetChange] = []
    for chunk in chunks(sorted(set(old_names))):
        rows = (await session.exec(select(col(Metadata.id), spec.meta_col).where(spec.meta_col.in_(chunk)))).all()
        changes.extend(
            MetadataFacetChange(metadata_id=int(metadata_id), before=[str(old)], after=[new_name])
            for metadata_id, old in rows
            if metadata_id is not None
        )
    return sorted(changes, key=lambda change: change.metadata_id)


async def _load_facet_values_by_ids(session: AsyncSession, metadata_ids: Sequence[int]) -> dict[int, FacetFieldValues]:
    """按影片 id 读真值六字段 (只取治理需要的列)."""
    loaded: dict[int, FacetFieldValues] = {}
    for chunk in chunks(sorted(set(metadata_ids))):
        in_chunk = col(Metadata.id).in_(chunk)
        list_rows = (
            await session.exec(
                select(col(Metadata.id), col(Metadata.actors), col(Metadata.directors), col(Metadata.tags)).where(
                    in_chunk
                )
            )
        ).all()
        scalars = (
            await session.exec(
                select(col(Metadata.id), col(Metadata.studio), col(Metadata.publisher), col(Metadata.series)).where(
                    in_chunk
                )
            )
        ).all()
        scalar_rows = {
            metadata_id: (studio, publisher, series)
            for metadata_id, studio, publisher, series in scalars
            if metadata_id is not None
        }
        for metadata_id, actors, directors, tags in list_rows:
            if metadata_id is None or metadata_id not in scalar_rows:
                continue
            studio, publisher, series = scalar_rows[metadata_id]
            loaded[int(metadata_id)] = FacetFieldValues(
                actors=list(actors or []),
                directors=list(directors or []),
                tags=list(tags or []),
                studio=studio,
                publisher=publisher,
                series=series,
            )
    return loaded


async def revert_rule_changes(session: AsyncSession, kind: FacetKind, changes: Sequence[RuleChange]) -> None:
    """按记录倒着还原治理规则; 任何一条现状与记录里「改后」的不符 (合并后又被改过) 就抛 ``UndoConflictError``, 什么都不改.

    须在写事务内调用.
    """
    if not changes:
        return
    names = sorted({change.source_name for change in changes})
    state: dict[str, tuple[FacetRuleAction, str | None] | None] = dict.fromkeys(names)
    rows: dict[str, FacetRule] = {}
    for chunk in chunks(names):
        for rule in (
            await session.exec(
                select(FacetRule).where(col(FacetRule.kind) == kind, col(FacetRule.source_name).in_(chunk))
            )
        ).all():
            rows[rule.source_name] = rule
            state[rule.source_name] = (rule.action, rule.target_name)
    for change in reversed(changes):
        expected = None if change.after_action is None else (change.after_action, change.after_target)
        if state[change.source_name] != expected:
            raise UndoConflictError("合并后相关的别名规则又被改过, 无法自动撤销")
        state[change.source_name] = (
            None if change.before_action is None else (change.before_action, change.before_target)
        )
    first = {change.source_name: change for change in reversed(changes)}  # (fork) 每条规则最早那次的改前
    for name, final in state.items():
        row = rows.get(name)
        if final is None:
            if row is not None:
                await session.delete(row)
        elif row is None:
            row = FacetRule(kind=kind, source_name=name, action=final[0], target_name=final[1])
            _restore_origin(row, first[name])
            session.add(row)
        elif _restore_origin(row, first[name]) or (row.action, row.target_name) != final:
            row.action, row.target_name, row.updated_at = final[0], final[1], _utcnow()
            session.add(row)
    await session.flush()


@lineage_entry("facet_rewrite")  # (fork, Q336) 范围到关联行改完为止
async def restore_facet_values(
    session: AsyncSession,
    kind: FacetKind,
    changes: Sequence[MetadataFacetChange],
    *,
    adopt_aliases: bool = False,
) -> list[MetadataFacetChange]:
    """撤销合并: 本 kind 真值仍等于 ``after`` 的影片改回 ``before``, 并按改回的值重建投影; 返回实际改回的.

    ``adopt_aliases``: 重建关联行时, 这部片采纳过的演员名可按别名挂到已有实体 (``_adopted_link_names``), 不为它新建展示名实体;
    调用方须先把被并掉实体的别名建回. 其余名字仍按展示名精确找或新建.

    真值已被别处再改过的影片不动. 不执行治理规则: 调用方须先删掉合并写下的别名规则. 须在写事务内调用.
    """
    current = await _load_facet_values_by_ids(session, [change.metadata_id for change in changes])
    rewrites: list[tuple[int, FacetFieldValues, FacetFieldValues]] = []
    restored: list[MetadataFacetChange] = []
    for change in changes:
        before_values = current.get(change.metadata_id)
        if before_values is None or before_values.names(kind) != change.after:
            continue
        rewrites.append((change.metadata_id, before_values, before_values.with_names(kind, change.before)))
        restored.append(change)
    films = [c.metadata_id for c in restored] if kind == FacetKind.ACTOR else []
    if kind == FacetKind.ACTOR:  # (fork, Q336) 撤销合并 / 改名: 改回的写法记成改名
        await annotate_cast_films(
            session, {c.metadata_id: {"renames": paired_renames(c.after, c.before)} for c in restored}
        )
        await note_cast_links(session, films, before=True)
    await _write_facet_values(session, rewrites, _utcnow())
    if kind in LINK_FACETS and LINK_FACETS[kind].build is not None:
        spec = LINK_FACETS[kind]
        rows = [(metadata_id, after.names(kind)) for metadata_id, _, after in rewrites]
        await _rebuild_link_projections(
            session,
            spec,
            rows,
            alias_names=await _adopted_link_names(session, spec, rows) if adopt_aliases else None,
        )
    await note_cast_links(session, films, before=False)
    await _ensure_scalar_entities(session, rewrites, carry=False)
    return restored


async def _move_links_to_target(
    session: AsyncSession, spec: _LinkFacetSpec, target_id: int, source_ids: set[int]
) -> None:
    """批量把源关联行改成 target; 该影片已有 target 行时保留既有行, 其余删掉.

    ``UPDATE OR IGNORE`` 让重复的 (影片, target) 不违反主键; 剩下仍是源 id 的行即冲突行.
    """
    for chunk in chunks(sorted(source_ids)):
        await session.exec(
            update(spec.link)
            .where(col(spec.link_fk).in_(chunk))
            .values({spec.link_fk: target_id})
            .prefix_with("OR IGNORE")
        )
        await session.exec(sqla_delete(spec.link).where(col(spec.link_fk).in_(chunk)))
    await session.flush()


async def rename_link_facet(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    facet_id: int,
    new_name: str,
) -> FacetChange:
    """实体原位改名: 真值里的旧名换成新名.

    本分类的投影只在原位改名时保留 (只有旧名换成新名, 实体与 position 都不变); 新名经规则
    解析后指向别的实体、真值因此增删或换序时, 即使真值文本未变也要按最终真值重建.
    调用方须先取得写锁并负责提交.
    """
    entity = await session.get(spec.entity, facet_id)
    if entity is None:
        return FacetChange()
    change = FacetChange()
    if entity.name != new_name:
        conflict = (await session.exec(select(spec.entity).where(spec.entity.name == new_name))).first()
        if conflict is not None:
            raise ValueError("名称已存在, 请使用合并")
        old_name = entity.name
        # 治理规则先落库, 规则表随后一次读入: 新名字可能命中既有 alias / block.
        if spec.kind == FacetKind.ACTOR:
            assert isinstance(entity, Actor)
            await swap_actor_display_name(session, entity, old_name, new_name)
        elif spec.kind in SCRAPE_FACET_KINDS:
            await _upsert_alias(session, spec.kind, old_name, new_name, change.rule_changes)
        entity.name = new_name
        entity.updated_at = _utcnow()
        session.add(entity)
        await session.flush()
        change.renames = [FacetRename(kind=spec.kind, old=old_name, new=new_name)]
        if spec.get_names is not None:
            rules_by_kind = await load_all_rules(session)
            loaded = await _load_linked_facet_values(session, spec, [facet_id])
            rewrites = await _rewrite_renamed_metadata(session, spec, loaded, old_name, new_name, rules_by_kind)
            change.changes = _kind_changes(spec.kind, rewrites)
    change.item = await get_facet(session, spec.kind, facet_id)
    return change


async def rename_scalar_facet(
    session: AsyncSession,
    spec: _ScalarFacetSpec,
    facet_id: int,
    new_name: str,
) -> FacetChange:
    """标量分类改名: 写别名规则后批量改写真值列. 调用方须先取得写锁并负责提交."""
    entity = await session.get(spec.entity, facet_id)
    if entity is None:
        return FacetChange()
    change = FacetChange()
    if entity.name != new_name:
        conflict = (await session.exec(select(spec.entity).where(spec.entity.name == new_name))).first()
        if conflict is not None:
            raise ValueError("名称已存在, 请使用合并")
        old_name = entity.name
        await _upsert_alias(session, spec.kind, old_name, new_name, change.rule_changes)
        change.changes = await _scalar_changes(session, spec, [old_name], new_name)
        skipped = await _locked_scalar_films(session, spec, [old_name])  # (fork)
        change.changes = [c for c in change.changes if c.metadata_id not in skipped]
        await _bulk_set_scalar_field(session, spec.kind, [old_name], new_name, skip_ids=skipped)
        entity.name = new_name
        entity.updated_at = _utcnow()
        session.add(entity)
        await session.flush()
        if skipped:  # (fork) 锁住的片还写着旧名, 旧名实体要在
            kept = await _get_or_create_named(session, spec.entity, old_name)
            if isinstance(entity, Series) and isinstance(kept, Series):  # (fork) 旧名照样是激活过的系列
                carry_activation(session, kept, [entity])
                note_series(session, [old_name])
        change.renames = [FacetRename(kind=spec.kind, old=old_name, new=new_name)]
    change.item = await get_facet(session, spec.kind, facet_id)
    return change


async def _merge_user_tag_facets(session: AsyncSession, target_id: int, source_id_set: set[int]) -> FacetItem | None:
    target = await session.get(UserTag, target_id)
    if target is None:
        return None
    sources = await _load_named_sources(session, UserTag, source_id_set, "用户标签")
    await move_user_tag_links(session, target_id, source_id_set)
    for src in sources:
        await session.delete(src)
    return await get_facet(session, FacetKind.USER_TAG, target_id)


def _merge_cast_note(
    before: Sequence[str], source_names: set[str], target_name: str, target_id: int, source_ids: set[int]
) -> dict[str, Any]:
    """(fork, Q336) 演员合并时一部片的演员表改动补充: 名单里本来两个写法都有的, 去掉的是重复写法; 只有源名的是改名."""
    present = sorted(source_names.intersection(before))
    note: dict[str, Any] = {
        "renames": {} if target_name in before else dict.fromkeys(present, target_name),
        "refs": {"actor_id": target_id, "merged_actor_ids": sorted(source_ids), "new_name": target_name},
    }
    if present:
        note["refs"]["old_name"] = "、".join(present)
    if target_name in before:
        note["reason"] = "merged_duplicate"
        note["refs"]["detail"] = target_name
    return note


@lineage_entry("facet_rewrite")  # (fork, Q336) 范围到关联行改完为止
async def merge_link_facets(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    target_id: int,
    source_id_set: set[int],
) -> FacetChange:
    """关联迁到 target 并删除 source.

    真值里的源名替换为 target 名后仍按规则收敛; 关联行用批量 ``UPDATE OR IGNORE`` 去重,
    再按最终真值的顺序校正 position. 调用方须先取得写锁并负责提交.
    """
    if spec.kind == FacetKind.USER_TAG:
        return FacetChange(item=await _merge_user_tag_facets(session, target_id, source_id_set))

    assert spec.get_names is not None
    target = await session.get(spec.entity, target_id)
    if target is None:
        return FacetChange()
    sources = await _load_named_sources(session, spec.entity, source_id_set, spec.label)
    films: list[int] = []
    if spec.kind == FacetKind.ACTOR:  # (fork, Q336) 别名与关联行搬走之前记下原来连着谁
        linked = select(col(MetadataActor.metadata_id)).where(col(MetadataActor.actor_id).in_(sorted(source_id_set)))
        films = [int(i) for i in (await session.exec(linked)).all()]
        await note_cast_links(session, films, before=True)
    source_names = {source.name for source in sources}
    actor_sources = [source for source in sources if isinstance(source, Actor)]
    change = FacetChange(
        renames=[FacetRename(kind=spec.kind, old=name, new=target.name) for name in sorted(source_names)]
    )
    if spec.kind == FacetKind.ACTOR:
        assert isinstance(target, Actor)
        aliases_before = set(await list_actor_aliases(session, target_id))
        for source in actor_sources:
            change.source_aliases[source.name] = list(await list_actor_aliases(session, source.id or 0))
        await move_actor_alias_rows(session, target, actor_sources)
        change.added_aliases = [
            name for name in await list_actor_aliases(session, target_id) if name not in aliases_before
        ]
    elif spec.kind in SCRAPE_FACET_KINDS:
        for source_name in sorted(source_names):
            await _upsert_alias(session, spec.kind, source_name, target.name, change.rule_changes)
        change.aliased = sorted(source_names)
    rules_by_kind = await load_all_rules(session)
    loaded = await _load_linked_facet_values(session, spec, sorted(source_id_set))
    rewrites: list[tuple[int, FacetFieldValues, FacetFieldValues]] = []
    final_names: list[tuple[int, list[str]]] = []
    rebuild: dict[FacetKind, list[tuple[int, list[str]]]] = {}
    locked = await user_locked_facets(session, [metadata_id for metadata_id, _ in loaded])  # (fork)
    for metadata_id, before in loaded:
        mine = locked.get(metadata_id, set())
        after = before.with_names(
            spec.kind, _replace_names_in_list(before.names(spec.kind), source_names, target.name)
        ).apply_rules(rules_by_kind)
        final_names.append((metadata_id, after.names(spec.kind)))  # 关联行指向合并后的实体, 锁住的也一样
        after = keep_locked(before, after, mine)  # (fork)
        if after != before:
            rewrites.append((metadata_id, before, after))
        if before.names(spec.kind) != after.names(spec.kind):
            change.changes.append(
                MetadataFacetChange(
                    metadata_id=metadata_id, before=before.names(spec.kind), after=after.names(spec.kind)
                )
            )
        for kind in LINK_KINDS:
            if kind == spec.kind:
                continue  # 本 kind 由批量 UPDATE OR IGNORE 去重后再校正 position
            if before.names(kind) != after.names(kind):
                rebuild.setdefault(kind, []).append((metadata_id, after.names(kind)))
    if spec.kind == FacetKind.ACTOR:  # (fork, Q336) 演员合并: 名单里的源名换成目标名
        await annotate_cast_films(
            session,
            {
                metadata_id: _merge_cast_note(before.actors, source_names, target.name, target_id, source_id_set)
                for metadata_id, before, _after in rewrites
            },
        )
    await _write_facet_values(session, rewrites, _utcnow())
    await _move_links_to_target(session, spec, target_id, source_id_set)
    await _align_link_positions(
        session,
        spec,
        final_names,
        alias_names=await _adopted_link_names(session, spec, final_names),
        exclude_ids=source_id_set,
    )
    for kind, rows in rebuild.items():
        await _rebuild_link_projections(session, LINK_FACETS[kind], rows)
    await note_cast_links(session, films, before=False)
    await _ensure_scalar_entities(session, rewrites)
    if spec.kind == FacetKind.ACTOR:
        assert isinstance(target, Actor)
        merge_person_fields_into_target(target, actor_sources)
        target.updated_at = _utcnow()
        session.add(target)
        await session.flush()
        # 源标签挂载与别名行已并入 target, 须显式删除 (不依赖 FK pragma).
        await move_actor_user_tag_links(session, target_id, {s.id for s in actor_sources if s.id is not None})
        change.actor_protections = await move_actor_protections(session, target, actor_sources)  # (fork)
        await move_overview_records(session, [s.id for s in actor_sources if s.id is not None], target_id)
        for src in actor_sources:
            await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id) == src.id))
            await session.exec(
                sqla_delete(ActorPerformerFlag).where(col(ActorPerformerFlag.actor_id) == src.id)
            )  # (fork)
        await session.flush()
    await _carry_favorites_into_target(session, spec.kind, target_id, source_id_set)
    for source in sources:
        record_entity(source)  # (fork) 备份按条目比时, 合并掉的不算无故不见
        await session.delete(source)
    change.item = await get_facet(session, spec.kind, target_id)
    return change


async def merge_scalar_facets(
    session: AsyncSession,
    spec: _ScalarFacetSpec,
    target_id: int,
    source_id_set: set[int],
) -> FacetChange:
    """标量分类合并: 源名写成指向 target 的别名规则, 真值列一次批量改写."""
    target = await session.get(spec.entity, target_id)
    if target is None:
        return FacetChange()
    sources = await _load_named_sources(session, spec.entity, source_id_set, spec.label)
    source_names = [s.name for s in sources]
    change = FacetChange(
        renames=[FacetRename(kind=spec.kind, old=name, new=target.name) for name in sorted(source_names)],
        aliased=sorted(source_names),
    )
    for src_name in source_names:
        await _upsert_alias(session, spec.kind, src_name, target.name, change.rule_changes)
    change.changes = await _scalar_changes(session, spec, source_names, target.name)
    skipped = await _locked_scalar_films(session, spec, source_names)  # (fork)
    change.changes = [c for c in change.changes if c.metadata_id not in skipped]
    still_used: set[str] = set()
    for chunk in chunks(sorted(skipped)):
        rows = await session.exec(select(spec.meta_col).where(col(Metadata.id).in_(chunk)))
        still_used.update(name for name in rows.all() if name in source_names)
    await _bulk_set_scalar_field(session, spec.kind, source_names, target.name, skip_ids=skipped)
    await _carry_favorites_into_target(session, spec.kind, target_id, source_id_set)
    if spec.kind == FacetKind.SERIES:
        await carry_links_on_merge(session, target_id, source_id_set)  # (fork) 清单关联跟着目标走
        assert isinstance(target, Series)
        carry_activation(session, target, [s for s in sources if isinstance(s, Series)])  # (fork) 激活状态也跟着走
    for src in [s for s in sources if s.name not in still_used]:  # (fork) 锁住的片在用的旧名实体留着
        await session.delete(src)
    change.item = await get_facet(session, spec.kind, target_id)
    return change


def _favorite_entity(
    kind: FacetKind,
) -> type[Director] | type[Tag] | type[Studio] | type[Publisher] | type[Series] | None:
    """可收藏的实体模型; 不支持收藏的分类返回 None.

    收藏列与实体同源 (``FAVORITE_FACET_ENTITIES``): 列表 / 详情 / 写入 / 合并都经这里取,
    不在各分支另写 kind 名单.
    """
    return FAVORITE_FACET_ENTITIES.get(kind)


def _favorite_column(kind: FacetKind) -> Any | None:
    """收藏列表达式; 不支持收藏的分类返回 None."""
    entity = _favorite_entity(kind)
    return None if entity is None else col(entity.is_favorite)


def _favorite_condition(kind: FacetKind, favorite: bool) -> Any:
    column = _favorite_column(kind)
    if column is None:
        raise ValueError(f"facet kind {kind} 不支持收藏")
    return column.is_(favorite)


async def _facet_favorite(session: AsyncSession, kind: FacetKind, facet_id: int) -> bool:
    entity = _favorite_entity(kind)
    if entity is None:
        return False
    value = (await session.exec(select(col(entity.is_favorite)).where(col(entity.id) == facet_id))).first()
    return bool(value)


async def _carry_favorites_into_target(
    session: AsyncSession, kind: FacetKind, target_id: int, source_id_set: set[int]
) -> None:
    """合并前把源的收藏并入目标.

    源实体随后被删除, 收藏位随行消失等于在用户的显式操作下静默丢失; 目标自身已收藏时保持真值,
    合并不取消目标收藏.
    """
    entity = _favorite_entity(kind)
    if entity is None or not source_id_set:
        return
    hit = (
        await session.exec(select(count()).where(col(entity.id).in_(source_id_set), col(entity.is_favorite).is_(True)))
    ).one()
    if not hit:
        return
    target = await session.get(entity, target_id)
    if target is None:
        return
    target.is_favorite = True
    await session.flush()


async def _list_link_facets(
    session: AsyncSession,
    spec: _LinkFacetSpec,
    *,
    search: str | None,
    favorite: bool | None,
    offset: int,
    limit: int,
    sort_by: FacetSortField,
    order: SortOrder,
) -> tuple[list[FacetItem], int]:
    entity, link, link_fk = spec.entity, spec.link, spec.link_fk
    favorite_column = _favorite_column(spec.kind)
    favorite_expr: Any = literal(False) if favorite_column is None else favorite_column
    favorite_condition = None if favorite is None else _favorite_condition(spec.kind, favorite)

    def _match(text: str) -> Any:
        """(fork) 展示名命中 (含中文版与比对键); 演员另命中别名, 不产生重复行."""
        if spec.alias_model is not None:
            return actor_match(text)
        key_column = None if issubclass(entity, UserTag) else entity.match_key
        return name_match(entity.name, key_column, FACET_NAME_KINDS.get(spec.kind), text)

    base = select(entity)
    if search:
        base = base.where(_match(search))
    if favorite_condition is not None:
        base = base.where(favorite_condition)
    total = (await session.exec(select(count()).select_from(base.subquery()))).one() or 0
    # (fork) 计数不含弃置片: 关联行再连影片行, 只数没弃置的
    count_expr = count(col(Metadata.id))
    group_by: list[Any] = [col(entity.id), col(entity.name)]
    if favorite_column is not None:
        # group_by 与 select 必须同步扩列; 常量占位不进 group_by.
        group_by.append(favorite_column)
    stmt = (
        select(col(entity.id), col(entity.name), count_expr, favorite_expr)
        .outerjoin(link, col(link_fk) == col(entity.id))
        .outerjoin(Metadata, (col(Metadata.id) == col(link.metadata_id)) & metadata_not_discarded())
        .group_by(*group_by)
        .order_by(
            _facet_primary_order(sort_by, order, name_col=col(entity.name), count_expr=count_expr), col(entity.id).asc()
        )
        .offset(offset)
        .limit(limit)
    )
    if search:
        stmt = stmt.where(_match(search))
    if favorite_condition is not None:
        stmt = stmt.where(favorite_condition)
    rows = (await session.exec(stmt)).all()
    return [_facet_row(r) for r in rows], int(total)


async def _list_scalar_facets(
    session: AsyncSession,
    spec: _ScalarFacetSpec,
    *,
    search: str | None,
    favorite: bool | None,
    offset: int,
    limit: int,
    sort_by: FacetSortField,
    order: SortOrder,
) -> tuple[list[FacetItem], int]:
    entity, meta_col = spec.entity, spec.meta_col
    favorite_column = _favorite_column(spec.kind)
    favorite_expr: Any = literal(False) if favorite_column is None else favorite_column
    favorite_condition = None if favorite is None else _favorite_condition(spec.kind, favorite)
    base = select(entity)
    zh_kind = FACET_NAME_KINDS.get(spec.kind)  # (fork) 中文版也能搜到
    if search:
        base = base.where(name_match(entity.name, entity.match_key, zh_kind, search))
    if favorite_condition is not None:
        base = base.where(favorite_condition)
    total = (await session.exec(select(count()).select_from(base.subquery()))).one() or 0
    count_expr = count(col(Metadata.id))
    group_by: list[Any] = [col(entity.id), col(entity.name)]
    if favorite_column is not None:
        # group_by 与 select 必须同步扩列; 常量占位不进 group_by.
        group_by.append(favorite_column)
    stmt = (
        select(col(entity.id), col(entity.name), count_expr, favorite_expr)
        .outerjoin(Metadata, (meta_col == col(entity.name)) & metadata_not_discarded())  # (fork) 计数不含弃置片
        .group_by(*group_by)
        .order_by(
            _facet_primary_order(sort_by, order, name_col=col(entity.name), count_expr=count_expr), col(entity.id).asc()
        )
        .offset(offset)
        .limit(limit)
    )
    if search:
        stmt = stmt.where(name_match(entity.name, entity.match_key, zh_kind, search))
    if favorite_condition is not None:
        stmt = stmt.where(favorite_condition)
    rows = (await session.exec(stmt)).all()
    return [_facet_row(r) for r in rows], int(total)


async def list_facets(
    session: AsyncSession,
    kind: FacetKind,
    *,
    search: str | None,
    favorite: bool | None = None,
    offset: int,
    limit: int,
    sort_by: FacetSortField,
    order: SortOrder,
) -> tuple[list[FacetItem], int]:
    items, total = await _list_facets_plain(
        session, kind, search=search, favorite=favorite, offset=offset, limit=limit, sort_by=sort_by, order=order
    )
    if kind is FacetKind.SERIES and items:
        inactive = await _inactive_series_ids(session, [i.id for i in items])
        items = [i.model_copy(update={"inactive": True}) if i.id in inactive else i for i in items]
    if kind is FacetKind.ACTOR and search and items:
        others = await matched_other_names(session, {i.id: i.name for i in items}, search)
        items = [i.model_copy(update={"matched_name": others[i.id]}) if i.id in others else i for i in items]
    return items, total


async def _inactive_series_ids(session: AsyncSession, ids: Sequence[int]) -> set[int]:
    """(fork, 12-21 系列门槛) ``ids`` 里还没激活的系列实体 id."""
    found: set[int] = set()
    for chunk in chunks(list(ids)):
        rows = await session.exec(
            select(col(Series.id)).where(col(Series.id).in_(chunk), col(Series.activated_at).is_(None))
        )
        found.update(int(i) for i in rows.all() if i is not None)
    return found


async def _list_facets_plain(
    session: AsyncSession,
    kind: FacetKind,
    *,
    search: str | None,
    favorite: bool | None = None,
    offset: int,
    limit: int,
    sort_by: FacetSortField,
    order: SortOrder,
) -> tuple[list[FacetItem], int]:
    if kind in LINK_FACETS:
        return await _list_link_facets(
            session,
            LINK_FACETS[kind],
            search=search,
            favorite=favorite,
            offset=offset,
            limit=limit,
            sort_by=sort_by,
            order=order,
        )
    if kind in SCALAR_FACETS:
        return await _list_scalar_facets(
            session,
            SCALAR_FACETS[kind],
            search=search,
            favorite=favorite,
            offset=offset,
            limit=limit,
            sort_by=sort_by,
            order=order,
        )
    raise ValueError(f"unknown facet kind: {kind}")


def _facet_row(r: tuple[object, ...]) -> FacetItem:
    facet_id, name, cnt, favorite = r[0], r[1], r[2], r[3]
    assert isinstance(facet_id, int)
    assert isinstance(name, str)
    assert cnt is None or isinstance(cnt, int)
    assert isinstance(favorite, bool | int)
    return FacetItem(id=facet_id, name=name, count=0 if cnt is None else cnt, is_favorite=bool(favorite))


async def get_facet(session: AsyncSession, kind: FacetKind, facet_id: int) -> FacetItem | None:
    if kind in LINK_FACETS:
        spec = LINK_FACETS[kind]
        entity = await session.get(spec.entity, facet_id)
        if entity is None or entity.id is None:
            return None
        cnt = (
            await session.exec(
                select(count())
                .select_from(spec.link)
                .join(Metadata, col(Metadata.id) == col(spec.link.metadata_id))
                .where(col(spec.link_fk) == facet_id, metadata_not_discarded())
            )
        ).one() or 0
        # tag 是 link 分类, 收藏列同样取自实体行.
        favorite = await _facet_favorite(session, kind, facet_id)
        return FacetItem(id=entity.id, name=entity.name, count=int(cnt), is_favorite=favorite)
    if kind in SCALAR_FACETS:
        spec = SCALAR_FACETS[kind]
        entity = await session.get(spec.entity, facet_id)
        if entity is None or entity.id is None:
            return None
        cnt = (
            await session.exec(select(count()).where(spec.meta_col == entity.name, metadata_not_discarded()))
        ).one() or 0
        favorite = await _facet_favorite(session, kind, facet_id)
        return FacetItem(
            id=entity.id,
            name=entity.name,
            count=int(cnt),
            is_favorite=favorite,
            inactive=kind is FacetKind.SERIES
            and getattr(entity, "activated_at", None) is None,  # (fork, 12-21 系列门槛)
        )
    return None


async def set_facets_favorite(
    session: AsyncSession, kind: FacetKind, facet_ids: Sequence[int], is_favorite: bool
) -> FacetBatchResult:
    """把一批分类的收藏位整体赋同一个取值, 单个事务; 分类不支持收藏抛 ``ValueError``.

    只写取值与目标不同的行, 因此重复提交同一批不产生写入. 不存在的 id 计入 ``missing``, 其余
    照常处理 — 批量请求里某个 id 已失效不该让整批无结果. 提交由调用方负责.
    """
    entity = _favorite_entity(kind)
    if entity is None:
        raise ValueError(f"facet kind {kind} 不支持收藏")
    ids = unique_ids(facet_ids)
    rows = (await session.exec(select(entity).where(col(entity.id).in_(ids)))).all()
    changed = 0
    for row in rows:
        if row.is_favorite == is_favorite:
            continue
        row.is_favorite = is_favorite
        row.updated_at = _utcnow()
        session.add(row)
        changed += 1
    return FacetBatchResult(
        changed=changed,
        unchanged=len(rows) - changed,
        missing=len(ids) - len(rows),
    )
