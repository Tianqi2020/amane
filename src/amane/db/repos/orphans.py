"""孤儿分类实体: 没有任何影片引用、且用户没动过的标签 / 演员 / 导演 / 制作商 / 发行商 / 系列.

只在维护接口里使用 (``api/routes/maintenance.py``); 查找与删除共用同一套判定, 删除在写事务内重新判定一遍.
用户标签 (``UserTag``) 是用户自建的, 不在范围内.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import (
    Actor,
    ActorAlias,
    ActorUserTag,
    Director,
    FacetDedupReview,
    FacetKind,
    FacetRule,
    Metadata,
    MetadataActor,
    MetadataDirector,
    MetadataTag,
    Publisher,
    Series,
    SeriesCatalogLink,
    Studio,
    Tag,
    Task,
    TaskType,
)
from .base import RepositoryMixinBase, acquire_write_lock, chunks

ORPHAN_KINDS: Final[tuple[FacetKind, ...]] = (
    FacetKind.TAG,
    FacetKind.ACTOR,
    FacetKind.DIRECTOR,
    FacetKind.STUDIO,
    FacetKind.PUBLISHER,
    FacetKind.SERIES,
)

type _Entity = Actor | Director | Tag | Studio | Publisher | Series

_ENTITY: Final[dict[FacetKind, type[_Entity]]] = {
    FacetKind.ACTOR: Actor,
    FacetKind.DIRECTOR: Director,
    FacetKind.TAG: Tag,
    FacetKind.STUDIO: Studio,
    FacetKind.PUBLISHER: Publisher,
    FacetKind.SERIES: Series,
}

_LINK_FK = {
    FacetKind.ACTOR: MetadataActor.actor_id,
    FacetKind.DIRECTOR: MetadataDirector.director_id,
    FacetKind.TAG: MetadataTag.tag_id,
}

PROTECT_FAVORITE: Final = "favorite"
PROTECT_FACET_RULE: Final = "facet_rule"
PROTECT_DEDUP_REVIEW: Final = "facet_dedup_review"
PROTECT_USER_TAG: Final = "user_tag"
PROTECT_LOCKED: Final = "locked_fields"
PROTECT_ALIASES: Final = "aliases"
PROTECT_PUSHED: Final = "actor_push"


@dataclass(frozen=True, slots=True)
class OrphanEntity:
    id: int
    name: str


@dataclass(slots=True)
class OrphanKindScan:
    """一类实体的扫描结果: ``items`` 是可删的孤儿; ``protected`` 是没有影片引用但因用户动过而保留的, 按原因计数 (一个实体可有多个原因)."""

    kind: FacetKind
    items: list[OrphanEntity] = field(default_factory=list)
    unreferenced: int = 0
    protected: dict[str, int] = field(default_factory=dict)


async def _referenced_names(session: AsyncSession) -> dict[FacetKind, set[str]]:
    """影片上真值列里出现的名字 (演员 / 导演 / 标签是 JSON 列表, 制作商 / 发行商 / 系列是标量)."""
    names: dict[FacetKind, set[str]] = {kind: set() for kind in ORPHAN_KINDS}
    for kind, column in (
        (FacetKind.ACTOR, Metadata.actors),
        (FacetKind.DIRECTOR, Metadata.directors),
        (FacetKind.TAG, Metadata.tags),
    ):
        for values in (await session.exec(select(col(column)))).all():
            names[kind].update(n for n in values or [] if isinstance(n, str))
    for kind, column in (
        (FacetKind.STUDIO, Metadata.studio),
        (FacetKind.PUBLISHER, Metadata.publisher),
        (FacetKind.SERIES, Metadata.series),
    ):
        names[kind].update(
            n
            for n in ((await session.exec(select(col(column)).where(col(column).is_not(None)))).all())
            if isinstance(n, str)
        )
    names[FacetKind.STUDIO].discard("")
    names[FacetKind.PUBLISHER].discard("")
    names[FacetKind.SERIES].discard("")
    return names


async def _rule_and_review_names(session: AsyncSession) -> tuple[dict[FacetKind, set[str]], dict[FacetKind, set[str]]]:
    """分类规则 (别名 / 屏蔽) 与重名查重记录里出现过的名字, 按种类."""
    rule_names: dict[FacetKind, set[str]] = {}
    for kind, source, target in (
        await session.exec(select(col(FacetRule.kind), col(FacetRule.source_name), col(FacetRule.target_name)))
    ).all():
        bucket = rule_names.setdefault(kind, set())
        bucket.add(source)
        if target:
            bucket.add(target)
    review_names: dict[FacetKind, set[str]] = {}
    review_rows = await session.exec(
        select(
            col(FacetDedupReview.kind),
            col(FacetDedupReview.names),
            col(FacetDedupReview.suggested_canonical),
            col(FacetDedupReview.decided_canonical),
        )
    )
    for kind, names, suggested, decided in review_rows.all():
        bucket = review_names.setdefault(kind, set())
        bucket.update(n for n in names or [] if isinstance(n, str))
        bucket.update(n for n in (suggested, decided) if n)
    return rule_names, review_names


async def _pushed_actor_ids(session: AsyncSession) -> set[int]:
    """演员推送任务载荷里明确列出的演员 id (推送全部演员的不算单个演员被动过)."""
    ids: set[int] = set()
    rows = await session.exec(select(col(Task.payload)).where(col(Task.type) == TaskType.ACTOR_PUSH))
    for payload in rows.all():
        raw = (payload or {}).get("actor_ids")
        if isinstance(raw, list):
            ids.update(i for i in raw if isinstance(i, int))
    return ids


def _bump(scan: OrphanKindScan, reason: str) -> None:
    scan.protected[reason] = scan.protected.get(reason, 0) + 1


async def scan_orphans(session: AsyncSession, kinds: Iterable[FacetKind]) -> list[OrphanKindScan]:
    """按 ``kinds`` 顺序返回各类扫描结果.

    「被影片引用」= 关联表有行, 或名字出现在任一影片的真值列里 (演员的别名也算); 二者有一即保留.
    「用户动过」(任一成立即保留, 拿不准一律算动过):
    - 收藏 (``is_favorite``): 导演 / 标签 / 制作商 / 发行商 / 系列;
    - 出现在分类规则 (``FacetRule`` 的源名或目标名) 或重名查重记录 (``FacetDedupReview``) 里: 全部种类;
    - 演员: 挂过用户标签 (``ActorUserTag``)、有锁定字段 (手动改过人物字段 / 头像都会加锁)、有别名行
      (别名行不区分来源, 手动与刮削写入无从分辨)、被明确列入某个演员推送任务.
    """
    wanted = [kind for kind in ORPHAN_KINDS if kind in set(kinds)]
    referenced = await _referenced_names(session)
    rule_names, review_names = await _rule_and_review_names(session)
    pushed = await _pushed_actor_ids(session) if FacetKind.ACTOR in wanted else set()
    results: list[OrphanKindScan] = []
    for kind in wanted:
        scan = OrphanKindScan(kind=kind)
        results.append(scan)
        model = _ENTITY[kind]
        linked: set[int] = set()
        if kind in _LINK_FK:
            linked = set((await session.exec(select(_LINK_FK[kind]).distinct())).all())
        alias_of: dict[int, list[str]] = {}
        user_tagged: set[int] = set()
        if kind is FacetKind.ACTOR:
            for actor_id, alias in (await session.exec(select(col(ActorAlias.actor_id), col(ActorAlias.name)))).all():
                alias_of.setdefault(actor_id, []).append(alias)
            user_tagged = set((await session.exec(select(ActorUserTag.actor_id).distinct())).all())
        for entity in (await session.exec(select(model).order_by(col(model.id)))).all():
            if entity.id is None:
                continue
            if entity.id in linked or entity.name in referenced[kind]:
                continue
            if kind is FacetKind.ACTOR and any(a in referenced[kind] for a in alias_of.get(entity.id, [])):
                continue
            scan.unreferenced += 1
            reasons: list[str] = []
            if getattr(entity, "is_favorite", False):
                reasons.append(PROTECT_FAVORITE)
            if entity.name in rule_names.get(kind, ()):
                reasons.append(PROTECT_FACET_RULE)
            if entity.name in review_names.get(kind, ()):
                reasons.append(PROTECT_DEDUP_REVIEW)
            if isinstance(entity, Actor):
                if entity.id in user_tagged:
                    reasons.append(PROTECT_USER_TAG)
                if entity.locked_fields:
                    reasons.append(PROTECT_LOCKED)
                if entity.id in alias_of:
                    reasons.append(PROTECT_ALIASES)
                if entity.id in pushed:
                    reasons.append(PROTECT_PUSHED)
            if reasons:
                for reason in reasons:
                    _bump(scan, reason)
                continue
            scan.items.append(OrphanEntity(id=entity.id, name=entity.name))
    return results


class OrphansRepoMixin(RepositoryMixinBase):
    async def find_orphan_facets(self, kinds: Iterable[FacetKind] = ORPHAN_KINDS) -> list[OrphanKindScan]:
        """只读扫描; 不改库."""
        async with self._session() as session:
            return await scan_orphans(session, kinds)

    async def delete_orphan_facets(self, kinds: Iterable[FacetKind] = ORPHAN_KINDS) -> dict[FacetKind, int]:
        """单个写事务内重新扫描并删除孤儿 (含别名行 / 系列清单关联等附属行); 返回每类删除数.

        图片: 演员头像只存 URL (``image_urls``), 本地缓存在 ``Resource`` 按 URL 共享, 现有的删除分类路径也不回收它, 这里同样不动.
        """
        deleted: dict[FacetKind, int] = {}
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for scan in await scan_orphans(session, kinds):
                ids = [item.id for item in scan.items]
                model = _ENTITY[scan.kind]
                for chunk in chunks(ids):
                    if scan.kind is FacetKind.ACTOR:
                        await session.exec(sqla_delete(ActorAlias).where(col(ActorAlias.actor_id).in_(chunk)))
                        await session.exec(sqla_delete(ActorUserTag).where(col(ActorUserTag.actor_id).in_(chunk)))
                    elif scan.kind is FacetKind.SERIES:
                        await session.exec(
                            sqla_delete(SeriesCatalogLink).where(col(SeriesCatalogLink.series_id).in_(chunk))
                        )
                    await session.exec(sqla_delete(model).where(col(model.id).in_(chunk)))
                deleted[scan.kind] = len(ids)
            await session.commit()
        return deleted
