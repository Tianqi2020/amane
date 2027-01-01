"""(fork) 名单 / 标签文字与关联行对不上的影片: 找出来, 按文字重建关联行.

合并分类后撤销时, 锁住的片 (或按别名挂着的片) 关联行没改回来, 会停在合并后的实体上.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...lineage.guard import lineage_entry
from ..models import Actor, ActorAlias, Director, FacetKind, Metadata, MetadataActor, MetadataDirector, MetadataTag, Tag
from .base import chunks
from .facet_helpers import LINK_FACETS, _adopted_link_names, _rebuild_link_projections, normalize_names

_LINKS = (
    (FacetKind.ACTOR, Actor, MetadataActor, col(MetadataActor.actor_id), "actors"),
    (FacetKind.DIRECTOR, Director, MetadataDirector, col(MetadataDirector.director_id), "directors"),
    (FacetKind.TAG, Tag, MetadataTag, col(MetadataTag.tag_id), "tags"),
)


@dataclass(frozen=True, slots=True)
class FacetLinkMismatch:
    metadata_id: int
    number: str
    kind: FacetKind
    listed: list[str]
    """影片文字里的名字 (以它为准)."""
    linked: list[str]
    """现在关联着的实体名."""


async def find_facet_link_mismatches(session: AsyncSession) -> list[FacetLinkMismatch]:
    """只读. 对不上指: 关联着一个文字里没有的实体 (演员的别名在文字里不算), 或文字里的名字有同名实体却没关联
    (它的别名已经由别的关联实体认下的不算)."""
    aliases: dict[int, set[str]] = {}
    for actor_id, name in (await session.exec(select(col(ActorAlias.actor_id), col(ActorAlias.name)))).all():
        aliases.setdefault(actor_id, set()).add(name)
    found: list[FacetLinkMismatch] = []
    for kind, entity, link, link_fk, column in _LINKS:
        names = dict((await session.exec(select(col(entity.id), col(entity.name)))).all())
        known = set(names.values())
        links: dict[int, list[int]] = {}
        for metadata_id, entity_id in (
            await session.exec(select(col(link.metadata_id), link_fk).order_by(col(link.position)))
        ).all():
            links.setdefault(metadata_id, []).append(entity_id)
        rows = await session.exec(select(col(Metadata.id), col(Metadata.number), getattr(Metadata, column)))
        for metadata_id, number, value in rows.all():
            if metadata_id is None:
                continue
            listed = normalize_names(value)
            wanted = set(listed)
            linked = links.get(metadata_id, [])
            other = aliases if kind is FacetKind.ACTOR else {}
            explained = {names.get(i) for i in linked}.union(*(other.get(i, set()) for i in linked))
            extra = any(names.get(i) not in wanted and not (other.get(i, set()) & wanted) for i in linked)
            if extra or (wanted & known) - explained:
                found.append(
                    FacetLinkMismatch(metadata_id, number, kind, listed, [names.get(i, f"#{i}") for i in linked])
                )
    return found


@lineage_entry("actor_relink")
async def rebuild_facet_links(session: AsyncSession, mismatches: Sequence[FacetLinkMismatch]) -> None:
    """按影片文字重建这些片的关联行 (文字不动). 须在写事务内调用."""
    for kind, *_ in _LINKS:
        spec = LINK_FACETS[kind]
        films = [m for m in mismatches if m.kind is kind]
        for chunk in chunks([m.metadata_id for m in films]):
            picked = set(chunk)
            rows = [(m.metadata_id, m.listed) for m in films if m.metadata_id in picked]
            await _rebuild_link_projections(
                session, spec, rows, alias_names=await _adopted_link_names(session, spec, rows)
            )
