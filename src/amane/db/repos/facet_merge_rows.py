"""(fork) 分类合并前存下实体整行, 撤销时照原样放回: 编号、收藏、系列激活时间与清单关联.

合并删掉来源实体行 (清单关联随级联一起删), 又把收藏、激活时间带到目标上; 只按名字建回的话编号变了、收藏丢了.
演员有自己的整行存档 (``actor_merge_archive.py``), 这里只管影片分类.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import FAVORITE_FACET_ENTITIES, FacetKind, Metadata, Series, SeriesCatalogLink
from ..repo_types import FacetEntityRows, MetadataFacetChange
from .facet_helpers import LINK_FACETS, SCALAR_FACETS


async def capture_entity_rows(
    session: AsyncSession, kind: FacetKind, target_id: int, source_ids: set[int]
) -> FacetEntityRows | None:
    """合并 (含改名) 之前调用."""
    model = FAVORITE_FACET_ENTITIES.get(kind)
    if model is None:
        return None
    target = await session.get(model, target_id)
    if target is None:
        return None
    rows = FacetEntityRows(target=target.model_dump(mode="json"))
    for source_id in sorted(source_ids):
        if (source := await session.get(model, source_id)) is not None:
            rows.sources.append(source.model_dump(mode="json"))
    if kind == FacetKind.SERIES:
        for series_id in (target_id, *sorted(source_ids)):
            if (link := await session.get(SeriesCatalogLink, series_id)) is not None:
                rows.links.append(link.model_dump(mode="json"))
    return rows


async def record_target_link(session: AsyncSession, rows: FacetEntityRows, target_id: int) -> None:
    """合并之后调用: 记下目标的清单关联变成了什么, 撤销时只收回还是这个值的."""
    link = await session.get(SeriesCatalogLink, target_id)
    rows.target_link_after = link.model_dump(mode="json") if link is not None else None


async def restore_source_rows(
    session: AsyncSession, kind: FacetKind, rows: FacetEntityRows, changes: Sequence[MetadataFacetChange]
) -> None:
    """改回影片**之前**调用: 来源实体按原行建回 (原编号被占才换新的); 改过名的实体没别的影片在用就改回原名."""
    model = FAVORITE_FACET_ENTITIES[kind]
    target = await session.get(model, rows.target["id"])
    old_name = rows.target["name"]
    if (
        target is not None
        and target.name != old_name
        and (await session.exec(select(model).where(col(model.name) == old_name))).first() is None
        and not await _used_elsewhere(session, kind, target.id, target.name, {c.metadata_id for c in changes})
    ):
        target.name = old_name
        session.add(target)
        await session.flush()
    for row in rows.sources:
        if (await session.exec(select(model).where(col(model.name) == row["name"]))).first() is not None:
            continue
        values = dict(row)
        if await session.get(model, values["id"]) is not None:
            values.pop("id")
        session.add(model.model_validate(values))
        await session.flush()


async def _used_elsewhere(
    session: AsyncSession, kind: FacetKind, entity_id: int | None, name: str, reverting: set[int]
) -> bool:
    """除了马上要改回去的影片, 还有没有别的影片在用它."""
    if kind in SCALAR_FACETS:
        column = SCALAR_FACETS[kind].meta_col
        query = select(SCALAR_FACETS[kind].meta_col.class_.id).where(column == name)
    else:
        spec = LINK_FACETS[kind]
        query = select(spec.link.metadata_id).where(col(spec.link_fk) == entity_id)
    return any(found not in reverting for found in (await session.exec(query)).all())


async def restore_entity_marks(session: AsyncSession, kind: FacetKind, rows: FacetEntityRows) -> None:
    """改回影片**之后**调用: 收藏、激活时间、清单关联照合并前; 合并后又被改过的不动."""
    model = FAVORITE_FACET_ENTITIES[kind]
    ids: dict[int, int] = {}
    for row in (rows.target, *rows.sources):
        entity = (await session.exec(select(model).where(col(model.name) == row["name"]))).first()
        if entity is None or entity.id is None:
            continue
        ids[row["id"]] = entity.id
        saved = model.model_validate(row)
        if row is rows.target:
            # 目标: 只收回合并带过去的
            if not saved.is_favorite and any(source["is_favorite"] for source in rows.sources):
                entity.is_favorite = False
            if isinstance(entity, Series) and isinstance(saved, Series) and saved.activated_at is None:
                # 带过来的, 或只因为合并凑够了两部才激活的
                carried = {Series.model_validate(s).activated_at for s in rows.sources} - {None}
                if _naive(entity.activated_at) in {_naive(stamp) for stamp in carried} or (
                    await _live_films(session, entity.name) < 2
                ):
                    entity.activated_at = None
        else:
            entity.is_favorite = saved.is_favorite
            if isinstance(entity, Series) and isinstance(saved, Series) and saved.activated_at is not None:
                entity.activated_at = saved.activated_at
            entity.created_at = saved.created_at
        session.add(entity)
        await session.flush()
        # 时间戳由写入事件维护, 放回后直接写列, 免得又被刷成现在.
        await session.exec(
            model.__table__.update()  # type: ignore[attr-defined]
            .where(model.__table__.c.id == entity.id)  # type: ignore[attr-defined]
            .values(updated_at=func.coalesce(saved.updated_at, model.__table__.c.updated_at))  # type: ignore[attr-defined]
        )
        session.expire(entity)
    if kind == FacetKind.SERIES:
        await _restore_links(session, rows, ids)


async def _live_films(session: AsyncSession, series: str) -> int:
    query = select(Metadata.id).where(col(Metadata.series) == series, col(Metadata.discarded_at).is_(None))
    return len((await session.exec(query)).all())


def _naive(stamp: Any) -> Any:
    return stamp.replace(tzinfo=None) if stamp is not None else None


async def _restore_links(session: AsyncSession, rows: FacetEntityRows, ids: dict[int, int]) -> None:
    target_id = ids.get(rows.target["id"])
    before = {link["series_id"]: link for link in rows.links}
    if target_id is not None:
        current = await session.get(SeriesCatalogLink, target_id)
        after = rows.target_link_after
        if current is not None and after is not None and current.catalog_id == after["catalog_id"]:
            old = before.get(rows.target["id"])
            if old is None:
                await session.delete(current)
            else:
                for key, value in SeriesCatalogLink.model_validate({**old, "series_id": target_id}):
                    setattr(current, key, value)
                session.add(current)
            await session.flush()
    for old_id, link in before.items():
        new_id = ids.get(old_id)
        if old_id == rows.target["id"] or new_id is None or await session.get(SeriesCatalogLink, new_id):
            continue
        session.add(SeriesCatalogLink.model_validate({**link, "series_id": new_id}))
    await session.flush()
