"""(fork) 「锁住未改」: 用户锁住而「统一写法」没改的影片, 列出来, 用户确认后强行改 (要求清单 A-18).

清单按需计算 (内存里套一遍现在的分类规则、逐片结论与演员别名, 与库里的值比), 不建表.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...lineage.guard import lineage_entry
from ..facet_rules import RulesByKind, facet_field_values
from ..models import FacetKind, Metadata
from ..repo_types import MetadataFacetChange, _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .facet_helpers import (
    LINK_FACETS,
    _adopted_link_names,
    _ensure_scalar_entities,
    _load_facet_values_by_ids,
    _rebuild_link_projections,
    _write_facet_values,
    apply_facet_rules_in_memory,
    clean_actor_names,
    load_all_rules,
)
from .facet_locks import FACET_LOCK_COLUMN, user_locked_facets


async def _unified_names(
    session: AsyncSession, meta: Metadata, kind: FacetKind, rules_by_kind: RulesByKind
) -> list[str]:
    """不看用户锁时, 这部片这一分类现在会被统一成什么; 只读."""
    probe = Metadata(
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
    if kind == FacetKind.ACTOR:
        probe.actors = await clean_actor_names(session, probe, None, rules_by_kind, dry_run=True)
    await apply_facet_rules_in_memory(session, probe, rules_by_kind, written=FACET_LOCK_COLUMN.values())
    return facet_field_values(probe).names(kind)


async def _pending(
    session: AsyncSession, kind: FacetKind, ids: Sequence[int] | None = None
) -> list[tuple[str, MetadataFacetChange]]:
    """``(番号, 改动)``; ``before`` 是库里现值, ``after`` 是统一写法会改成的值."""
    column = FACET_LOCK_COLUMN[kind]
    locked = sorted(mid for mid, fields in (await user_locked_facets(session, ids)).items() if column in fields)
    if not locked:
        return []
    rules_by_kind = await load_all_rules(session)
    out: list[tuple[str, MetadataFacetChange]] = []
    for chunk in chunks(locked):
        for meta in (await session.exec(select(Metadata).where(col(Metadata.id).in_(chunk)))).all():
            assert meta.id is not None
            before = facet_field_values(meta).names(kind)
            after = await _unified_names(session, meta, kind, rules_by_kind)
            if before and after != before:
                out.append((meta.number, MetadataFacetChange(metadata_id=meta.id, before=before, after=after)))
    return sorted(out, key=lambda item: (item[0], item[1].metadata_id))


class LockedPendingRepoMixin(RepositoryMixinBase):
    async def list_locked_pending(self, kind: FacetKind) -> list[tuple[str, MetadataFacetChange]]:
        async with self._session() as session:
            return await _pending(session, kind)

    @lineage_entry("facet_rewrite", decided_by="user")
    async def apply_locked_pending(
        self, kind: FacetKind, confirmed: Sequence[MetadataFacetChange]
    ) -> list[MetadataFacetChange]:
        """用户确认过的那些强行改 (锁本身不动); 返回实际改了的.

        只改确认时看到的改动: 库里的值或会改成的值已经变了的不改.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            now_pending = {
                change.metadata_id: change
                for _number, change in await _pending(session, kind, [c.metadata_id for c in confirmed])
            }
            todo = {c.metadata_id: c for c in confirmed if now_pending.get(c.metadata_id) == c}
            if not todo:
                return []
            current = await _load_facet_values_by_ids(session, list(todo))
            rewrites = [(mid, current[mid], current[mid].with_names(kind, todo[mid].after)) for mid in todo]
            await _write_facet_values(session, rewrites, _utcnow())
            if kind in LINK_FACETS:
                spec = LINK_FACETS[kind]
                rows = [(mid, after.names(kind)) for mid, _before, after in rewrites]
                await _rebuild_link_projections(
                    session, spec, rows, alias_names=await _adopted_link_names(session, spec, rows)
                )
            await _ensure_scalar_entities(session, rewrites)
            await session.commit()
        return list(todo.values())
