"""落盘前确认的未决项汇总 (只读): 把各审核表里的待审行按影片归拢, 不另存数据.

每类的来源见 ``UnresolvedKind``. 演员类与分类类 (片商、发行商、系列、导演) 的待审挂在实体上: 挡住挂这个实体的全部影片.
标签的写法查重不挡落盘 (标签量大且写法差异不影响片子本身).
"""

from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ..models import (
    Actor,
    ActorFieldReview,
    ActorFieldReviewStatus,
    CostarRecord,
    CostarStatus,
    Director,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    ImageReview,
    ImageReviewStatus,
    MediaFile,
    Metadata,
    MetadataActor,
    MetadataDirector,
    NfoFieldReview,
    NfoReviewStatus,
    UnmaskRecord,
    UnresolvedKind,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks

ALL_KINDS: frozenset[UnresolvedKind] = frozenset(UnresolvedKind)

# 写法查重待审里会挡片的分类 (标签不挡).
_BLOCKING_FACETS = (FacetKind.ACTOR, FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES, FacetKind.DIRECTOR)

TAB_BY_KIND: dict[UnresolvedKind, str] = {
    UnresolvedKind.NFO_FIELD: "nfo",
    UnresolvedKind.ACTOR_FIELD: "unresolved",
    UnresolvedKind.FACET_DEDUP: "facetDedup",
    UnresolvedKind.ACTOR_DUP: "facetDedup",
    UnresolvedKind.UNMASK: "unmask",
    UnresolvedKind.COSTAR: "costars",
    UnresolvedKind.IMAGE: "images",
}
"""每类未决项的处理入口: 审核页的标签键 (``actor_field`` 暂无独立审核页, 在「落盘前确认」里直接确认)."""


@dataclass(frozen=True)
class UnresolvedItem:
    kind: UnresolvedKind
    detail: str
    """一句话说明 (字段、演员名、写法等)."""
    ref_id: int | None = None
    """对应审核行 id (``nfo_field_reviews.id`` 等); 跳转时定位到这一条."""
    subject: str | None = None
    """挂在实体上的待审: 演员 / 片商等的名字."""

    @property
    def tab(self) -> str:
        return TAB_BY_KIND[self.kind]


@dataclass
class UnresolvedSummary:
    blocked_films: int = 0
    ready_films: int = 0
    """有媒体文件、没有未决项的影片数."""
    by_kind: dict[UnresolvedKind, int] = field(default_factory=dict)
    """各类影响的影片数."""


def _unmask_pending():
    return (col(UnmaskRecord.superseded_at).is_(None)) & (col(UnmaskRecord.pending) > 0)


def _is_site_id(review: FacetDedupReview) -> bool:
    return review.source is FacetDedupSource.SITE_ID


class UnresolvedRepoMixin(RepositoryMixinBase):
    async def _pending_facet_reviews(
        self, session: AsyncSession, kinds: Collection[UnresolvedKind]
    ) -> list[FacetDedupReview]:
        wanted: list[FacetDedupReview] = []
        if UnresolvedKind.FACET_DEDUP not in kinds and UnresolvedKind.ACTOR_DUP not in kinds:
            return wanted
        stmt = select(FacetDedupReview).where(
            col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
            col(FacetDedupReview.kind).in_(_BLOCKING_FACETS),
        )
        for review in (await session.exec(stmt)).all():
            kind = UnresolvedKind.ACTOR_DUP if _is_site_id(review) else UnresolvedKind.FACET_DEDUP
            if kind in kinds:
                wanted.append(review)
        return wanted

    @staticmethod
    def _facet_kind(review: FacetDedupReview) -> UnresolvedKind:
        return UnresolvedKind.ACTOR_DUP if _is_site_id(review) else UnresolvedKind.FACET_DEDUP

    async def _facet_entity_films(
        self,
        session: AsyncSession,
        facet: FacetKind,
        names: Collection[str],
        restrict: Collection[int] | None,
    ) -> dict[str, set[int]]:
        """分类下这些名字挂的影片 id (``restrict`` 非空时只看这些影片)."""
        found: dict[str, set[int]] = defaultdict(set)
        name_list = sorted(set(names))
        if not name_list:
            return found
        for part in chunks(name_list):
            if facet in (FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES):
                column = {
                    FacetKind.STUDIO: Metadata.studio,
                    FacetKind.PUBLISHER: Metadata.publisher,
                    FacetKind.SERIES: Metadata.series,
                }[facet]
                stmt = select(col(column), col(Metadata.id)).where(col(column).in_(part))
            elif facet is FacetKind.ACTOR:
                stmt = (
                    select(col(Actor.name), col(MetadataActor.metadata_id))
                    .join(MetadataActor, col(MetadataActor.actor_id) == col(Actor.id))
                    .where(col(Actor.name).in_(part))
                )
            else:
                stmt = (
                    select(col(Director.name), col(MetadataDirector.metadata_id))
                    .join(MetadataDirector, col(MetadataDirector.director_id) == col(Director.id))
                    .where(col(Director.name).in_(part))
                )
            for name, metadata_id in (await session.exec(stmt)).all():
                if name is not None and metadata_id is not None and (restrict is None or metadata_id in restrict):
                    found[name].add(metadata_id)
        return found

    async def blocked_metadata_by_kind(
        self, kinds: Collection[UnresolvedKind] | None = None
    ) -> dict[UnresolvedKind, set[int]]:
        """每类未决项影响的影片 id 集合 (只含非空的类)."""
        wanted = ALL_KINDS if kinds is None else frozenset(kinds)
        result: dict[UnresolvedKind, set[int]] = {}
        async with self._session() as session:
            simple: dict[UnresolvedKind, SelectOfScalar[int]] = {}
            if UnresolvedKind.NFO_FIELD in wanted:
                simple[UnresolvedKind.NFO_FIELD] = (
                    select(col(NfoFieldReview.metadata_id))
                    .where(col(NfoFieldReview.status) == NfoReviewStatus.PENDING)
                    .distinct()
                )
            if UnresolvedKind.UNMASK in wanted:
                simple[UnresolvedKind.UNMASK] = select(col(UnmaskRecord.metadata_id)).where(_unmask_pending())
            if UnresolvedKind.COSTAR in wanted:
                simple[UnresolvedKind.COSTAR] = (
                    select(col(CostarRecord.metadata_id))
                    .where(col(CostarRecord.status) == CostarStatus.PENDING)
                    .distinct()
                )
            if UnresolvedKind.IMAGE in wanted:
                simple[UnresolvedKind.IMAGE] = (
                    select(col(ImageReview.metadata_id))
                    .where(col(ImageReview.status) == ImageReviewStatus.PENDING)
                    .distinct()
                )
            if UnresolvedKind.ACTOR_FIELD in wanted:
                simple[UnresolvedKind.ACTOR_FIELD] = (
                    select(col(MetadataActor.metadata_id))
                    .join(ActorFieldReview, col(ActorFieldReview.actor_id) == col(MetadataActor.actor_id))
                    .where(col(ActorFieldReview.status) == ActorFieldReviewStatus.PENDING)
                    .distinct()
                )
            for kind, stmt in simple.items():
                ids = set((await session.exec(stmt)).all())
                if ids:
                    result[kind] = ids
            by_facet: dict[FacetKind, list[FacetDedupReview]] = defaultdict(list)
            for review in await self._pending_facet_reviews(session, wanted):
                by_facet[review.kind].append(review)
            for facet, reviews in by_facet.items():
                films = await self._facet_entity_films(session, facet, {n for r in reviews for n in r.names}, None)
                for review in reviews:
                    ids = set().union(*(films.get(n, set()) for n in review.names))
                    if ids:
                        result.setdefault(self._facet_kind(review), set()).update(ids)
        return result

    async def unresolved_summary(self, kinds: Collection[UnresolvedKind] | None = None) -> UnresolvedSummary:
        blocked = await self.blocked_metadata_by_kind(kinds)
        all_blocked = set().union(*blocked.values()) if blocked else set()
        async with self._session() as session:
            with_files = set(
                (
                    await session.exec(
                        select(col(MediaFile.metadata_id)).where(col(MediaFile.metadata_id).is_not(None)).distinct()
                    )
                ).all()
            )
        return UnresolvedSummary(
            blocked_films=len(all_blocked),
            ready_films=len(with_files - all_blocked),
            by_kind={kind: len(ids) for kind, ids in blocked.items()},
        )

    async def page_unresolved_metadata(
        self, kinds: Collection[UnresolvedKind] | None, *, offset: int, limit: int
    ) -> tuple[list[tuple[int, str, str | None]], int]:
        """有未决项的影片 (id、番号、标题), 按番号排序; 返回本页与总数."""
        blocked = await self.blocked_metadata_by_kind(kinds)
        ids = sorted(set().union(*blocked.values())) if blocked else []
        if not ids:
            return [], 0
        rows: list[tuple[int, str, str | None]] = []
        async with self._session() as session:
            for part in chunks(ids):
                stmt = select(col(Metadata.id), col(Metadata.number), col(Metadata.title)).where(
                    col(Metadata.id).in_(part)
                )
                rows.extend((i, n, t) for i, n, t in (await session.exec(stmt)).all() if i is not None)
        rows.sort(key=lambda r: (r[1].lower(), r[0]))
        return rows[offset : offset + limit], len(rows)

    async def unresolved_items(
        self, metadata_ids: Iterable[int], kinds: Collection[UnresolvedKind] | None = None
    ) -> dict[int, list[UnresolvedItem]]:
        """这些影片各自的未决项 (没有的不出现在结果里); 整批一次查, 不按片发查询."""
        wanted = ALL_KINDS if kinds is None else frozenset(kinds)
        ids = sorted(set(metadata_ids))
        found: dict[int, list[UnresolvedItem]] = defaultdict(list)
        if not ids or not wanted:
            return {}
        async with self._session() as session:
            idset = set(ids)
            if UnresolvedKind.NFO_FIELD in wanted:
                for part in chunks(ids):
                    stmt = select(NfoFieldReview).where(
                        col(NfoFieldReview.metadata_id).in_(part),
                        col(NfoFieldReview.status) == NfoReviewStatus.PENDING,
                    )
                    for row in (await session.exec(stmt)).all():
                        found[row.metadata_id].append(
                            UnresolvedItem(
                                UnresolvedKind.NFO_FIELD,
                                f"旧 NFO 与网上的「{row.field.value}」不一致, 待人工选择",
                                ref_id=row.id,
                                subject=row.field.value,
                            )
                        )
            if UnresolvedKind.UNMASK in wanted:
                for part in chunks(ids):
                    stmt = select(UnmaskRecord).where(col(UnmaskRecord.metadata_id).in_(part), _unmask_pending())
                    for row in (await session.exec(stmt)).all():
                        found[row.metadata_id].append(
                            UnresolvedItem(
                                UnresolvedKind.UNMASK,
                                f"「{row.field.value}」有 {row.pending} 处打码字词待审",
                                ref_id=row.id,
                                subject=row.field.value,
                            )
                        )
            if UnresolvedKind.COSTAR in wanted:
                for part in chunks(ids):
                    stmt = select(CostarRecord).where(
                        col(CostarRecord.metadata_id).in_(part), col(CostarRecord.status) == CostarStatus.PENDING
                    )
                    for row in (await session.exec(stmt)).all():
                        found[row.metadata_id].append(
                            UnresolvedItem(
                                UnresolvedKind.COSTAR,
                                f"共演「{row.name}」待确认是否补进名单",
                                ref_id=row.id,
                                subject=row.name,
                            )
                        )
            if UnresolvedKind.IMAGE in wanted:
                for part in chunks(ids):
                    stmt = select(ImageReview).where(
                        col(ImageReview.metadata_id).in_(part), col(ImageReview.status) == ImageReviewStatus.PENDING
                    )
                    for row in (await session.exec(stmt)).all():
                        found[row.metadata_id].append(
                            UnresolvedItem(UnresolvedKind.IMAGE, row.reason or "封面待审", ref_id=row.id)
                        )
            if UnresolvedKind.ACTOR_FIELD in wanted:
                for part in chunks(ids):
                    stmt = (
                        select(col(MetadataActor.metadata_id), ActorFieldReview, col(Actor.name))
                        .join(ActorFieldReview, col(ActorFieldReview.actor_id) == col(MetadataActor.actor_id))
                        .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
                        .where(
                            col(MetadataActor.metadata_id).in_(part),
                            col(ActorFieldReview.status) == ActorFieldReviewStatus.PENDING,
                        )
                    )
                    for metadata_id, row, name in (await session.exec(stmt)).all():
                        found[metadata_id].append(
                            UnresolvedItem(
                                UnresolvedKind.ACTOR_FIELD,
                                f"演员「{name}」的「{row.field}」取值待审" + (f": {row.reason}" if row.reason else ""),
                                ref_id=row.id,
                                subject=name,
                            )
                        )
            by_facet: dict[FacetKind, list[FacetDedupReview]] = defaultdict(list)
            for review in await self._pending_facet_reviews(session, wanted):
                by_facet[review.kind].append(review)
            for facet, reviews in by_facet.items():
                films = await self._facet_entity_films(session, facet, {n for r in reviews for n in r.names}, idset)
                for review in reviews:
                    hit_films: dict[int, list[str]] = defaultdict(list)
                    for name in review.names:
                        for metadata_id in films.get(name, ()):
                            hit_films[metadata_id].append(name)
                    kind = self._facet_kind(review)
                    label = "疑似同一人" if kind is UnresolvedKind.ACTOR_DUP else f"{facet.value}写法查重"
                    for metadata_id, hit_names in hit_films.items():
                        found[metadata_id].append(
                            UnresolvedItem(
                                kind,
                                f"{label}待审: {' / '.join(review.names)}",
                                ref_id=review.id,
                                subject=hit_names[0],
                            )
                        )
        return dict(found)

    async def resolve_actor_field_review(self, review_id: int) -> ActorFieldReview | None:
        """人工确认「保留库里现值」: 待审行结案 (之后的演员刮削不再重开已处理的行)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(ActorFieldReview, review_id)
            if row is None:
                return None
            row.status = ActorFieldReviewStatus.RESOLVED
            row.updated_at = _utcnow()
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row


__all__ = ["ALL_KINDS", "TAB_BY_KIND", "UnresolvedItem", "UnresolvedRepoMixin", "UnresolvedSummary"]
