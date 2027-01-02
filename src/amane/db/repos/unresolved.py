"""落盘前确认的未决项汇总 (只读): 把各审核表里的待审行按影片归拢, 不另存数据.

每类的来源见 ``UnresolvedKind``. 演员类与分类类 (片商、发行商、系列、导演) 的待审挂在实体上: 挡住挂这个实体的全部影片.
变性 / 伪娘类演员标记 (``performer_flag``) 只是标记, 不进未决项, 不挡落盘.
分类待审只有 1 个名字的 (系列名自检: 片名 / 番号当系列、过短系列名) 只是提示, 不挡落盘; 这类单名提示的处理动作 (清空 / 改名) 以后由界面补.
"""

import contextlib
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import cast

from pydantic import ValidationError
from sqlalchemy import bindparam, func, text
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from ...aggregate.actor_basis import KIND_MANUAL, VOTE_FIELDS, basis_key, encode_basis
from ...aggregate.actor_identity import snapshot_fingerprint
from ...aggregate.actor_unverified import AUTO_UNVERIFIED  # (fork)
from ...crawlers.actor import ActorMetadata
from ...enum_text import enum_text, field_text  # (fork)
from ..alias_films import ALIAS_REVIEW_PREFIX  # (fork)
from ..models import (
    Actor,
    ActorFieldReview,
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    ActorIdentityRecord,
    CostarRecord,
    CostarStatus,
    Director,
    FacetDedupReview,
    FacetDedupSource,
    FacetDedupStatus,
    FacetKind,
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    ImageReview,
    ImageReviewStatus,
    MediaFile,
    Metadata,
    MetadataActor,
    MetadataDirector,
    MetadataTag,
    NfoFieldReview,
    NfoReviewStatus,
    OrganizeGateOverride,
    OrganizeHistory,
    SeriesFolderReview,
    Tag,
    TaskStatus,
    TaskType,
    UnmaskRecord,
    UnresolvedKind,
)
from ..repo_types import _utcnow
from ..series_state import active_names
from .actor_field_reviews import SPLIT_REVIEW_FIELD, ActorFieldReviewDraft, draft_fingerprint
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .review_record import ADOPT_ACTION, REVIEW_ACTOR, reviewing  # (fork)
from .undo import _actor_scrape_running  # (fork)

ALL_KINDS: frozenset[UnresolvedKind] = frozenset(UnresolvedKind)

# 写法查重待审里会挡片的分类 (标签不挡).
_BLOCKING_FACETS = (
    FacetKind.ACTOR,
    FacetKind.STUDIO,
    FacetKind.PUBLISHER,
    FacetKind.SERIES,
    FacetKind.DIRECTOR,
    FacetKind.TAG,
)

_TEMPLATE_COLUMNS = (
    "video_template",
    "link_template",
    "thumb_template",
    "poster_template",
    "fanart_template",
    "extrafanart_template",
    "extrafanart_name_template",
    "nfo_template",
    "trailer_template",
    "subtitle_template",
)
"""媒体库里决定落盘路径的模板列."""
_PLACEHOLDER = re.compile(r"\{\s*([A-Za-z_]+)")
_PLACEHOLDER_FACET = {
    "actor": FacetKind.ACTOR,
    "actors": FacetKind.ACTOR,
    "actress": FacetKind.ACTOR,
    "actresses": FacetKind.ACTOR,
    "studio": FacetKind.STUDIO,
    "publisher": FacetKind.PUBLISHER,
    "series": FacetKind.SERIES,
}
"""路径模板的占位符 -> 它对应的分类 (模板里没有导演 / 标签占位符: 这两类的写法不会进路径)."""


def facets_in_templates(templates: Iterable[str | None]) -> frozenset[FacetKind]:
    """这些路径模板里用到的分类 (按占位符名认, 不写死哪个库用哪个字段)."""
    found: set[FacetKind] = set()
    for template in templates:
        for name in _PLACEHOLDER.findall(template or ""):
            facet = _PLACEHOLDER_FACET.get(name)
            if facet is not None:
                found.add(facet)
    return frozenset(found)


TAB_BY_KIND: dict[UnresolvedKind, str] = {
    UnresolvedKind.NFO_FIELD: "nfo",
    UnresolvedKind.ACTOR_FIELD: "unresolved",
    UnresolvedKind.ACTOR_UNVERIFIED: "unresolved",
    UnresolvedKind.ACTOR_UNSCRAPED: "unresolved",
    UnresolvedKind.TAG_DEDUP: "facetDedup",
    UnresolvedKind.FACET_DEDUP: "facetDedup",
    UnresolvedKind.ACTOR_DUP: "facetDedup",
    UnresolvedKind.UNMASK: "unmask",
    UnresolvedKind.COSTAR: "costars",
    UnresolvedKind.IMAGE: "images",
}
"""每类未决项的处理入口: 审核页的标签键 (演员字段、未核实、未刮削三类没有独立审核页: 前两类在「落盘前确认」里直接确认, 未刮削的等演员刮削完成)."""


class ActorFieldAlreadyResolved(Exception):
    """演员字段待审已经被处理过."""


class ActorScrapeRunning(Exception):
    """(fork) 这位演员正在刮削: 它开跑时读了判定与现值, 跑完整份覆盖, 现在确认会被冲掉."""

    def __init__(self) -> None:
        super().__init__("这位演员的资料正在刮削, 等它跑完再确认 (现在确认会被这次刮削冲掉)")


@dataclass(frozen=True)
class UnresolvedItem:
    kind: UnresolvedKind
    detail: str
    """一句话说明 (字段、演员名、写法等)."""
    ref_id: int | None = None
    """对应审核行 id (``nfo_field_reviews.id`` 等); 跳转时定位到这一条."""
    subject: str | None = None
    """挂在实体上的待审: 演员 / 片商等的名字."""
    split: bool = False
    """(fork) 「可能混了两个人」: 操作是拆开 / 就是一个人."""
    alias_review: bool = False
    """(fork) 按别名认的片: 操作是保留 / 不是她的."""
    key: str = ""
    """按内容定的身份 (放行快照用): 不依赖审核行 id, 重刮 / 重新扫描换了行也认得出是同一个问题; 内容变了 (候选、取值变了) 就是新问题."""

    @property
    def tab(self) -> str:
        return TAB_BY_KIND[self.kind]


def _digest(*parts: object) -> str:
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _norm_name(name: str) -> str:
    return unicodedata.normalize("NFKC", name).strip().casefold()


def item_key(item: UnresolvedItem) -> list[object]:
    """未决项在放行快照里的身份: 类别 + 按内容定的 key (各类的取法见 ``unresolved_items``)."""
    return [item.kind.value, item.key]


@dataclass(frozen=True)
class GateState:
    """一部片的落盘前确认状态: 当前未决项、人工放行记录、放行之后新出现的未决项."""

    items: list[UnresolvedItem]
    override: OrganizeGateOverride | None = None
    new_items: list[UnresolvedItem] = field(default_factory=list)

    @property
    def released(self) -> bool:
        """有未决项, 但已被人工放行 (当前未决项全在放行快照里)."""
        return bool(self.items) and self.override is not None and not self.new_items

    @property
    def blocked(self) -> bool:
        """整理时会被搁置: 有未决项, 且没有被放行 (或放行后又出现了新的)."""
        return bool(self.items) and not self.released


class ReleaseFilter(StrEnum):
    BLOCKED = "blocked"
    """现在会挡落盘的 (含放行后又出现新未决项的)."""
    RELEASED = "released"
    """有未决项但已人工放行的."""


@dataclass
class UnresolvedSummary:
    blocked_films: int = 0
    """有媒体文件、有未决项、整理时会被搁置的影片数 (已人工放行的不算)."""
    released_films: int = 0
    """有未决项、但已人工放行的影片数 (有媒体文件的)."""
    ready_films: int = 0
    """有还没整理过的媒体文件、整理时哪一道门都不会拦的影片数."""
    pending_films: int = 0
    """有还没整理过的媒体文件的影片数; 等于 ``ready_films + held_back_films``."""
    held_back_films: int = 0
    """其中整理时会被拦的 (未决项, 或别的门: ``handlers/organize_preflight.py``)."""
    by_kind: dict[UnresolvedKind, int] = field(default_factory=dict)
    """各类影响的 (有媒体文件的) 影片数."""


_FACET_LABEL = {
    FacetKind.ACTOR: "演员",
    FacetKind.STUDIO: "片商",
    FacetKind.PUBLISHER: "发行商",
    FacetKind.SERIES: "系列",
    FacetKind.DIRECTOR: "导演",
    FacetKind.TAG: "标签",
}


def _actor_field_detail(name: str, row: ActorFieldReview) -> str:
    """演员字段待审的一句话: 候选取值 (各自的来源站) 与库里现值."""
    candidates = "；".join(f"{value} ({'、'.join(sites)})" for value, sites in row.candidates.items())
    kept = "" if row.kept_value in (None, "") else f"; 库里现值: {row.kept_value}"
    reason = f" ({row.reason})" if row.reason else ""
    return f"演员「{name}」的「{field_text(row.field)}」{reason}: 候选 {candidates or '-'}{kept}"


_OPEN_IMAGE = (ImageReviewStatus.PENDING, ImageReviewStatus.PROCESSING)
"""仍挡落盘的封面待审状态: 待审, 以及已认领但还在写影片的."""


def _unmask_pending():
    return (col(UnmaskRecord.superseded_at).is_(None)) & (col(UnmaskRecord.pending) > 0)


def _is_site_id(review: FacetDedupReview) -> bool:
    return review.source in (FacetDedupSource.SITE_ID, FacetDedupSource.CAST_NAME)


@dataclass(frozen=True)
class NonBlockingFacets:
    reviews: int
    by_kind: dict[FacetKind, int]
    film_numbers: list[str]


@dataclass(frozen=True)
class PreflightInputs:
    pending: list[MediaFile]
    """挂着影片、还没整理过的文件, 按 id 升序 (整理的处理顺序). 只读了 ``PENDING_FILE_COLUMNS`` 这几列, 不是完整对象."""
    films: dict[int, Metadata]
    """同上, 只有 ``PENDING_FILM_COLUMNS``; 要别的字段的调用方另取整行."""
    multi_file_films: frozenset[int]
    identity_files: frozenset[int]
    duration_films: frozenset[int]
    series_reviews: dict[int, SeriesFolderReview]
    active_series: frozenset[str]


class UnresolvedRepoMixin(RepositoryMixinBase):
    async def _pending_facet_reviews(
        self, session: AsyncSession, kinds: frozenset[UnresolvedKind]
    ) -> list[FacetDedupReview]:
        if not kinds & {UnresolvedKind.FACET_DEDUP, UnresolvedKind.ACTOR_DUP, UnresolvedKind.TAG_DEDUP}:
            return []
        path_facets = await self._path_facets(session)
        stmt = select(FacetDedupReview).where(
            col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
            col(FacetDedupReview.kind).in_(_BLOCKING_FACETS),
        )
        # 只有 1 个名字的待审是系列名自检的提示 (片名 / 番号当系列、过短), 没有可合并的写法, 不算被挡.
        rows = [
            r
            for r in (await session.exec(stmt)).all()
            if len(r.names) >= 2
            and (path_facets is None or r.kind in path_facets)
            and self._facet_kind(r) in kinds
            and r.source is not FacetDedupSource.LLM_UNDECIDED  # (fork) 问过大模型没有结论的: 进审核页, 不挡落盘
        ]
        return await self._without_noop_merges(session, rows)

    @staticmethod
    async def _path_facets(session: AsyncSession) -> frozenset[FacetKind] | None:
        """媒体库的路径模板里用到的分类; 写法重名只有在这些分类里才挡落盘 (别的分类合并后只改 NFO, 不动文件路径).

        没有任何媒体库时返回 ``None`` (不知道路径怎么写, 照旧全挡). 默认模板 (库里没填) 取 ``VIDEO_TEMPLATE_DEFAULT``."""
        from ..models import Library

        libraries = (await session.exec(select(Library))).all()
        if not libraries:
            return None
        templates: list[str | None] = []
        for library in libraries:
            for column in _TEMPLATE_COLUMNS:
                value = getattr(library, column, None)
                templates.append(str(value) if value else None)
        return facets_in_templates(templates)

    async def _without_noop_merges(
        self, session: AsyncSession, reviews: list[FacetDedupReview]
    ) -> list[FacetDedupReview]:  # (fork)
        """有建议名、且除建议名以外的写法都没有影片挂着的待审: 把它们并进建议名不会改动任何一部片, 不挡落盘.

        (没有建议名的待审、站点 id 核对的演员待审、大模型给的组 (用户可能选没有影片的那一边当标准名, 已落盘的片会被改名) 照旧挡.) 待审行本身还在, 审核页照常能处理."""
        by_facet: dict[FacetKind, list[FacetDedupReview]] = defaultdict(list)
        for review in reviews:
            if (
                review.suggested_canonical
                and review.suggested_canonical in review.names
                and review.source not in (FacetDedupSource.LLM, FacetDedupSource.SITE_ID)
            ):
                by_facet[review.kind].append(review)
        noop: set[int] = set()
        for facet, group in by_facet.items():
            films = await self._facet_entity_films(session, facet, {n for r in group for n in r.names}, None)
            for review in group:
                others = [n for n in review.names if n != review.suggested_canonical]
                if review.id is not None and not any(films.get(n) for n in others):
                    noop.add(review.id)
        return [r for r in reviews if r.id is None or r.id not in noop]

    @staticmethod
    def _facet_kind(review: FacetDedupReview) -> UnresolvedKind:
        if review.kind is FacetKind.TAG:
            return UnresolvedKind.TAG_DEDUP
        if review.kind is FacetKind.ACTOR and _is_site_id(review):
            return UnresolvedKind.ACTOR_DUP
        return UnresolvedKind.FACET_DEDUP

    @staticmethod
    async def _film_facet_names(
        session: AsyncSession, facet: FacetKind, metadata_ids: Collection[int]
    ) -> dict[int, set[str]]:
        """这些影片各自挂的某一类名字 (片商 / 发行商 / 系列 / 演员 / 导演 / 标签)."""
        names: dict[int, set[str]] = defaultdict(set)
        for part in chunks(sorted(metadata_ids)):
            if facet in (FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES):
                column = {
                    FacetKind.STUDIO: Metadata.studio,
                    FacetKind.PUBLISHER: Metadata.publisher,
                    FacetKind.SERIES: Metadata.series,
                }[facet]
                stmt = select(col(Metadata.id), col(column)).where(col(Metadata.id).in_(part))
            elif facet is FacetKind.ACTOR:
                stmt = (
                    select(col(MetadataActor.metadata_id), col(Actor.name))
                    .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
                    .where(col(MetadataActor.metadata_id).in_(part))
                )
            elif facet is FacetKind.TAG:
                stmt = (
                    select(col(MetadataTag.metadata_id), col(Tag.name))
                    .join(Tag, col(Tag.id) == col(MetadataTag.tag_id))
                    .where(col(MetadataTag.metadata_id).in_(part))
                )
            else:
                stmt = (
                    select(col(MetadataDirector.metadata_id), col(Director.name))
                    .join(Director, col(Director.id) == col(MetadataDirector.director_id))
                    .where(col(MetadataDirector.metadata_id).in_(part))
                )
            for metadata_id, name in (await session.exec(stmt)).all():
                if metadata_id is not None and name:
                    names[metadata_id].add(name)
        return names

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
            elif facet is FacetKind.TAG:
                stmt = (
                    select(col(Tag.name), col(MetadataTag.metadata_id))
                    .join(MetadataTag, col(MetadataTag.tag_id) == col(Tag.id))
                    .where(col(Tag.name).in_(part))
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

    @staticmethod
    async def _unscraped_actors(session: AsyncSession, restrict: Collection[int] | None) -> list[tuple[int, int, str]]:
        """还没刮削过演员资料的演员挂的影片: (影片 id, 演员 id, 演员名).

        「刮削过」看 ``Actor.last_scraped_at`` (每次演员刮削结束写入, 成功失败都算, 任务记录被清掉也不丢). 按影片 id
        取时只查这些影片挂的演员, 不扫全表."""
        base = (
            select(col(MetadataActor.metadata_id), col(Actor.id), col(Actor.name))
            .join(Actor, col(Actor.id) == col(MetadataActor.actor_id))
            .where(col(Actor.last_scraped_at).is_(None))
        )
        rows: list[tuple[int, int, str]] = []
        if restrict is None:
            rows = [(m, a, n) for m, a, n in (await session.exec(base)).all() if a is not None]
        else:
            for part in chunks(sorted(restrict)):
                stmt = base.where(col(MetadataActor.metadata_id).in_(part))
                rows.extend((m, a, n) for m, a, n in (await session.exec(stmt)).all() if a is not None)
        return rows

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
                    select(col(ImageReview.metadata_id)).where(col(ImageReview.status).in_(_OPEN_IMAGE)).distinct()
                )
            for kind, unverified in (
                (UnresolvedKind.ACTOR_FIELD, False),
                (UnresolvedKind.ACTOR_UNVERIFIED, True),
            ):
                if kind in wanted:
                    simple[kind] = (
                        select(col(MetadataActor.metadata_id))
                        .join(ActorFieldReview, col(ActorFieldReview.actor_id) == col(MetadataActor.actor_id))
                        .where(
                            col(ActorFieldReview.status) == ActorFieldReviewStatus.PENDING,
                            (col(ActorFieldReview.kind) == ActorFieldReviewKind.UNVERIFIED)
                            if unverified
                            else (col(ActorFieldReview.kind) != ActorFieldReviewKind.UNVERIFIED),
                        )
                        .distinct()
                    )
            for kind, stmt in simple.items():
                ids = set((await session.exec(stmt)).all())
                if ids:
                    result[kind] = ids
            if UnresolvedKind.ACTOR_UNSCRAPED in wanted:
                ids = {m for m, _, _ in await self._unscraped_actors(session, None)}
                if ids:
                    result[UnresolvedKind.ACTOR_UNSCRAPED] = ids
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

    async def unresolved_overview(
        self,
        kinds: Collection[UnresolvedKind] | None,
        *,
        offset: int,
        limit: int,
        release: ReleaseFilter | None = None,
        also_held: Collection[int] = frozenset(),
    ) -> tuple[UnresolvedSummary, list[tuple[int, str, str | None]], int]:
        """汇总与分页的影片 (id、番号、标题; 按番号排序) 一次算出, 未决项只查一遍.

        只算有媒体文件的影片: ``blocked_films`` 是其中有未决项且没被人工放行的, ``released_films`` 是已放行的,
        ``ready_films`` 是还有没整理过的文件且整理不会被搁置的. ``release`` 只留被挡 / 已放行的行.
        ``also_held`` 是被待审项以外的整理门槛拦下的影片 (人工放行管不到它们)."""
        blocked = await self.blocked_metadata_by_kind(kinds)
        async with self._session() as session:
            with_files = set(
                (
                    await session.exec(
                        select(col(MediaFile.metadata_id)).where(col(MediaFile.metadata_id).is_not(None)).distinct()
                    )
                ).all()
            )
            organized_files = set((await session.exec(select(col(OrganizeHistory.media_file_id)))).all())
            pending_files = {
                m
                for m, f in (
                    await session.exec(
                        select(col(MediaFile.metadata_id), col(MediaFile.id)).where(
                            col(MediaFile.metadata_id).is_not(None)
                        )
                    )
                ).all()
                if f not in organized_files
            }
        by_kind = {kind: ids & with_files for kind, ids in blocked.items()}
        by_kind = {kind: ids for kind, ids in by_kind.items() if ids}
        with_items = set().union(*by_kind.values()) if by_kind else set()
        # 只有放行过的片才要逐片比对快照, 其余不查.
        overridden = await self._overridden_ids(with_items)
        states = await self.organize_gate_states(overridden, kinds) if overridden else {}
        released = {m for m, st in states.items() if st.released}
        all_blocked = with_items - released
        by_kind = {kind: ids - released for kind, ids in by_kind.items()}
        by_kind = {kind: ids for kind, ids in by_kind.items() if ids}
        summary = UnresolvedSummary(
            blocked_films=len(all_blocked),
            released_films=len(released),
            ready_films=len(pending_files - all_blocked - set(also_held)),
            pending_films=len(pending_files),
            held_back_films=len(pending_files & (all_blocked | set(also_held))),
            by_kind={kind: len(ids) for kind, ids in by_kind.items()},
        )
        shown = {None: with_items, ReleaseFilter.BLOCKED: all_blocked, ReleaseFilter.RELEASED: released}[release]
        rows: list[tuple[int, str, str | None]] = []
        async with self._session() as session:
            for part in chunks(sorted(shown)):
                stmt = select(col(Metadata.id), col(Metadata.number), col(Metadata.title)).where(
                    col(Metadata.id).in_(part)
                )
                rows.extend((i, n, t) for i, n, t in (await session.exec(stmt)).all() if i is not None)
        rows.sort(key=lambda r: (r[1].lower(), r[0]))
        return summary, rows[offset : offset + limit], len(rows)

    async def nonblocking_facet_reviews(self, kinds: Collection[UnresolvedKind] | None) -> NonBlockingFacets:
        """待审的写法 / 同一人里现在不挡整理的: 条数, 以及合并后会改到名字 (NFO 随之过期要重写) 的影片."""
        wanted = ALL_KINDS if kinds is None else frozenset(kinds)
        async with self._session() as session:
            blocking = {r.id for r in await self._pending_facet_reviews(session, wanted)}
            stmt = select(FacetDedupReview).where(
                col(FacetDedupReview.status) == FacetDedupStatus.PENDING,
                col(FacetDedupReview.kind).in_(_BLOCKING_FACETS),
            )
            rows = [r for r in (await session.exec(stmt)).all() if len(r.names) >= 2 and r.id not in blocking]
            renamed: dict[FacetKind, set[str]] = defaultdict(set)
            for review in rows:
                keep = review.suggested_canonical if review.suggested_canonical in review.names else None
                renamed[review.kind].update(n for n in review.names if n != keep)
            films: set[int] = set()
            for facet, names in renamed.items():
                for ids in (await self._facet_entity_films(session, facet, names, None)).values():
                    films |= ids
            with_files = set((await session.exec(select(col(MediaFile.metadata_id)).distinct())).all())
            films &= with_files
            numbers: list[str] = []
            for part in chunks(sorted(films)):
                numbers.extend(
                    (await session.exec(select(col(Metadata.number)).where(col(Metadata.id).in_(part)))).all()
                )
        by_kind: dict[FacetKind, int] = defaultdict(int)
        for review in rows:
            by_kind[review.kind] += 1
        return NonBlockingFacets(len(rows), dict(by_kind), sorted(numbers))

    async def preflight_inputs(self) -> PreflightInputs:
        """整库推演整理门槛要用的行, 一次读出. 只取用得到的列: 整行要解析站点快照等大段 JSON, 全库上万部要几十秒."""
        organized = select(col(OrganizeHistory.media_file_id)).where(
            col(OrganizeHistory.media_file_id) == col(MediaFile.id)
        )
        waiting = [col(MediaFile.metadata_id).is_not(None), ~organized.exists()]
        async with self._session() as session:
            file_stmt = (
                select(  # type: ignore[call-overload]  # ty: ignore[no-matching-overload]  # 标注只到 4 列
                    col(MediaFile.id),
                    col(MediaFile.metadata_id),
                    col(MediaFile.library_id),
                    col(MediaFile.path),
                    col(MediaFile.number),
                )
                .where(*waiting)
                .order_by(col(MediaFile.id))
            )
            pending = cast("list[MediaFile]", list((await session.exec(file_stmt)).all()))
            film_stmt = select(  # type: ignore[call-overload]  # ty: ignore[no-matching-overload]
                col(Metadata.id),
                col(Metadata.number),
                col(Metadata.series),
                col(Metadata.studio),
                col(Metadata.publisher),
                col(Metadata.release),
                col(Metadata.actors),
                col(Metadata.content_type),
            ).where(col(Metadata.id).in_(select(col(MediaFile.metadata_id)).where(*waiting)))
            films = {row.id: cast("Metadata", row) for row in (await session.exec(film_stmt)).all()}
            count_stmt = (
                select(col(MediaFile.metadata_id))
                .where(col(MediaFile.metadata_id).is_not(None))
                .group_by(col(MediaFile.metadata_id))
                .having(func.count() > 1)
            )
            multi = frozenset(m for m in (await session.exec(count_stmt)).all() if m is not None)
            identity = select(IdentityReview.media_file_id, IdentityReview.metadata_id, IdentityReview.kind).where(
                col(IdentityReview.status) == IdentityReviewStatus.PENDING
            )
            reviews = (await session.exec(identity)).all()
            series_reviews = {r.media_file_id: r for r in (await session.exec(select(SeriesFolderReview))).all()}
            active = await active_names(session)
        return PreflightInputs(
            pending=pending,
            films=films,
            multi_file_films=multi,
            identity_files=frozenset(f for f, _, kind in reviews if kind is IdentityReviewKind.NFO),
            duration_films=frozenset(m for _, m, kind in reviews if kind is IdentityReviewKind.DURATION),
            series_reviews=series_reviews,
            active_series=active,
        )

    async def _overridden_ids(self, metadata_ids: Collection[int]) -> set[int]:
        found: set[int] = set()
        async with self._session() as session:
            for part in chunks(sorted(metadata_ids)):
                stmt = select(col(OrganizeGateOverride.metadata_id)).where(
                    col(OrganizeGateOverride.metadata_id).in_(part)
                )
                found.update((await session.exec(stmt)).all())
        return found

    async def organize_gate_states(
        self, metadata_ids: Iterable[int], kinds: Collection[UnresolvedKind] | None = None
    ) -> dict[int, GateState]:
        """这些影片的落盘前确认状态 (没有未决项也没放行记录的片不出现); 门槛、列表、补排整理都用它."""
        ids = sorted(set(metadata_ids))
        if not ids:
            return {}
        items = await self.unresolved_items(ids, kinds)
        overrides: dict[int, OrganizeGateOverride] = {}
        async with self._session() as session:
            for part in chunks(ids):
                stmt = select(OrganizeGateOverride).where(col(OrganizeGateOverride.metadata_id).in_(part))
                for row in (await session.exec(stmt)).all():
                    overrides[row.metadata_id] = row
        states: dict[int, GateState] = {}
        for metadata_id in set(items) | set(overrides):
            current = items.get(metadata_id, [])
            override = overrides.get(metadata_id)
            if override is None:
                new: list[UnresolvedItem] = []
            else:
                known = {tuple(k) for k in override.snapshot}
                new = [i for i in current if tuple(item_key(i)) not in known]
            states[metadata_id] = GateState(current, override, new)
        return states

    async def release_organize_gate(
        self, metadata_ids: Iterable[int], kinds: Collection[UnresolvedKind] | None, note: str = ""
    ) -> tuple[list[int], list[int]]:
        """人工放行: 给有未决项的片记下放行快照 (已放行过的换成新快照). 返回 (放行的, 跳过的: 没有未决项或影片不存在)."""
        ids = sorted(set(metadata_ids))
        async with self._write_session() as session:
            await acquire_write_lock(session)
            items = await self.unresolved_items(ids, kinds)  # 锁里取: 快照记的是落库时的未决项
            released = [i for i in ids if items.get(i)]
            now = _utcnow()
            for metadata_id in released:
                row = (
                    await session.exec(
                        select(OrganizeGateOverride).where(col(OrganizeGateOverride.metadata_id) == metadata_id)
                    )
                ).first()
                if row is None:
                    row = OrganizeGateOverride(metadata_id=metadata_id)
                row.snapshot = [item_key(i) for i in items[metadata_id]]
                row.note = note
                row.created_at = now
                session.add(row)
            await session.commit()
        return released, [i for i in ids if i not in set(released)]

    async def unrelease_organize_gate(self, metadata_id: int) -> bool:
        """撤销放行; 没有放行记录返回 False."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (
                await session.exec(
                    select(OrganizeGateOverride).where(col(OrganizeGateOverride.metadata_id) == metadata_id)
                )
            ).first()
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
            return True

    async def unresolved_summary(self, kinds: Collection[UnresolvedKind] | None = None) -> UnresolvedSummary:
        return (await self.unresolved_overview(kinds, offset=0, limit=0))[0]

    async def page_unresolved_metadata(
        self, kinds: Collection[UnresolvedKind] | None, *, offset: int, limit: int
    ) -> tuple[list[tuple[int, str, str | None]], int]:
        _, rows, total = await self.unresolved_overview(kinds, offset=offset, limit=limit)
        return rows, total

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
                                f"旧 NFO 与网上的「{enum_text(row.field)}」不一致, 待人工选择",
                                ref_id=row.id,
                                subject=row.field.value,
                                key=f"{row.field.value}|{_digest(row.nfo_value)}|{_digest(row.online_value)}",
                            )
                        )
            if UnresolvedKind.UNMASK in wanted:
                for part in chunks(ids):
                    stmt = select(UnmaskRecord).where(col(UnmaskRecord.metadata_id).in_(part), _unmask_pending())
                    for row in (await session.exec(stmt)).all():
                        found[row.metadata_id].append(
                            UnresolvedItem(
                                UnresolvedKind.UNMASK,
                                f"「{enum_text(row.field)}」有 {row.pending} 处打码字词待审",
                                ref_id=row.id,
                                subject=row.field.value,
                                key=f"{row.field.value}|{row.original_hash or _digest(row.original)}|"
                                + ",".join(
                                    f"{sp.get('start')}-{sp.get('end')}"
                                    for sp in sorted(row.spans, key=lambda x: (x.get("start", 0), x.get("end", 0)))
                                    if sp.get("status") == "review"
                                ),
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
                                key=_norm_name(row.name),
                            )
                        )
            if UnresolvedKind.IMAGE in wanted:
                for part in chunks(ids):
                    stmt = select(ImageReview).where(
                        col(ImageReview.metadata_id).in_(part), col(ImageReview.status).in_(_OPEN_IMAGE)
                    )
                    for row in (await session.exec(stmt)).all():
                        found[row.metadata_id].append(
                            UnresolvedItem(
                                UnresolvedKind.IMAGE,
                                row.reason or "封面待审",
                                ref_id=row.id,
                                key=f"{row.kind.value}|{row.fingerprint}",
                            )
                        )
            if wanted & {UnresolvedKind.ACTOR_FIELD, UnresolvedKind.ACTOR_UNVERIFIED}:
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
                        kind = (
                            UnresolvedKind.ACTOR_UNVERIFIED
                            if row.kind is ActorFieldReviewKind.UNVERIFIED
                            else UnresolvedKind.ACTOR_FIELD
                        )
                        if kind in wanted:
                            fingerprint = row.fingerprint or draft_fingerprint(
                                ActorFieldReviewDraft(row.field, row.kind, row.candidates, row.kept_value, row.reason)
                            )
                            found[metadata_id].append(
                                UnresolvedItem(
                                    kind,
                                    _actor_field_detail(name, row),
                                    ref_id=row.id,
                                    subject=name,
                                    key=f"{row.actor_id}|{row.field}|{row.kind.value}|{fingerprint}",
                                    split=row.field == SPLIT_REVIEW_FIELD,  # (fork)
                                    alias_review=row.field.startswith(ALIAS_REVIEW_PREFIX),  # (fork)
                                )
                            )
            if UnresolvedKind.ACTOR_UNSCRAPED in wanted:
                for metadata_id, actor_id, name in await self._unscraped_actors(session, ids):
                    found[metadata_id].append(
                        UnresolvedItem(
                            UnresolvedKind.ACTOR_UNSCRAPED,
                            f"演员「{name}」还没刮削过演员资料",
                            subject=name,
                            key=str(actor_id),
                        )
                    )
            by_facet: dict[FacetKind, list[FacetDedupReview]] = defaultdict(list)
            for review in await self._pending_facet_reviews(session, wanted):
                by_facet[review.kind].append(review)
            for facet, reviews in by_facet.items():
                # 方向反过来: 只取这些影片自己挂的名字, 再对待审里的写法, 不按全部待审的名字去找影片.
                film_names = await self._film_facet_names(session, facet, ids)
                for review in reviews:
                    kind = self._facet_kind(review)
                    if kind is UnresolvedKind.ACTOR_DUP:  # 站点 id 核对: 按演员 id 集合认 (同名也不混)
                        actor_rows = (
                            await session.exec(select(col(Actor.id)).where(col(Actor.name).in_(review.names)))
                        ).all()
                        review_key = ",".join(str(i) for i in sorted(i for i in actor_rows if i is not None))
                    else:
                        review_key = f"{facet.value}|" + "\x1f".join(sorted(review.names))
                    label = "疑似同一人" if kind is UnresolvedKind.ACTOR_DUP else f"{_FACET_LABEL[facet]}写法查重"
                    for metadata_id, names in film_names.items():
                        hit = [n for n in review.names if n in names]
                        if hit:
                            found[metadata_id].append(
                                UnresolvedItem(
                                    kind,
                                    f"{label}待审: {' / '.join(review.names)}",
                                    ref_id=review.id,
                                    subject=hit[0],
                                    key=review_key,
                                )
                            )
        return dict(found)

    async def set_actor_data_exhausted(self, actor_id: int, exhausted: bool) -> bool:
        """记下 / 清掉「各站已查、来源没有资料」 (``Actor.data_exhausted_at``). 状态没变不写 (已有时间的保持原时间, 满期重判由调用方决定); 演员不存在返回 False."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return False
            if exhausted and actor.data_exhausted_at is None:
                actor.data_exhausted_at = _utcnow()
            elif not exhausted and actor.data_exhausted_at is not None:
                actor.data_exhausted_at = None
            else:
                return True
            session.add(actor)
            await session.commit()
            return True

    async def mark_actor_scraped(self, actor_id: int) -> bool:
        """演员刮削结束 (成功失败都算) 时记下时间; 演员不存在返回 False."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            actor = await session.get(Actor, actor_id)
            if actor is None:
                return False
            actor.last_scraped_at = _utcnow()
            session.add(actor)
            await session.commit()
            return True

    async def organize_candidates_of_actor(self, actor_id: int) -> list[MediaFile]:
        """挂着这个演员、还没整理过、且上次整理因「待审项待处理」被挡下的视频文件 (补排整理用)."""
        async with self._session() as session:
            films = set(
                (
                    await session.exec(
                        select(col(MetadataActor.metadata_id)).where(col(MetadataActor.actor_id) == actor_id)
                    )
                ).all()
            )
            files: list[MediaFile] = []
            for part in chunks(sorted(films)):
                stmt = select(MediaFile).where(col(MediaFile.metadata_id).in_(part))
                files.extend((await session.exec(stmt)).all())
            return await self._held_unorganized(session, files)

    async def organize_candidates_held(self) -> list[MediaFile]:
        """全库: 还没整理过、且上次整理因「待审项待处理」被挡下的视频文件 (用户点「重新整理已放行的片」用)."""
        async with self._session() as session:
            conn = await session.connection()
            rows = await conn.execute(
                text(
                    "SELECT DISTINCT json_extract(je.value, '$.path') FROM tasks t, json_each(t.result, '$.conflicts') je "
                    "WHERE t.type = :type AND json_extract(je.value, '$.reason') = 'unresolved_reviews'"
                ),
                {"type": TaskType.ORGANIZE.name},
            )
            paths = [r[0] for r in rows.all() if r[0]]
            files: list[MediaFile] = []
            for part in chunks(paths):
                stmt = select(MediaFile).where(col(MediaFile.path).in_(part), col(MediaFile.metadata_id).is_not(None))
                files.extend((await session.exec(stmt)).all())
            return await self._held_unorganized(session, files)

    async def organize_held_by_identity(self) -> list[tuple[MediaFile, dict[str, object]]]:
        """(fork) 还没整理过、且最后一次整理因身份 / 片长待审被挡下的文件, 带那次整理的载荷.

        之后又有整理任务点名过这个文件 (排队、在跑、取消、失败), 或做过测试模式撤回的不算: 用户的意思可能已经变了.
        """
        async with self._session() as session:
            conn = await session.connection()
            held: dict[str, tuple[int, str, str]] = {}
            rows = await conn.execute(
                text(
                    "SELECT t.id, t.status, t.payload, json_extract(je.value, '$.path') "
                    "FROM tasks t, json_each(t.result, '$.conflicts') je "
                    "WHERE t.type = :type AND json_extract(je.value, '$.reason') = 'identity_unconfirmed' ORDER BY t.id"
                ),
                {"type": TaskType.ORGANIZE.name},
            )
            for task_id, status, payload, path in rows.all():
                if path:
                    held[path] = (int(task_id), str(status), payload or "{}")
            files: list[MediaFile] = []
            for part in chunks(sorted(held)):
                stmt = select(MediaFile).where(col(MediaFile.path).in_(part), col(MediaFile.metadata_id).is_not(None))
                files.extend((await session.exec(stmt)).all())
            organized: set[int] = set()
            later: dict[int, int] = {}
            named = text(
                "SELECT je.value, max(t.id) FROM tasks t, json_each(t.payload, '$.media_file_ids') je "
                "WHERE t.type = :type AND je.value IN :ids GROUP BY je.value"
            ).bindparams(bindparam("ids", expanding=True))
            for part in chunks([f.id for f in files if f.id is not None]):
                stmt = select(col(OrganizeHistory.media_file_id)).where(col(OrganizeHistory.media_file_id).in_(part))
                organized.update((await session.exec(stmt)).all())
                for file_id, task_id in (
                    await conn.execute(named, {"type": TaskType.ORGANIZE.name, "ids": part})
                ).all():
                    later[int(file_id)] = int(task_id)
            undo = (
                await conn.execute(
                    text("SELECT max(id) FROM tasks WHERE type = :type"), {"type": TaskType.TEST_MODE_UNDO.name}
                )
            ).scalar()
        out: list[tuple[MediaFile, dict[str, object]]] = []
        for file in files:
            task_id, status, payload = held[file.path]
            if file.id is None or file.id in organized or status != TaskStatus.DONE.name:
                continue
            if later.get(file.id, 0) > task_id or (undo or 0) > task_id:
                continue
            out.append((file, json.loads(payload)))
        return out

    @staticmethod
    async def _held_unorganized(session: AsyncSession, files: list[MediaFile]) -> list[MediaFile]:
        """``files`` 里没整理过 (看 ``organize_history``) 且上次整理因 ``unresolved_reviews`` 被挡下 (看 ORGANIZE 任务结果) 的."""
        if not files:
            return []
        done: set[int] = set()
        for part in chunks([f.id for f in files if f.id is not None]):
            done.update(
                (
                    await session.exec(
                        select(col(OrganizeHistory.media_file_id)).where(col(OrganizeHistory.media_file_id).in_(part))
                    )
                ).all()
            )
        files = [f for f in files if f.id not in done]
        blocked: set[str] = set()
        conn = await session.connection()
        stmt = text(
            "SELECT DISTINCT json_extract(je.value, '$.path') FROM tasks t, json_each(t.result, '$.conflicts') je "
            "WHERE t.type = :type AND json_extract(je.value, '$.reason') = 'unresolved_reviews' "
            "AND json_extract(je.value, '$.path') IN :paths"
        ).bindparams(bindparam("paths", expanding=True))
        for part in chunks([f.path for f in files]):
            rows = await conn.execute(stmt, {"type": TaskType.ORGANIZE.name, "paths": part})
            blocked.update(r[0] for r in rows.all())
        return [f for f in files if f.path in blocked]

    async def resolve_actor_field_review(
        self, review_id: int, resolution: str = "kept", *, batch: str | None = None
    ) -> ActorFieldReview | None:
        """人工确认「保留库里现值」: 待审行结案并记下结论与时间 (之后的演员刮削候选没变就不重开).

        不存在返回 ``None``; 已经不是待审抛 ``ActorFieldAlreadyResolved`` (并发重复点击在写事务里判, 不重复写)."""
        async with self._write_session() as session, reviewing(session, REVIEW_ACTOR, batch=batch) as keep:  # (fork)
            await acquire_write_lock(session)
            row = await session.get(ActorFieldReview, review_id)
            if row is None:
                return None
            if row.status is not ActorFieldReviewStatus.PENDING:
                raise ActorFieldAlreadyResolved(review_id)
            actor = await session.get(Actor, row.actor_id)
            basis = actor is not None and row.field in VOTE_FIELDS and getattr(actor, row.field, None) not in (None, "")
            # (fork) 只有「用户保留现值」会写依据, 在跑的刮削按开跑时读到的 field_sources 整份写回; 拆分结案不写依据, 不拦
            if basis and resolution == "kept" and await _actor_scrape_running(session, row.actor_id):
                raise ActorScrapeRunning
            await keep.watch("actor_field_reviews", review_id)
            await keep.watch("actors", row.actor_id)
            now = _utcnow()
            if not row.fingerprint:  # 旧行没有指纹: 按这一行当前的候选当场算出来存上, 之后候选变了才会重开
                row.fingerprint = draft_fingerprint(
                    ActorFieldReviewDraft(row.field, row.kind, row.candidates, row.kept_value, row.reason)
                )
            row.status = ActorFieldReviewStatus.RESOLVED
            row.resolution = resolution
            row.resolved_at = now
            row.updated_at = now
            session.add(row)
            if basis:
                assert actor is not None
                # 用户确认保留的库内现值 = 人工审定: 记依据, 之后的表决里它算一票 (aggregate.actor_basis, Q207)
                sources = dict(actor.field_sources or {})
                sources[basis_key(row.field)] = encode_basis(
                    KIND_MANUAL, sources.get(row.field) or "", getattr(actor, row.field)
                )
                actor.field_sources = sources
                session.add(actor)
            name = actor.name if actor is not None else row.actor_id
            await keep.commit(f"演员待审保留现值: {name} {field_text(row.field)}", "actors", row.actor_id)  # (fork)
            await session.refresh(row)
            return row

    async def adopt_actor_source(self, review_id: int, *, batch: str | None = None) -> ActorFieldReview | None:
        """(fork) 人工 / 建议批量确认「这个站点页面就是这个演员」(演员资料来源待审的「是同一人」): 与 ``resolve_actor_field_review`` 对称的另一个方向.

        待审行结案 (``resolution='adopted'``); 这个站的身份判定记 ``accepted`` 并带 ``detail['adopted']`` 标记 (之后每次演员刮削按它认, 不会被
        重判成未采用, 见 ``resolve_site_results`` 的 ``adopted_sites``), 页面作品表对库里影片零重合 (``foreign``) 的判定不能靠它翻过来.
        不是来源待审 (``source:`` 开头) 抛 ``ValueError``; 不存在返回 ``None``; 已处理抛 ``ActorFieldAlreadyResolved``. 之后要排一次演员刮削 (按缓存) 才会并进字段."""
        async with (
            self._write_session() as session,
            reviewing(session, REVIEW_ACTOR, batch=batch, action=ADOPT_ACTION) as keep,  # (fork)
        ):
            await acquire_write_lock(session)
            row = await session.get(ActorFieldReview, review_id)
            if row is None:
                return None
            # (fork) 程序按规则结掉的, 用户认得出是她时照样能采用
            if row.status is not ActorFieldReviewStatus.PENDING and row.resolution not in AUTO_UNVERIFIED:
                raise ActorFieldAlreadyResolved(review_id)
            if not row.field.startswith("source:"):
                raise ValueError("只有演员资料来源待审可以确认是同一人")
            site = row.field.partition(":")[2]
            record = (
                await session.exec(
                    select(ActorIdentityRecord).where(
                        col(ActorIdentityRecord.actor_id) == row.actor_id, col(ActorIdentityRecord.site) == site
                    )
                )
            ).first()
            if record is not None and record.status == "foreign":
                raise ValueError("这个站的页面作品与库里影片零重合, 不能确认是同一人")
            if await _actor_scrape_running(session, row.actor_id):  # (fork)
                raise ActorScrapeRunning
            await keep.watch("actor_field_reviews", review_id)
            await keep.watch("actors", row.actor_id)
            now = _utcnow()
            if record is not None:
                record.status = "accepted"
                record.reason = "人工确认页面就是这个演员"
                detail = {**record.detail, "adopted": True}
                actor = await session.get(Actor, row.actor_id)
                snapshot = (actor.raw or {}).get(site) if actor is not None else None
                if isinstance(snapshot, dict):
                    # 记下确认时的页面快照指纹: 之后页面内容变了, 这次确认失效 (见 handlers.actor_scrape)
                    with contextlib.suppress(ValidationError):
                        detail["adopted_fingerprint"] = snapshot_fingerprint(ActorMetadata.model_validate(snapshot))
                record.detail = detail
                record.assessed_at = now
                session.add(record)
            if not row.fingerprint:
                row.fingerprint = draft_fingerprint(
                    ActorFieldReviewDraft(row.field, row.kind, row.candidates, row.kept_value, row.reason)
                )
            row.status = ActorFieldReviewStatus.RESOLVED
            row.resolution = "adopted"
            row.resolved_at = now
            row.updated_at = now
            session.add(row)
            await keep.commit(f"演员待审采用: 演员 {row.actor_id} {site}", "actors", row.actor_id)  # (fork)
            await session.refresh(row)
            return row


__all__ = [
    "ALL_KINDS",
    "TAB_BY_KIND",
    "ActorFieldAlreadyResolved",
    "ActorScrapeRunning",
    "GateState",
    "ReleaseFilter",
    "UnresolvedItem",
    "UnresolvedRepoMixin",
    "UnresolvedSummary",
]
