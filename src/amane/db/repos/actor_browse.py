from __future__ import annotations

from typing import Any

from sqlalchemy import String, and_, cast, func, literal, or_, text
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.functions import count
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...enums import ActorGender, NameKind
from ...utils.collections import unique_ids
from ..models import (
    Actor,
    ActorAlias,
    ActorOverviewFilter,
    ActorOverviewTranslation,
    ActorSortField,
    ActorUserTag,
    Metadata,
    MetadataActor,
    OverviewTranslationStatus,
    SortOrder,
    metadata_not_discarded,
)
from ..repo_types import ActorBrowseItem, ActorBrowseParams
from ..search_pattern import LIKE_ESCAPE, contains_pattern  # (fork)
from .facet_helpers import select_facet_link_ids
from .localized_names import localized_match  # (fork)


def _has_image_expr():
    """SQLite ``json_array_length``; 空数组不算有图."""
    return func.json_array_length(col(Actor.image_urls)) > 0


def _no_image_expr():
    """没有头像: 空列、空数组或字面量空数组."""
    return or_(
        col(Actor.image_urls).is_(None),
        func.json_array_length(col(Actor.image_urls)) == 0,
        cast(col(Actor.image_urls), String) == "[]",  # 未初始化或字面量空数组
    )


def _has_person_expr():
    """任一人物标量或简介非空; gender 已知亦算."""
    return or_(
        and_(col(Actor.gender).is_not(None), col(Actor.gender) != ActorGender.UNKNOWN),
        and_(col(Actor.birthday).is_not(None), col(Actor.birthday) != ""),
        and_(col(Actor.birthplace).is_not(None), col(Actor.birthplace) != ""),
        col(Actor.height).is_not(None),
        col(Actor.bust).is_not(None),
        col(Actor.waist).is_not(None),
        col(Actor.hip).is_not(None),
        and_(col(Actor.cup).is_not(None), col(Actor.cup) != ""),
        and_(col(Actor.overview).is_not(None), col(Actor.overview) != ""),
        and_(col(Actor.tagline).is_not(None), col(Actor.tagline) != ""),
    )


def _actor_primary_order(sort_by: ActorSortField, order: SortOrder, *, count_expr):
    ascending = order == SortOrder.ASC
    if sort_by == ActorSortField.NAME:
        primary = col(Actor.name)
    elif sort_by == ActorSortField.COUNT:
        primary = count_expr
    elif sort_by == ActorSortField.UPDATED_AT:
        primary = col(Actor.updated_at)
    elif sort_by == ActorSortField.HAS_IMAGE:
        primary = func.coalesce(_has_image_expr(), literal(False))
    elif sort_by == ActorSortField.BIRTHDAY:
        primary = col(Actor.birthday)
    elif sort_by == ActorSortField.HEIGHT:
        primary = col(Actor.height)
    elif sort_by == ActorSortField.BUST:
        primary = col(Actor.bust)
    elif sort_by == ActorSortField.WAIST:
        primary = col(Actor.waist)
    elif sort_by == ActorSortField.HIP:
        primary = col(Actor.hip)
    elif sort_by == ActorSortField.CUP:
        primary = col(Actor.cup)
    else:
        primary = col(Actor.name)
    ordered = primary.asc() if ascending else primary.desc()
    # 人物指标空值排到排序末尾, 避免无生日在 ASC 时排在最前.
    if sort_by in (
        ActorSortField.BIRTHDAY,
        ActorSortField.HEIGHT,
        ActorSortField.BUST,
        ActorSortField.WAIST,
        ActorSortField.HIP,
        ActorSortField.CUP,
        ActorSortField.UPDATED_AT,
    ):
        return ordered.nulls_last()
    return ordered


def _append_comparable_range(
    filters: list[ColumnElement[bool]],
    column: Any,
    min_v: object | None,
    max_v: object | None,
) -> None:
    if min_v is not None:
        filters.append(column >= min_v)
    if max_v is not None:
        filters.append(column <= max_v)


def _build_browse_filters(
    params: ActorBrowseParams, *, id_subquery_sql: str | None = None
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = []
    if params.ids is not None:
        id_list = unique_ids(params.ids)
        if not id_list:
            filters.append(col(Actor.id).is_(None))  # 空集 → 无行
        else:
            filters.append(col(Actor.id).in_(id_list))
    if id_subquery_sql is not None:
        filters.append(col(Actor.id).in_(text(id_subquery_sql)))
    if params.search:
        pattern = contains_pattern(params.search)
        filters.append(
            or_(
                col(Actor.name).ilike(pattern, escape=LIKE_ESCAPE),
                localized_match(NameKind.ACTOR, Actor.name, pattern),  # (fork) 演员中文版
                select(ActorAlias.id)
                .where(
                    col(ActorAlias.actor_id) == col(Actor.id), col(ActorAlias.name).ilike(pattern, escape=LIKE_ESCAPE)
                )
                .exists(),
            )
        )
    filmless = params.filmless_mode
    if filmless != "include":
        # (fork) 隐藏零作品演员. 演员是一等实体, 零作品的不删除, 只在 include_filmless=false 时不列出 (计数与分页随之一致, 因为总数与分页共用这组条件).
        # 列表主查询已 outerjoin MetadataActor, 子查询只关联 Actor, 否则会被自动关联掉 FROM.
        # (fork) 弃置片不算作品: 只演过弃置片的演员按零作品处理.
        has_films = (
            select(MetadataActor.metadata_id)
            .join(Metadata, col(Metadata.id) == col(MetadataActor.metadata_id))
            .where(col(MetadataActor.actor_id) == col(Actor.id), metadata_not_discarded())
            .correlate(Actor)
            .exists()
        )
        filters.append(has_films if filmless == "hide" else ~has_films)
    if params.has_person is True:
        filters.append(_has_person_expr())
    elif params.has_person is False:
        filters.append(~_has_person_expr())
    # (fork) 无信息 / 无头像 / 未知性别: 不限 / 只显示 / 不显示 三态 (与「没有作品」一致)
    if params.no_info == "only":
        filters.append(~_has_person_expr())
    elif params.no_info == "hide":
        filters.append(_has_person_expr())
    user_tag_matches = select_facet_link_ids(
        col(ActorUserTag.actor_id),
        col(ActorUserTag.user_tag_id),
        params.user_tag_ids,
        match_all=params.user_tag_match == "all",
    )
    if user_tag_matches is not None:
        filters.append(col(Actor.id).in_(user_tag_matches))
    # (fork) 旧参数 has_image 与三态 no_image 同时给时以新参数 no_image 为准, 不叠加成互相矛盾的条件
    if params.no_image is None:  # 三态给了就以它为准 (include 也算: 不限); 只有没给时才看旧参数 has_image
        if params.has_image is True:
            filters.append(_has_image_expr())
        elif params.has_image is False:
            filters.append(_no_image_expr())
    elif params.no_image == "hide":
        filters.append(_has_image_expr())
    elif params.no_image == "only":
        filters.append(_no_image_expr())
    if params.overview_translation is not None:
        # 简介翻译状态: 译文记录的原文哈希等于演员当前原文哈希才算「对应」, 与详情同一口径; 在 SQL 里 join, 不带 id 列表.
        match = and_(
            col(ActorOverviewTranslation.actor_id) == col(Actor.id),
            col(ActorOverviewTranslation.source_hash) == col(Actor.overview_hash),
        )
        if params.overview_translation is ActorOverviewFilter.PENDING:
            filters.append(
                and_(
                    col(Actor.overview_hash).is_not(None),
                    ~select(ActorOverviewTranslation.actor_id).where(match).exists(),
                )
            )
        else:
            wanted = OverviewTranslationStatus(params.overview_translation.value)
            filters.append(
                select(ActorOverviewTranslation.actor_id)
                .where(match, col(ActorOverviewTranslation.status) == wanted)
                .exists()
            )
    if params.unknown_gender == "only":
        filters.append(
            col(Actor.gender) == ActorGender.UNKNOWN
        )  # 只看未知性别: 盖过 gender 多选 (含列表页默认带的女演员), 不叠加
    else:
        if params.gender:
            filters.append(col(Actor.gender).in_(list(params.gender)))
        if params.unknown_gender == "hide":
            filters.append(col(Actor.gender) != ActorGender.UNKNOWN)
    _append_comparable_range(filters, col(Actor.birthday), params.birthday_min, params.birthday_max)
    _append_comparable_range(filters, col(Actor.height), params.height_min, params.height_max)
    _append_comparable_range(filters, col(Actor.bust), params.bust_min, params.bust_max)
    _append_comparable_range(filters, col(Actor.waist), params.waist_min, params.waist_max)
    _append_comparable_range(filters, col(Actor.hip), params.hip_min, params.hip_max)
    if params.cup_min is not None or params.cup_max is not None:
        cup_col = func.upper(col(Actor.cup))
        _append_comparable_range(filters, cup_col, params.cup_min, params.cup_max)
    if params.birthplace:
        filters.append(col(Actor.birthplace).ilike(contains_pattern(params.birthplace), escape=LIKE_ESCAPE))
    return filters


async def browse_actors(
    session: AsyncSession, params: ActorBrowseParams, *, id_subquery_sql: str | None = None
) -> tuple[list[ActorBrowseItem], int]:
    """列表行不含简介/别名/源字典."""
    filters = _build_browse_filters(params, id_subquery_sql=id_subquery_sql)

    base = select(Actor)
    for f in filters:
        base = base.where(f)
    total = (await session.exec(select(count()).select_from(base.subquery()))).one() or 0

    count_expr = count(col(Metadata.id))  # (fork) 计数不含弃置片
    stmt = (
        select(Actor, count_expr)
        .outerjoin(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
        .outerjoin(Metadata, (col(Metadata.id) == col(MetadataActor.metadata_id)) & metadata_not_discarded())
        .group_by(col(Actor.id))
        .order_by(_actor_primary_order(params.sort_by, params.order, count_expr=count_expr), col(Actor.id).asc())
        .offset(params.offset)
        .limit(params.limit)
    )
    for f in filters:
        stmt = stmt.where(f)

    rows = (await session.exec(stmt)).all()
    items: list[ActorBrowseItem] = []
    for row in rows:
        actor, cnt = row[0], row[1]
        assert isinstance(actor, Actor)
        assert actor.id is not None
        items.append(
            ActorBrowseItem(
                id=actor.id,
                name=actor.name,
                count=int(cnt or 0),
                gender=actor.gender,
                birthday=actor.birthday,
                birthplace=actor.birthplace,
                height=actor.height,
                bust=actor.bust,
                waist=actor.waist,
                hip=actor.hip,
                cup=actor.cup,
                image_urls=list(actor.image_urls or []),
                updated_at=actor.updated_at,
            )
        )
    return items, int(total)
