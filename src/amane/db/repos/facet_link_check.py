"""(fork) 名单 / 标签文字与关联行对不上的影片: 只读找出来, 不改 (改法要先认别名规则, 不能按旧名新建实体).

合并分类后, 锁住的片文字仍是旧名、关联行指向合并后的实体, 是正常状态 (旧名由别名解释).
"""

from dataclasses import dataclass

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import (
    Actor,
    ActorAlias,
    Director,
    FacetKind,
    FacetRule,
    FacetRuleAction,
    Metadata,
    MetadataActor,
    MetadataDirector,
    MetadataTag,
    Tag,
)
from .facet_helpers import normalize_names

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
    """只读. 对不上指: 关联着一个文字里没有的实体 (它的别名在文字里不算), 或文字里的名字有同名实体却没关联
    (它的别名已经由别的关联实体认下的不算). 别名 = 演员别名行, 以及分类规则里指向它的 ALIAS 来源名."""
    aliases: dict[int, set[str]] = {}
    for actor_id, name in (await session.exec(select(col(ActorAlias.actor_id), col(ActorAlias.name)))).all():
        aliases.setdefault(actor_id, set()).add(name)
    found: list[FacetLinkMismatch] = []
    for kind, entity, link, link_fk, column in _LINKS:
        names = dict((await session.exec(select(col(entity.id), col(entity.name)))).all())
        known = set(names.values())
        ids = {name: entity_id for entity_id, name in names.items() if entity_id is not None}
        other: dict[int, set[str]] = {}
        if kind is FacetKind.ACTOR:
            other = {actor_id: set(found_names) for actor_id, found_names in aliases.items()}
        rules = select(col(FacetRule.source_name), col(FacetRule.target_name)).where(
            col(FacetRule.kind) == kind, col(FacetRule.action) == FacetRuleAction.ALIAS
        )
        for source, target in (await session.exec(rules)).all():
            if target in ids:
                other.setdefault(ids[target], set()).add(source)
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
            explained = {names.get(i) for i in linked}.union(*(other.get(i, set()) for i in linked))
            extra = any(names.get(i) not in wanted and not (other.get(i, set()) & wanted) for i in linked)
            if extra or (wanted & known) - explained:
                found.append(
                    FacetLinkMismatch(metadata_id, number, kind, listed, [names.get(i, f"#{i}") for i in linked])
                )
    return found
