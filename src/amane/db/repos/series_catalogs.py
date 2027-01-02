"""系列补全清单: 清单与作品的读写, 以及按番号现算的「有视频 / 只有资料 / 没有」状态."""

import asyncio
import heapq
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from operator import itemgetter
from typing import Any

from sqlalchemy import case
from sqlalchemy import select as sa_select
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, exists, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from ...compilation.numbers import number_key as compilation_key  # (fork)
from ...crawlers.editions import parse_cid  # (fork)
from ...crawlers.models import SeriesWork
from ...crawlers.series_facets import (
    WorkFormat,
    WorkSource,
    chosen,
    format_counts,
    shown,
    source_counts,
    work_format,
    work_sources,
)
from ...crawlers.series_facts import WorkFact, sort_release  # (fork)
from ...crawlers.series_numbers import (
    group_same_work,
    has_japanese,
    keeps_named_cast,
    merge_columns,
    normalize_works,
    number_key,
    pick_primary,
    preferred_title,
)
from ...crawlers.work_editions import (
    CatalogEntry,
    Edition,
    classify_editions,
    edition_bases,
    editions_of,
    other_edition_numbers,
)
from ...crawlers.work_number import canonical_number, repair_number
from ...enums import SiteName
from ...javlibrary_sync.codes import fold_key
from ...undo import recording  # (fork)
from ..models import (
    MediaFile,
    Metadata,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    SeriesCatalogWork,
    SeriesKindSource,
    SeriesWorkKind,
    SeriesWorkStatus,
    metadata_not_discarded,
    metadata_number_matches,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock, chunks
from .ownership import owned_evidence
from .series_catalog_links import (
    FOREIGN_LINK_ERROR,
    FilmCatalogMatch,
    LinkPruneReport,
    SeriesLinkEvidence,
    catalog_by_films,
    foreign_basis,
    foreign_reason,
    link_evidence,
    merged_series_ids,
    prune_links,
    reopen_foreign,
)
from .series_summary_rows import SUMMARY_COLUMNS, SummaryWork, summary_work  # (fork)
from .series_unlisted import is_unlisted, site_listing, unlisted_works  # (fork)
from .series_work_numbers import LibrarySpellings, load_library_spellings, rename_work, unique_by_key


@dataclass(frozen=True)
class SeriesRef:
    id: int
    name: str


@dataclass(frozen=True)
class SeriesProgress:
    """(fork) 本地系列在补全清单上的进度, 「N/X 部」: 两个数数的是同一批正片, 所以 ``owned <= total``."""

    owned: int
    """拥有的正片数: 正片本身或它的任一限定版等其它形态拥有就算 1 (拥有的判定见 ``ownership.py``)."""
    total: int


@dataclass(frozen=True)
class LibraryTitle:
    """(fork) 片库里同番号的一部没弃置的影片."""

    title: str | None
    release: str | None
    actors: list[str]


@dataclass(frozen=True)
class SeriesTitleGap:
    """(fork) 标题没有日文的清单作品, 与片库里的同番号影片."""

    work: SeriesCatalogWork
    library: list[LibraryTitle]


@dataclass(frozen=True)
class SeriesTitleFill:
    """(fork) 给一部清单作品补的内容; ``None`` / 空是不改."""

    work_id: int
    title: str | None = None
    actors: list[str] = field(default_factory=list)
    replace_actors: bool = False
    """已有的名单也换掉 (缺省只补空的)."""


@dataclass(frozen=True)
class SeriesWorkRow:
    work: SeriesCatalogWork
    status: SeriesWorkStatus
    limited: bool = False
    """其它发行形态 (FANZA 限定版 / 蓝光 / DOD / 限定套装等, 见 ``work_editions``): 不计入各类计数."""
    edition: Edition | None = None
    """是 ``edition.base`` 的其它发行形态时给出; 基础番号也在清单里时页面把它归到基础作品名下."""
    other_editions: tuple[tuple[SeriesCatalogWork, Edition], ...] = ()
    """本作品 (作为基础番号) 的其它发行形态, 供展示."""
    format: WorkFormat = WorkFormat.FLAT
    """(fork) 画面形态 (``crawlers/series_facets.py``)."""
    sources: frozenset[WorkSource] = frozenset({WorkSource.DMM})
    """(fork) 出现过这部作品的网站系列一览."""
    unlisted: bool = False
    """(fork) 网站一览里没有, 是片库按影片自己的系列补进来的 (``series_unlisted.py``)."""


@dataclass(frozen=True)
class CatalogFacet[E: StrEnum]:
    """(fork) 清单的一个筛选维度 (画面形态或来源网站) 与这次显示哪些项."""

    counts: dict[E, int]
    """各项的正片部数 (清单只有非正片时按全部作品数), 只列出现过的项."""
    shown: frozenset[E]
    chosen: bool
    """用户为这个清单选过 (且选的项仍在清单里); 否则 ``shown`` 是部数最多的一项."""


def _facet[E: StrEnum](kinds: type[E], stored: Sequence[str] | None, counts: dict[E, int]) -> CatalogFacet[E]:
    return CatalogFacet(
        counts=counts, shown=shown(kinds, stored, counts), chosen=chosen(kinds, stored, counts) is not None
    )


@dataclass(frozen=True)
class CatalogView:
    """(fork) 清单这次显示的画面形态与来源网站: 没显示的作品不计入计数、新片提醒、代表作与「刮削缺的全部」."""

    formats: CatalogFacet[WorkFormat]
    sources: CatalogFacet[WorkSource]

    def visible(self, title: str | None, listed_on: Mapping[str, bool] | None) -> bool:
        """形态在显示之列, 且出现过它的网站里至少有一个在显示之列; ``listed_on`` 为空的 (一览里没有的影片) 只看形态."""
        return work_format(title) in self.formats.shown and (
            listed_on is None or not work_sources(listed_on).isdisjoint(self.sources.shown)
        )


def catalog_view(
    catalog: SeriesCatalog, works: Sequence[tuple[str | None, Mapping[str, bool] | None, bool]]
) -> CatalogView:
    """``works``: 清单全部作品的 (标题, 出现过的网站, 是否非正片); 两个维度各自按正片计数, 互不过滤.
    一览里没有的影片 (出现过的网站为 ``None``) 不属于任何网站, 不计入来源网站的部数."""
    picked = [(title, listed_on) for title, listed_on, limited in works if not limited]
    if not picked:
        picked = [(title, listed_on) for title, listed_on, _ in works]
    return CatalogView(
        formats=_facet(WorkFormat, catalog.shown_formats, format_counts(title for title, _ in picked)),
        sources=_facet(
            WorkSource,
            catalog.shown_sources,
            source_counts(listed_on for _, listed_on in picked if listed_on is not None),
        ),
    )


DEFAULT_VIEW = CatalogView(
    formats=CatalogFacet({}, frozenset({WorkFormat.FLAT}), False),
    sources=CatalogFacet({}, frozenset({WorkSource.DMM}), False),
)

COVER_CANDIDATES = 3
"""(fork) 总览海报每个清单给几部代表作候选."""


def _views_and_limit(
    catalogs: Sequence[SeriesCatalog], works: Sequence[SummaryWork]
) -> tuple[dict[int, CatalogView], Callable[[SummaryWork], bool]]:
    """(fork) 各清单这次的显示范围, 与「不算正片」的判定. 总览计数与系列部数的总数共用, 保证两处同口径."""
    ids = [c.id for c in catalogs if c.id is not None]
    entries: dict[int, list[CatalogEntry]] = {i: [] for i in ids}
    for work in works:
        entries[work.catalog_id].append(CatalogEntry(work.number, work.content_id, work.title))
    limited_by_catalog = {i: other_edition_numbers(n) for i, n in entries.items()}

    def is_limited(work: SummaryWork) -> bool:
        return (
            work.kind is not SeriesWorkKind.ORIGINAL
            or canonical_number(work.number) in limited_by_catalog[work.catalog_id]
        )

    facts: dict[int, list[tuple[str | None, Mapping[str, bool] | None, bool]]] = {i: [] for i in ids}
    for work in works:
        facts[work.catalog_id].append((work.title, work.listed_on, is_limited(work)))
    views = {c.id: catalog_view(c, facts[c.id]) for c in catalogs if c.id is not None}
    return views, is_limited


def _base_numbers(entries: Sequence[CatalogEntry], editions: Sequence[SummaryWork]) -> dict[str, str]:
    """(fork) 清单里的其它形态番号 → 它归到的正片番号 (规范写法).

    番号写法认出的 (``edition_bases``) 加上种类判定记下的版本 (``editions``: 种类为版本且有原片番号, 含蓝光版、特典版、租赁版孪生);
    后者优先. 原片本身又是别的版本时一直追到最底层."""
    direct = dict(edition_bases(entries))
    direct |= {canonical_number(w.number): canonical_number(w.kind_of) for w in editions if w.kind_of}
    out: dict[str, str] = {}
    for number, base in direct.items():
        seen = {number}
        while base in direct and base not in seen:
            seen.add(base)
            base = direct[base]
        out[number] = base
    return out


@dataclass(frozen=True)
class WorkTraitsUpdate:
    """r18dev 补来的片长与相关分类 (种类判定用)."""

    work_id: int
    runtime_mins: int | None
    category_ids: list[int]


@dataclass(frozen=True)
class MgstageHints:
    """(fork) 找 MGStage 检索键的线索: 清单关联的本地系列名下影片里, MGStage 快照写的系列名 (多的在前) 与这些影片的番号."""

    names: list[str]
    numbers: set[str]
    """规范化后的番号 (``canonical_number``)."""


@dataclass(frozen=True)
class WorkDetailUpdate:
    """(fork) 从 MGStage 详情页补来的发售日与片长 (只给 DMM 一览里没有的作品)."""

    work_id: int
    release: str | None
    runtime_mins: int | None


@dataclass(frozen=True)
class WorkKindUpdate:
    """一次分类的结果; 人工分类的作品落库时跳过."""

    work_id: int
    kind: SeriesWorkKind
    source: SeriesKindSource | None
    reason: str | None
    of: str | None
    version: int
    llm_answer: dict[str, Any] | None = None
    """(fork) 随合集结论一起存的大模型原答案; 其他结论一律为空 (落库即清掉)."""


@dataclass(frozen=True)
class LibraryCover:
    """片库里与清单作品同号的影片: 用它的封面代替下载."""

    metadata_id: int
    cover_url: str | None
    still_urls: list[str] = field(default_factory=list)
    """(fork) 该影片的剧照 (第一个来源的), 封面不是横版时页面拿它顶替."""
    release: str | None = None
    """(fork) 该影片自己的发行日."""


@dataclass(frozen=True)
class SeriesCatalogSummary:
    catalog: SeriesCatalog
    series: list[SeriesRef]
    counts: Counter[SeriesWorkStatus]
    """``MISSING`` 不含来源已无的作品: 它们没法再刮削, 不算缺口."""
    new: int
    total: int
    limited: int = 0
    limited_kinds: Counter[SeriesWorkKind] = field(default_factory=Counter)
    """``limited`` 按种类分开 (其它发行形态记作 ``EDITION``)."""
    unsure: int = 0
    """``total`` 里「拿不准」的部数: 规则判不了、暂按正片显示, 等大模型判定 (见 ``is_kind_unsure``)."""
    covers: list[SeriesCatalogWork] = field(default_factory=list)
    """(fork) 总览海报用的代表作候选, 至多 ``COVER_CANDIDATES`` 部: 正片里片库有的在前, 同组新的在前; 清单没有正片为空.
    页面按序取第一张横版图 (封面是竖图时先试它的剧照, 再换下一部)."""
    view: CatalogView = DEFAULT_VIEW
    """(fork) 以上各项只算显示的画面形态与来源网站 (``CatalogView``)."""


@dataclass(frozen=True)
class SeriesCatalogDetail:
    catalog: SeriesCatalog
    series: list[SeriesRef]
    works: list[SeriesWorkRow]
    view: CatalogView


@dataclass(frozen=True)
class SeriesAlert:
    """订阅清单里本地还没有的新片."""

    work: SeriesCatalogWork
    catalog_id: int
    catalog_name: str
    series: list[SeriesRef]


@dataclass(frozen=True)
class UnresolvedSeries:
    series: SeriesRef
    error: str
    checked_at: datetime


def _shrunk(before: int, kept: int) -> bool:
    """(fork) 这次一览里原有作品不到一半 (且少了不止一部)."""
    return before - kept >= 2 and kept * 2 < before


_COVER_FOLDER = re.compile(r"/mono/movie/adult/([a-z0-9_]+)/", re.IGNORECASE)


def _cover_folder_cid(cover_url: str, listed: str) -> str | None:
    """(fork) 封面文件夹名里的 DVD 商品编号: 与清单编号 ``listed`` 不同、数字相同、不是租赁编号时返回它 (小写)."""
    if (found := _COVER_FOLDER.search(cover_url)) is None:
        return None
    folder = found[1].lower()
    parts, other = parse_cid(folder), parse_cid(listed)
    if folder == listed or parts is None or other is None or parts.digits != other.digits or parts.suffix.endswith("r"):
        return None
    return folder


def _listings(row: SeriesCatalogWork) -> dict[str, bool]:
    """(fork) 作品的 ``listed_on``; 迁移前的旧行为空时按「来自 DMM」补上."""
    return dict(row.listed_on) if row.listed_on else {WorkSource.DMM.value: row.in_source}


def _set_listed(row: SeriesCatalogWork, site: WorkSource, *, listed: bool) -> None:
    """(fork) 记下网站 ``site`` 是否仍列出这部作品, 并据此更新 ``in_source`` (JSON 列要整个换掉才会写库)."""
    listings = _listings(row)
    listings[site.value] = listed
    row.listed_on = listings
    row.in_source = any(listings.values())


def _status_expr() -> ColumnElement[str]:
    """作品对应的本地状态; 与 ``Metadata`` 按番号 (大小写不敏感) 外连接, 必须先 ``outerjoin(Metadata, …)``."""
    has_file = exists(select(col(MediaFile.id)).where(col(MediaFile.metadata_id) == col(Metadata.id)))
    return case(
        (col(Metadata.id).is_(None), SeriesWorkStatus.MISSING.value),
        (has_file, SeriesWorkStatus.OWNED.value),
        else_=SeriesWorkStatus.METADATA_ONLY.value,
    )


def is_kind_unsure(work: SeriesCatalogWork | SummaryWork) -> bool:
    """种类「拿不准」: 暂按正片、判定来源是规则、规则版本 0 (= 待大模型判定 / 大模型也拿不准, 下次分类再问).

    规则与大模型的正式结论都带当前规则版本 (>= 1), 人工分类的来源是 ``manual``, 都不算.
    """
    return work.kind is SeriesWorkKind.ORIGINAL and work.kind_source is SeriesKindSource.RULE and work.kind_version == 0


_STATUS_RANK = {
    SeriesWorkStatus.OWNED.value: 2,
    SeriesWorkStatus.METADATA_ONLY.value: 1,
    SeriesWorkStatus.MISSING.value: 0,
}


def _one_row_per_work[W: SeriesCatalogWork | SummaryWork](rows: Sequence[tuple[W, str]]) -> list[tuple[W, str]]:
    """同号有多个条目 (兄弟条目, 见 ``Metadata.variant``) 时按番号外连接会给同一作品出多行; 每个作品只留一行,
    状态取最好的 (有文件 > 只有资料 > 缺), 保持首次出现的顺序."""
    best: dict[int, tuple[W, str]] = {}
    for work, status in rows:
        key = work.id if work.id is not None else id(work)
        kept = best.get(key)
        if kept is None or _STATUS_RANK[status] > _STATUS_RANK[kept[1]]:
            best[key] = (work, status)
    return list(best.values())


@dataclass(frozen=True, slots=True)
class SeriesWorkFacts:
    """(fork) 合集识别要用的清单结论; 番号是清单里的原样."""

    reissues: tuple[tuple[str, str], ...] = ()
    """(重发的番号, 原片番号). 种类由合集识别写的不在里面: 否则重新剪辑又被当成重发对读回来."""
    splits: frozenset[str] = frozenset()


async def read_series_work_facts(session: AsyncSession) -> SeriesWorkFacts:
    """(fork) 重发对 (合集识别自己写的不算) 与分割版; 合集识别的输入与变化标识同用."""
    reissued = (
        select(SeriesCatalogWork.number, SeriesCatalogWork.kind_of)
        .where(
            col(SeriesCatalogWork.kind) == SeriesWorkKind.REISSUE,
            col(SeriesCatalogWork.kind_of).is_not(None),
            col(SeriesCatalogWork.kind_of) != "",
            col(SeriesCatalogWork.kind_source).is_(None)
            | (col(SeriesCatalogWork.kind_source) != SeriesKindSource.COMPILATION),
        )
        .order_by(col(SeriesCatalogWork.number), col(SeriesCatalogWork.kind_of))
    )
    split = select(SeriesCatalogWork.number).where(col(SeriesCatalogWork.kind) == SeriesWorkKind.SPLIT)
    pairs = [(number, of) for number, of in (await session.exec(reissued)).all() if of]
    splits = frozenset((await session.exec(split)).all())
    return SeriesWorkFacts(tuple(dict.fromkeys(pairs)), splits)


class SeriesCatalogsRepoMixin(RepositoryMixinBase):
    # --- 解析: 本地系列 ↔ DMM 系列 ID ---

    async def reopen_foreign_series_links(self) -> list[str]:
        """(fork) 依据变了的联动作品结论撤掉, 返回系列名."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            names = await reopen_foreign(session)
            await session.commit()
            return names

    async def list_series_without_catalog(self) -> list[SeriesRef]:
        """名下有影片、却还没关联清单的本地系列 (含上次解析失败的)."""
        has_films = exists(select(col(Metadata.id)).where(col(Metadata.series) == col(Series.name)))
        linked = exists(
            select(col(SeriesCatalogLink.series_id)).where(
                col(SeriesCatalogLink.series_id) == col(Series.id), col(SeriesCatalogLink.catalog_id).is_not(None)
            )
        )
        # 已判定为联动作品的不再重复解析 (结论记在关联的 error 里); 要重判单个系列可按 series_id 指定.
        settled = exists(
            select(col(SeriesCatalogLink.series_id)).where(
                col(SeriesCatalogLink.series_id) == col(Series.id),
                col(SeriesCatalogLink.catalog_id).is_(None),
                col(SeriesCatalogLink.error).like(f"{FOREIGN_LINK_ERROR}%"),
            )
        )
        async with self._session() as session:
            stmt = select(Series).where(has_films, ~linked, ~settled).order_by(col(Series.id))
            return [
                SeriesRef(id=row.id, name=row.name) for row in (await session.exec(stmt)).all() if row.id is not None
            ]

    async def get_series_ref(self, series_id: int) -> SeriesRef | None:
        async with self._session() as session:
            series = await session.get(Series, series_id)
            return SeriesRef(id=series_id, name=series.name) if series is not None else None

    async def list_series_films(self, series_name: str, limit: int) -> list[Metadata]:
        """系列名下的影片 (按 id), 供解析 DMM 系列 ID 时逐部尝试."""
        async with self._session() as session:
            stmt = select(Metadata).where(col(Metadata.series) == series_name).order_by(col(Metadata.id)).limit(limit)
            return list((await session.exec(stmt)).all())

    async def get_series_catalog_id(self, series_id: int) -> int | None:
        async with self._session() as session:
            link = await session.get(SeriesCatalogLink, series_id)
            return link.catalog_id if link is not None else None

    async def link_series_catalog(self, series_id: int, dmm_series_id: str, name: str) -> SeriesCatalog:
        """按 DMM 系列 ID 取回或新建清单, 并把本地系列关联上去 (覆盖此前的未解析记录)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            catalog = (
                await session.exec(select(SeriesCatalog).where(col(SeriesCatalog.dmm_series_id) == dmm_series_id))
            ).first()
            if catalog is None:
                catalog = SeriesCatalog(dmm_series_id=dmm_series_id, name=name)
                session.add(catalog)
                await session.flush()
            link = await session.get(SeriesCatalogLink, series_id)
            if link is None:
                link = SeriesCatalogLink(series_id=series_id)
            link.catalog_id = catalog.id
            link.error = None
            link.checked_at = _utcnow()
            session.add(link)
            await session.commit()
            await session.refresh(catalog)
            return catalog

    async def series_catalog_mgstage_name(self, dmm_series_id: str) -> str:
        """(fork) 这个 DMM 系列的清单记的 mgstage 系列名 (检索键去掉 ``_0`` 这类后缀); 没有清单或没记为空."""
        async with self._session() as session:
            key = (
                await session.exec(
                    select(SeriesCatalog.mgstage_series).where(col(SeriesCatalog.dmm_series_id) == dmm_series_id)
                )
            ).first()
        return re.sub(r"_\d+$", "", key or "")

    async def series_link_conflict(self, series_name: str, dmm_series_id: str, dmm_name: str | None) -> str | None:
        """要把本地系列关联到这个 DMM 系列时, 是联动作品错挂就返回原因 (不写库)."""
        async with self._session() as session:
            return await foreign_reason(session, series_name, dmm_series_id, dmm_name)

    async def find_catalog_by_films(self, series_name: str) -> FilmCatalogMatch | None:
        """按本地影片反查系列属于哪个清单 (只读; 门槛见 ``catalog_by_films``)."""
        async with self._session() as session:
            return await catalog_by_films(session, series_name)

    async def prune_series_catalog_links(self, *, dry_run: bool = False) -> LinkPruneReport:
        """清理无效的系列-清单关联 (指向已删系列 / 清单、系列没有影片、联动作品错挂); ``dry_run`` 只数不写."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            report = await prune_links(session, dry_run=dry_run)
            await session.commit()
            return report

    async def list_series_link_evidence(self, catalog_ids: Collection[int] | None = None) -> list[SeriesLinkEvidence]:
        """(fork) 已有关联与影片快照给出的 DMM 系列 ID, 供 ``handlers/series_link_check.py`` 核对 (只读)."""
        async with self._session() as session:
            return await link_evidence(session, catalog_ids)

    async def list_merged_series_ids(self, catalog_id: int) -> list[str]:
        """(fork, Q534) 清单还要并进哪些 DMM 系列 ID 的作品 (``merged_series_ids``)."""
        async with self._session() as session:
            return await merged_series_ids(session, catalog_id)

    async def list_series_work_numbers(self) -> dict[str, set[str]]:
        """(fork) 本地系列名 → 关联清单里来源仍列着的番号."""
        stmt = (
            select(col(Series.name), col(SeriesCatalogWork.number))
            .join(SeriesCatalogLink, col(SeriesCatalogLink.series_id) == col(Series.id))
            .join(SeriesCatalogWork, col(SeriesCatalogWork.catalog_id) == col(SeriesCatalogLink.catalog_id))
            .where(col(SeriesCatalogWork.in_source).is_(True))
        )
        found: dict[str, set[str]] = defaultdict(set)
        async with self._session() as session:
            for name, number in (await session.exec(stmt)).all():
                found[name].add(number)
        return dict(found)

    async def set_series_link_doubt(self, series_id: int, error: str | None) -> None:
        """(fork) 保留关联, 只记 (或清掉) 它与影片不符的原因."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            link = await session.get(SeriesCatalogLink, series_id)
            if link is None or link.catalog_id is None:
                return
            link.error = error
            link.checked_at = _utcnow()
            session.add(link)
            await session.commit()

    async def mark_series_unresolved(self, series_id: int, error: str) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            link = await session.get(SeriesCatalogLink, series_id)
            if link is None:
                link = SeriesCatalogLink(series_id=series_id)
            link.catalog_id = None
            link.error = error
            link.checked_at = _utcnow()
            link.foreign_basis = None
            if error.startswith(FOREIGN_LINK_ERROR):  # (fork) 记下依据, 依据变了重判
                series = await session.get(Series, series_id)
                if series is not None:
                    link.foreign_basis = await foreign_basis(session, series.name, error)
            session.add(link)
            await session.commit()

    # --- 刷新 ---

    async def list_series_catalog_ids(self, subscribed_only: bool = False, *, in_use_only: bool = False) -> list[int]:
        """清单 id; ``in_use_only`` 排除既没有本地系列关联、也没订阅的孤儿清单 (全量刷新不必联网刷新它们)."""
        async with self._session() as session:
            stmt = select(SeriesCatalog).order_by(col(SeriesCatalog.id))
            if subscribed_only:
                stmt = stmt.where(col(SeriesCatalog.subscribed_at).is_not(None))
            if in_use_only:
                linked = exists(
                    select(col(SeriesCatalogLink.series_id)).where(
                        col(SeriesCatalogLink.catalog_id) == col(SeriesCatalog.id)
                    )
                )
                stmt = stmt.where(linked | col(SeriesCatalog.subscribed_at).is_not(None))
            rows = (await session.exec(stmt)).all()
            return [row.id for row in rows if row.id is not None]

    async def get_series_catalog(self, catalog_id: int) -> SeriesCatalog | None:
        async with self._session() as session:
            return await session.get(SeriesCatalog, catalog_id)

    async def apply_series_works(
        self,
        catalog_id: int,
        works: Sequence[SeriesWork],
        name: str | None = None,
        site: WorkSource = WorkSource.DMM,
        partial: bool = False,
        backfill: Collection[str] = (),
    ) -> int:
        """合并一次刷新的结果, 返回新出现的作品数. 只增不删: 来源不再给出的作品保留并标 ``in_source = False``.

        首次刷新带入的作品不算新; 之后新出现的标 ``is_new``, 直到用户标为已看.
        (fork) ``site`` 是这份一览来自哪个网站: 作品的 ``listed_on`` 按网站记是否仍列出, 任一网站列出即 ``in_source``;
        ``partial``: 这次有来源没查成, 没给出的作品不改在列标记.
        ``backfill``: 这些番号是补进来的旧作品 (刚并进清单的另一个系列), 不标「新」也不计数.
        MGStage 的一览只补 DMM 行缺的字段, 首次并入 MGStage 一览 (``mgstage_initialized``) 带入的作品同样不算新.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            catalog = await session.get(SeriesCatalog, catalog_id)
            if catalog is None:
                return 0
            now = _utcnow()
            primary = site is WorkSource.DMM
            initialized = catalog.initialized if primary else catalog.mgstage_initialized
            works = normalize_works(works)  # 同一部作品只留一条
            stmt = select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id) == catalog_id)
            existing_rows = list((await session.exec(stmt)).all())
            # (fork) 片库里的写法: 改名时不改掉片库原样有的写法, 最后把写法对齐片库 (``series_work_numbers``)
            library = await load_library_spellings(
                session, [*(r.number for r in existing_rows), *(w.number for w in works)]
            )
            await self._consolidate_works(session, existing_rows, library)
            # (fork) 这次之前该网站列出的作品, 用来认「一览突然少了很多」
            listed_before = [row for row in existing_rows if _listings(row).get(site.value)]
            existing = {row.number: row for row in existing_rows}
            by_cid = {row.content_id.lower(): row for row in existing_rows if row.content_id}
            by_key = unique_by_key(existing_rows)
            seen: set[str] = set()
            added = 0
            for work in works:
                number = work.number.upper()
                if number in seen:
                    continue
                seen.add(number)
                row = existing.get(number)
                if row is None:
                    # 同一个 cid 换了番号写法, 或只差门店码与补零 (fork): 还是那一部, 改成这次的写法
                    key = number_key(number)
                    row = by_cid.get(work.content_id.lower()) if work.content_id else None
                    row = row or (by_key.get(key) if key is not None else None)
                    if row is not None:
                        if row.number in seen:
                            continue
                        if not library.has(row.number):
                            await rename_work(session, row, number, existing)
                        seen.add(row.number)
                if row is None:
                    created = SeriesCatalogWork(
                        catalog_id=catalog_id,
                        number=number,
                        content_id=work.content_id,
                        title=work.title,
                        release=work.release,
                        cover_url=work.cover_url,
                        actors=work.actors,
                        first_seen_at=now,
                        is_new=initialized and number not in backfill,  # (fork, Q534)
                        listed_on={site.value: True},
                    )
                    session.add(created)
                    existing[number] = created  # (fork) 新作品也参与写法对齐
                    added += number not in backfill
                    continue
                if primary:
                    row.content_id = work.content_id or row.content_id
                    row.title = preferred_title(work.title, row.title)  # (fork) 英文兜底不盖掉日文标题
                    row.release = work.release or row.release
                    row.cover_url = work.cover_url or row.cover_url
                    if not keeps_named_cast(row.title, row.actors, work.actors):  # (fork) javbus 更正过的不写回错的
                        row.actors = work.actors or row.actors
                else:  # 只补 DMM 行缺的字段
                    row.title = preferred_title(row.title, work.title)
                    row.release = row.release or work.release
                    row.cover_url = row.cover_url or work.cover_url
                    row.actors = row.actors or work.actors
                _set_listed(row, site, listed=True)
                session.add(row)
            # (fork) 少了一半以上多半是来源给了残缺的一览: 不当成下架, 原清单保留并提醒 (阈值同备份的「少一半以上算变少」)
            kept = sum(row.number in seen for row in listed_before)
            shrunk = not partial and _shrunk(len(listed_before), kept)
            if shrunk:
                partial = True
            for number, row in list(existing.items()):
                if not partial and number not in seen and _listings(row).get(site.value):
                    _set_listed(row, site, listed=False)
                    session.add(row)
            # (fork) 这次一览把 cid 写进了另一条同号作品 (旧写法的那条因番号对不上没认出来): 再并一次, 不留同一部的旧条目.
            await session.flush()
            rows = list(existing.values())
            if await self._consolidate_works(session, rows, library):
                existing = {row.number: row for row in rows}
            await self._align_with_library(session, existing, library)  # (fork)
            if primary:
                catalog.initialized = True
                catalog.refreshed_at = now
                catalog.refresh_error = None
                if name:
                    catalog.name = name
            else:
                catalog.mgstage_initialized = True
            if shrunk:  # (fork)
                catalog.refresh_error = f"{site.value.upper()} 这次只给出原有 {len(listed_before)} 部里的 {kept} 部, 多半是一览不全: 原清单保留"
            session.add(catalog)
            await session.commit()
            return added

    @staticmethod
    async def _align_with_library(
        session: AsyncSession, existing: dict[str, SeriesCatalogWork], library: LibrarySpellings
    ) -> None:
        """(fork) 片库里有同键唯一写法、清单里也只有这一条同键的作品改成片库的写法 (``series_work_numbers``)."""
        unique = unique_by_key(existing.values())
        for row in list(existing.values()):
            spelling = library.spelling(row.number)
            key = number_key(row.number)
            if spelling is not None and key is not None and unique.get(key) is row:
                await rename_work(session, row, spelling, existing)

    @staticmethod
    async def _consolidate_works(
        session: AsyncSession, rows: list[SeriesCatalogWork], library: LibrarySpellings | None = None
    ) -> int:
        """同一清单里指向同一部作品的条目 (同 cid 或番号修正后相同, 见 ``crawlers.series_numbers``) 并成一条; 返回并掉的条数.

        ``rows`` 就地更新 (去掉并掉的). 人工判定的种类原样保留.
        (fork) 没并的条目里, 修正规则改得动的旧写法改成修正后的写法 (片库原样有的写法不改, 目标被占用不改).
        """
        columns = (
            "number",
            "content_id",
            "title",
            "release",
            "official_release",
            "cover_url",
            "actors",
            "first_seen_at",
            "is_new",
            "in_source",
            "listed_on",
            "runtime_mins",
            "category_ids",
            "kind",
            "kind_source",
            "kind_reason",
            "kind_of",
            "kind_version",
            "llm_answer",
        )
        items = [(r.number, r.content_id) for r in rows]
        dropped: list[SeriesCatalogWork] = []
        keepers: list[tuple[SeriesCatalogWork, dict[str, object]]] = []
        for members in group_same_work(items):
            keep = pick_primary(items, members)
            group = [{c: getattr(rows[i], c) for c in columns} for i in members]
            merged = merge_columns(group, members.index(keep))
            dropped.extend(rows[i] for i in members if i != keep)
            keepers.append((rows[keep], merged))
        if dropped:
            for row in dropped:
                await session.delete(row)
            await session.flush()  # 先删再改号: (catalog_id, number) 唯一
            for row, merged in keepers:
                for column, value in merged.items():
                    setattr(row, column, value)
                session.add(row)
            gone = {id(r) for r in dropped}
            rows[:] = [r for r in rows if id(r) not in gone]
            await session.flush()
        taken = {row.number: row for row in rows}
        for row in rows:
            if library is None or not library.has(row.number):
                await rename_work(session, row, repair_number(row.number), taken)
        return len(dropped)

    # --- (fork) MGStage 一览 (``handlers/series_mgstage.py``) ---

    async def series_catalog_mgstage_hints(self, catalog_id: int) -> MgstageHints:
        """清单关联的本地系列名下影片: 各影片 MGStage 快照给的系列名 (按出现次数) 与影片番号."""
        async with self._session() as session:
            names = [ref.name for ref in (await self._catalog_series(session, [catalog_id]))[catalog_id]]
            if not names:
                return MgstageHints(names=[], numbers=set())
            stmt = select(col(Metadata.number), col(Metadata.raw)).where(col(Metadata.series).in_(names))
            rows = (await session.exec(stmt)).all()
        counter: Counter[str] = Counter()
        numbers: set[str] = set()
        for number, raw in rows:
            numbers.add(canonical_number(number))
            snapshot = (raw or {}).get(SiteName.MGSTAGE.value)
            name = snapshot.get("series") if isinstance(snapshot, dict) else None
            if isinstance(name, str) and name.strip():
                counter[name.strip()] += 1
        return MgstageHints(names=[name for name, _ in counter.most_common()], numbers=numbers)

    async def set_series_catalog_mgstage(self, catalog_id: int, key: str) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            catalog = await session.get(SeriesCatalog, catalog_id)
            if catalog is None:
                return
            catalog.mgstage_series = key
            session.add(catalog)
            await session.commit()

    async def list_mgstage_only_without_release(self, catalog_id: int, limit: int) -> list[SeriesCatalogWork]:
        """只出现在 MGStage 一览 (DMM 一览没有) 且还没有发售日的作品, 按首次发现先后."""
        async with self._session() as session:
            stmt = (
                select(SeriesCatalogWork)
                .where(col(SeriesCatalogWork.catalog_id) == catalog_id, col(SeriesCatalogWork.release).is_(None))
                .order_by(col(SeriesCatalogWork.first_seen_at), col(SeriesCatalogWork.id))
            )
            rows = (await session.exec(stmt)).all()
        only = [row for row in rows if work_sources(row.listed_on) == {WorkSource.MGSTAGE}]
        return only[:limit]

    async def save_series_work_details(self, updates: Sequence[WorkDetailUpdate]) -> None:
        """记下 MGStage 详情页的发售日 (已有的不覆盖) 与片长 (覆盖)."""
        if not updates:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for item in updates:
                row = await session.get(SeriesCatalogWork, item.work_id)
                if row is None:
                    continue
                row.release = row.release or item.release
                row.runtime_mins = item.runtime_mins or row.runtime_mins  # (fork) 详情页的片长盖过一览页的
                session.add(row)
            await session.commit()

    async def record_series_refresh_error(self, catalog_id: int, error: str) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            catalog = await session.get(SeriesCatalog, catalog_id)
            if catalog is None:
                return
            catalog.refreshed_at = _utcnow()
            catalog.refresh_error = error
            session.add(catalog)
            await session.commit()

    async def set_series_catalogs_subscribed(self, catalog_ids: Sequence[int], subscribed: bool) -> int:
        """订阅 / 取消订阅; 返回状态真正变了的清单数. 已订阅的不改订阅时间; 取消订阅不动 ``is_new``."""
        ids = list(dict.fromkeys(catalog_ids))
        if not ids:
            return 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = update(SeriesCatalog).where(col(SeriesCatalog.id).in_(ids))
            title = f"取消订阅系列清单 {len(ids)} 个"
            async with recording(
                session, kind="series_unsubscribe", title=title, action="unsubscribe"
            ) as rec:  # (fork)
                if subscribed:
                    stmt = stmt.where(col(SeriesCatalog.subscribed_at).is_(None)).values(subscribed_at=_utcnow())
                else:
                    await rec.capture("series_catalogs", ids)
                    stmt = stmt.where(col(SeriesCatalog.subscribed_at).is_not(None)).values(subscribed_at=None)
                result = await session.exec(stmt)
                await rec.commit()
            return result.rowcount or 0

    async def set_series_catalog_sources(self, catalog_id: int, sources: Sequence[WorkSource] | None) -> bool:
        """(fork) 记住用户为清单选的来源网站; ``None`` 为撤销选择 (回到显示部数多的一个). 清单不存在返回 False."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            catalog = await session.get(SeriesCatalog, catalog_id)
            if catalog is None:
                return False
            catalog.shown_sources = [str(f) for f in dict.fromkeys(sources)] if sources else None
            session.add(catalog)
            await session.commit()
            return True

    async def set_series_catalog_formats(self, catalog_id: int, formats: Sequence[WorkFormat] | None) -> bool:
        """(fork) 记住用户为清单选的画面形态; ``None`` 为撤销选择 (回到显示部数多的一种). 清单不存在返回 False."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            catalog = await session.get(SeriesCatalog, catalog_id)
            if catalog is None:
                return False
            catalog.shown_formats = [str(f) for f in dict.fromkeys(formats)] if formats else None
            session.add(catalog)
            await session.commit()
            return True

    async def mark_series_works_seen(
        self, catalog_ids: Sequence[int] | None = None, work_ids: Sequence[int] | None = None
    ) -> int:
        """清除「新」标记; 按清单或按作品 id 清, 都不给表示全部清单. 返回清除的作品数."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = update(SeriesCatalogWork).where(col(SeriesCatalogWork.is_new))
            if catalog_ids is not None:
                stmt = stmt.where(col(SeriesCatalogWork.catalog_id).in_(list(catalog_ids)))
            if work_ids is not None:
                stmt = stmt.where(col(SeriesCatalogWork.id).in_(list(work_ids)))
            result = await session.exec(stmt.values(is_new=False))
            await session.commit()
            return result.rowcount or 0

    # --- 读取 ---

    async def _catalog_series(self, session: AsyncSession, catalog_ids: Sequence[int]) -> dict[int, list[SeriesRef]]:
        stmt = (
            select(SeriesCatalogLink, Series)
            .join(Series, col(Series.id) == col(SeriesCatalogLink.series_id))
            .where(col(SeriesCatalogLink.catalog_id).in_(list(catalog_ids)))
            .order_by(col(Series.id))
        )
        out: dict[int, list[SeriesRef]] = {catalog_id: [] for catalog_id in catalog_ids}
        for link, series in (await session.exec(stmt)).all():
            if link.catalog_id is not None and series.id is not None:
                out[link.catalog_id].append(SeriesRef(id=series.id, name=series.name))
        return out

    async def list_series_catalog_summaries(self) -> list[SeriesCatalogSummary]:
        """全部清单及其计数; 缺口多的在前, 同缺口按系列名."""
        async with self._session() as session:
            catalogs = list((await session.exec(select(SeriesCatalog))).all())
            ids = [c.id for c in catalogs if c.id is not None]
            series = await self._catalog_series(session, ids)
            # (fork) 只取计数用的列 (不建 ORM 对象), 计算放线程: 两万多部作品在事件循环上算要停两秒以上.
            stmt = sa_select(*SUMMARY_COLUMNS, _status_expr()).outerjoin(
                Metadata, metadata_number_matches(col(SeriesCatalogWork.number))
            )
            conn = await session.connection()
            records = (await conn.execute(stmt)).all()
            unlisted = [row for films in (await unlisted_works(session)).values() for row in films]  # (fork)
        # (fork) 一览里没有的影片: 代表作要原对象, 按 (清单, 番号) 记下.
        transient = {(work.catalog_id, work.number): work for work, _ in unlisted}
        converted = [(summary_work(work), status) for work, status in unlisted]

        def compute():
            rows = _one_row_per_work([(SummaryWork(*record[:-1]), record[-1]) for record in records])
            rows += converted
            views, is_limited = _views_and_limit(catalogs, [work for work, _status in rows])
            counts: dict[int, Counter[SeriesWorkStatus]] = {i: Counter() for i in ids}
            new: Counter[int] = Counter()
            total: Counter[int] = Counter()
            limited: Counter[int] = Counter()
            limited_kinds: dict[int, Counter[SeriesWorkKind]] = {i: Counter() for i in ids}
            unsure: Counter[int] = Counter()
            covers: dict[int, list[tuple[tuple[bool, str, str], SummaryWork]]] = {i: [] for i in ids}
            for work, raw_status in rows:
                catalog_id = work.catalog_id
                if not views[catalog_id].visible(work.title, work.listed_on):
                    continue
                if is_limited(work):
                    limited[catalog_id] += 1
                    limited_kinds[catalog_id][
                        SeriesWorkKind.EDITION if work.kind is SeriesWorkKind.ORIGINAL else work.kind
                    ] += 1
                    continue
                status = SeriesWorkStatus(raw_status)
                cover_key = (status is not SeriesWorkStatus.MISSING, work.release or "", work.number)
                covers[catalog_id].append((cover_key, work))
                total[catalog_id] += 1
                if is_kind_unsure(work):
                    unsure[catalog_id] += 1
                if status is not SeriesWorkStatus.MISSING or work.in_source:
                    counts[catalog_id][status] += 1
                if work.is_new:
                    new[catalog_id] += 1
            picked = {
                i: [work for _, work in heapq.nlargest(COVER_CANDIDATES, covers[i], key=itemgetter(0))] for i in ids
            }
            return views, counts, new, total, limited, limited_kinds, unsure, picked

        views, counts, new, total, limited, limited_kinds, unsure, picked = await asyncio.to_thread(compute)
        # (fork) 只给代表作取 ORM 行.
        cover_ids = [work.id for works in picked.values() for work in works if work.id is not None]
        loaded: dict[int, SeriesCatalogWork] = {}
        async with self._session() as session:
            for offset in range(0, len(cover_ids), 500):
                chunk = cover_ids[offset : offset + 500]
                found = await session.exec(select(SeriesCatalogWork).where(col(SeriesCatalogWork.id).in_(chunk)))
                loaded.update({work.id: work for work in found.all() if work.id is not None})

        def cover_rows(works: list[SummaryWork]) -> list[SeriesCatalogWork]:
            rows = (
                transient[(w.catalog_id, w.number)] if w.id is None else loaded.get(w.id)  # 期间被删的跳过
                for w in works
            )
            return [row for row in rows if row is not None]

        summaries = [
            SeriesCatalogSummary(
                catalog=catalog,
                series=series[catalog.id],
                counts=counts[catalog.id],
                new=new[catalog.id],
                total=total[catalog.id],
                limited=limited[catalog.id],
                limited_kinds=limited_kinds[catalog.id],
                unsure=unsure[catalog.id],
                covers=cover_rows(picked[catalog.id]),
                view=views[catalog.id],
            )
            for catalog in catalogs
            if catalog.id is not None
        ]
        summaries.sort(key=lambda s: (-s.counts[SeriesWorkStatus.MISSING], s.catalog.name, s.catalog.id))
        return summaries

    async def series_catalog_progress(self, series_ids: Sequence[int]) -> dict[int, SeriesProgress]:
        """(fork) 本地系列 id → 这个系列的「N/X」: X 是补全页上的正片总数 (与清单计数的 ``total`` 同口径), N 是其中拥有的.

        同一作品的正片与限定版等其它形态算一组 (``_base_numbers``), 组里任一个拥有就算这部正片拥有.
        每个本地系列至多关联一张清单 (``SeriesCatalogLink`` 主键是系列 id); 几个本地系列挂同一清单时各自得到同一结果.
        没关联清单、清单还没成功刷新过、或清单里没有正片 (总数 0) 的系列不在结果里. 查询按批, 不随系列数逐个查."""
        ids = list(dict.fromkeys(series_ids))
        if not ids:
            return {}
        links: dict[int, int] = {}
        catalogs: list[SeriesCatalog] = []
        records: list[Any] = []
        unlisted: list[SummaryWork] = []
        library: list[tuple[int, str]] = []
        async with self._session() as session:
            for part in chunks(ids):
                stmt = (
                    select(col(SeriesCatalogLink.series_id), col(SeriesCatalogLink.catalog_id))
                    .join(SeriesCatalog, col(SeriesCatalog.id) == col(SeriesCatalogLink.catalog_id))
                    .where(
                        col(SeriesCatalogLink.series_id).in_(part),
                        col(SeriesCatalog.initialized).is_(True) | col(SeriesCatalog.mgstage_initialized).is_(True),
                    )
                )
                found_links = (await session.exec(stmt)).all()
                links.update({series_id: catalog_id for series_id, catalog_id in found_links if catalog_id is not None})
            conn = await session.connection()
            for part in chunks(sorted(set(links.values()))):
                found = await session.exec(select(SeriesCatalog).where(col(SeriesCatalog.id).in_(part)))
                catalogs += found.all()
                works = sa_select(*SUMMARY_COLUMNS).where(col(SeriesCatalogWork.catalog_id).in_(part))
                records += (await conn.execute(works)).all()
                for films in (await unlisted_works(session, part)).values():
                    unlisted += [summary_work(work) for work, _status in films]
            rows = [SummaryWork(*record) for record in records] + unlisted
            # 片库里这些番号的条目 (大小写不敏感, 同补全页的状态), 含限定版的番号.
            for part in chunks(list({work.number for work in rows})):
                stmt = select(col(Metadata.id), col(Metadata.number)).where(
                    col(Metadata.number).collate("NOCASE").in_(part)
                )
                library += [(i, number) for i, number in (await session.exec(stmt)).all() if i is not None]
            with_video, on_cloud = await owned_evidence(
                session,
                metadata_ids=[i for i, _ in library],
                cloud_keys={fold_key(number) for _, number in library},
            )

        def compute() -> tuple[Counter[int], Counter[int]]:
            owned_numbers = {
                canonical_number(number) for i, number in library if i in with_video or fold_key(number) in on_cloud
            }
            views, is_limited = _views_and_limit(catalogs, rows)
            entries: dict[int, list[CatalogEntry]] = {}
            for work in rows:
                entries.setdefault(work.catalog_id, []).append(CatalogEntry(work.number, work.content_id, work.title))
            owned_groups: dict[int, set[str]] = {}
            kinds: dict[int, list[SummaryWork]] = {}
            for work in rows:
                if work.kind is SeriesWorkKind.EDITION and work.kind_of:
                    kinds.setdefault(work.catalog_id, []).append(work)
            for catalog_id, members in entries.items():
                bases = _base_numbers(members, kinds.get(catalog_id, ()))
                numbers = (canonical_number(member.number) for member in members)
                owned_groups[catalog_id] = {bases.get(n, n) for n in numbers if n in owned_numbers}
            owned: Counter[int] = Counter()
            total: Counter[int] = Counter()
            for work in rows:
                if not views[work.catalog_id].visible(work.title, work.listed_on) or is_limited(work):
                    continue
                total[work.catalog_id] += 1
                if canonical_number(work.number) in owned_groups[work.catalog_id]:
                    owned[work.catalog_id] += 1
            return owned, total

        owned, total = await asyncio.to_thread(compute)
        return {
            series_id: SeriesProgress(owned=owned[catalog_id], total=total[catalog_id])
            for series_id, catalog_id in links.items()
            if total[catalog_id]
        }

    async def _alert_rows(self, session: AsyncSession) -> list[tuple[SeriesCatalogWork, str]]:
        """订阅清单里 ``is_new`` 且本地没有 (状态现算为 MISSING) 的作品, 去掉 FANZA 限定版.

        按首次发现新→旧, 再按发售日. 新片通常只有几部, 限定版判定要看所在清单的全部番号, 在 Python 里做.
        """
        stmt = (
            select(SeriesCatalogWork, col(SeriesCatalog.name))
            .join(SeriesCatalog, col(SeriesCatalog.id) == col(SeriesCatalogWork.catalog_id))
            .outerjoin(Metadata, metadata_number_matches(col(SeriesCatalogWork.number)))
            .where(
                col(SeriesCatalog.subscribed_at).is_not(None),
                col(SeriesCatalogWork.is_new),
                col(SeriesCatalogWork.kind) == SeriesWorkKind.ORIGINAL,
                _status_expr() == SeriesWorkStatus.MISSING.value,
            )
            .order_by(
                col(SeriesCatalogWork.first_seen_at).desc(),
                col(SeriesCatalogWork.release).desc(),
                col(SeriesCatalogWork.id),
            )
        )
        rows = [(work, name) for work, name in (await session.exec(stmt)).all()]
        catalog_ids = list({work.catalog_id for work, _ in rows})
        if not catalog_ids:
            return rows
        members: dict[int, list[SeriesCatalogWork]] = {i: [] for i in catalog_ids}
        works = await session.exec(select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id).in_(catalog_ids)))
        for work in works.all():
            members[work.catalog_id].append(work)
        for i, films in (await unlisted_works(session, catalog_ids)).items():  # (fork)
            members[i] += [work for work, _ in films]
        limited = {
            i: other_edition_numbers([CatalogEntry(w.number, w.content_id, w.title) for w in ws])
            for i, ws in members.items()
        }
        # (fork) 没显示的画面形态 / 来源网站不提醒 (与计数同口径)
        catalogs = (await session.exec(select(SeriesCatalog).where(col(SeriesCatalog.id).in_(catalog_ids)))).all()
        views = {
            c.id: catalog_view(
                c,
                [
                    (
                        w.title,
                        site_listing(w),
                        w.kind is not SeriesWorkKind.ORIGINAL or canonical_number(w.number) in limited[c.id],
                    )
                    for w in members[c.id]
                ],
            )
            for c in catalogs
            if c.id is not None
        }
        return [
            (w, name)
            for w, name in rows
            if canonical_number(w.number) not in limited[w.catalog_id]
            and views[w.catalog_id].visible(w.title, w.listed_on)
        ]

    async def list_series_alerts(self, limit: int = 200, offset: int = 0) -> tuple[list[SeriesAlert], int]:
        """新片提醒 (按首次发现新→旧, 再按发售日) 与总数."""
        async with self._session() as session:
            rows = await self._alert_rows(session)
            page = rows[offset : offset + limit]
            series = await self._catalog_series(session, list({w.catalog_id for w, _ in page}))
        alerts = [
            SeriesAlert(work=w, catalog_id=w.catalog_id, catalog_name=name, series=series[w.catalog_id])
            for w, name in page
        ]
        return alerts, len(rows)

    async def count_series_alerts(self) -> int:
        async with self._session() as session:
            return len(await self._alert_rows(session))

    async def list_unresolved_series(self) -> list[UnresolvedSeries]:
        """没能确定 DMM 系列 ID 的本地系列, 与 (fork) 关联和影片的 DMM 系列 ID 不符而暂时保留的;
        名下已经没有影片的不列 (刷新也不再解析它, 见 ``list_series_without_catalog``)."""
        async with self._session() as session:
            has_films = exists(select(col(Metadata.id)).where(col(Metadata.series) == col(Series.name)))
            stmt = (
                select(Series, SeriesCatalogLink)
                .join(SeriesCatalogLink, col(SeriesCatalogLink.series_id) == col(Series.id))
                .where(
                    col(SeriesCatalogLink.catalog_id).is_(None) | col(SeriesCatalogLink.error).is_not(None), has_films
                )
                .order_by(col(Series.name))
            )
            return [
                UnresolvedSeries(
                    series=SeriesRef(id=series.id, name=series.name),
                    error=link.error or "",
                    checked_at=link.checked_at,
                )
                for series, link in (await session.exec(stmt)).all()
                if series.id is not None
            ]

    async def get_series_catalog_detail(self, catalog_id: int) -> SeriesCatalogDetail | None:
        async with self._session() as session:
            catalog = await session.get(SeriesCatalog, catalog_id)
            if catalog is None:
                return None
            series = (await self._catalog_series(session, [catalog_id]))[catalog_id]
            stmt = (
                select(SeriesCatalogWork, _status_expr())
                .outerjoin(Metadata, metadata_number_matches(col(SeriesCatalogWork.number)))
                .where(col(SeriesCatalogWork.catalog_id) == catalog_id)
                .order_by(col(SeriesCatalogWork.number))
            )
            found = _one_row_per_work((await session.exec(stmt)).all())
            if unlisted := (await unlisted_works(session, [catalog_id])).get(catalog_id):  # (fork)
                found = sorted([*found, *unlisted], key=lambda row: row[0].number)
            # (fork) 按发售日新→旧; 清单日期与官方发售日差得远的按官方的排
            found.sort(key=lambda row: sort_release(row[0].release, row[0].official_release) or "", reverse=True)
            catalog_entries = [CatalogEntry(w.number, w.content_id, w.title) for w, _ in found]
            limited = other_edition_numbers(catalog_entries)
            editions = classify_editions(catalog_entries)
            grouped = editions_of(editions)
            by_number = {canonical_number(w.number): w for w, _ in found}
            works = [
                SeriesWorkRow(
                    work=w,
                    status=SeriesWorkStatus(s),
                    limited=w.kind is not SeriesWorkKind.ORIGINAL or canonical_number(w.number) in limited,
                    edition=editions.get(canonical_number(w.number)),
                    other_editions=tuple(
                        (by_number[number], edition)
                        for number, edition in grouped.get(canonical_number(w.number), [])
                        if number in by_number
                    ),
                    format=work_format(w.title),
                    sources=frozenset() if is_unlisted(w) else work_sources(w.listed_on),
                    unlisted=is_unlisted(w),
                )
                for w, s in found
            ]
        view = catalog_view(catalog, [(row.work.title, site_listing(row.work), row.limited) for row in works])
        return SeriesCatalogDetail(catalog=catalog, series=series, works=works, view=view)

    # --- 作品种类 (``handlers/series_classify.py``) ---

    async def list_series_catalog_works(self, catalog_id: int) -> list[SeriesCatalogWork]:
        async with self._session() as session:
            stmt = select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id) == catalog_id)
            return list((await session.exec(stmt.order_by(col(SeriesCatalogWork.id)))).all())

    async def catalog_mono_content_ids(self, number: str) -> list[str]:
        """(fork) 系列清单里 DMM 给这个番号的 DVD 商品编号 (DMM 搜索查不到时直接开详情页用). 口径见 ``_catalog_mono``."""
        return (await self._catalog_mono(number.upper())).get(number.upper(), [])

    async def catalog_mono_numbers(self) -> set[str]:
        """(fork) 系列清单里有上述 DVD 商品编号的番号 (规则登记挑要重刮的片用)."""
        return set(await self._catalog_mono())

    async def catalog_mono_cover_numbers(self) -> set[str]:
        """(fork) 封面文件夹里的编号与清单商品编号不同的番号 (规则登记挑要补取的片用)."""
        covers: set[str] = set()
        await self._catalog_mono(covers=covers)
        return covers

    async def _catalog_mono(self, number: str | None = None, *, covers: set[str] | None = None) -> dict[str, list[str]]:
        """番号 → DVD 商品编号 (小写). 只认本体 (``ORIGINAL``) 行; 版本 / 合集等行不用. 是不是 DVD 商品看封面地址
        (``/mono/movie/adult/``: 配信柜台的行给的是配信编号, 租赁 DVD 的封面不带 ``adult``), 后缀以 ``r`` 结尾的 (租赁编号) 也不认:
        有的行封面是出售版的、编号却是租赁的 (``164sbnr054r``).

        封面文件夹名 (``/mono/movie/adult/<编号>/``) 与清单编号不同时用它替换清单编号 (BAZX-238 清单给 ``bazx238``, 文件夹是
        ``bazx238so``, 前者的详情页 404), 不两个都给, 免得占掉 ``search_miss_cid_probes`` 的名额; 只认数字相同、不以 ``r`` 结尾的. ``covers`` 给出时收有这种编号的番号."""
        async with self._session() as session:
            stmt = select(SeriesCatalogWork).where(col(SeriesCatalogWork.kind) == SeriesWorkKind.ORIGINAL)
            if number is not None:
                stmt = stmt.where(col(SeriesCatalogWork.number) == number)
            rows = (await session.exec(stmt.order_by(col(SeriesCatalogWork.id)))).all()
        found: dict[str, list[str]] = {}
        for row in rows:
            if (
                row.content_id
                and WorkSource.DMM.value in _listings(row)
                and "/mono/movie/adult/" in (row.cover_url or "")
                and not ((parts := parse_cid(row.content_id)) is not None and parts.suffix.endswith("r"))
            ):
                cids = found.setdefault(row.number.upper(), [])
                listed = row.content_id.lower()
                folder = _cover_folder_cid(row.cover_url or "", listed)
                if folder is not None and covers is not None:
                    covers.add(row.number.upper())
                if (cid := folder or listed) not in cids:
                    cids.append(cid)
        return found

    async def save_series_work_traits(self, updates: Sequence[WorkTraitsUpdate]) -> None:
        """记下 r18dev 的片长与分类, 并标已取过 (镜像里没有这部作品时片长与分类留空)."""
        if not updates:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for update_ in updates:
                row = await session.get(SeriesCatalogWork, update_.work_id)
                if row is None:
                    continue
                row.runtime_mins = update_.runtime_mins
                row.category_ids = update_.category_ids
                row.traits_checked = True
                session.add(row)
            await session.commit()

    async def list_series_title_gaps(self) -> list[SeriesTitleGap]:
        """(fork) 全部清单里标题没有日文的作品. 片库影片按番号原样找, 没有时按同键的唯一写法 (``series_work_numbers``)."""
        async with self._session() as session:
            stmt = select(col(SeriesCatalogWork.id), col(SeriesCatalogWork.title)).order_by(col(SeriesCatalogWork.id))
            ids = [
                i for i, title in (await session.exec(stmt)).all() if i is not None and not has_japanese(title or "")
            ]
            works: list[SeriesCatalogWork] = []
            for start in range(0, len(ids), 500):
                found = select(SeriesCatalogWork).where(col(SeriesCatalogWork.id).in_(ids[start : start + 500]))
                works.extend((await session.exec(found.order_by(col(SeriesCatalogWork.id)))).all())
            spellings = await load_library_spellings(session, [w.number for w in works])
            wanted = {
                w.number: w.number.upper() if spellings.has(w.number) else spellings.spelling(w.number) for w in works
            }
            numbers = sorted({n for n in wanted.values() if n is not None})
            library: defaultdict[str, list[LibraryTitle]] = defaultdict(list)
            for start in range(0, len(numbers), 500):
                films = select(
                    col(Metadata.number), col(Metadata.title), col(Metadata.release), col(Metadata.actors)
                ).where(col(Metadata.number).collate("NOCASE").in_(numbers[start : start + 500]))
                films = films.where(metadata_not_discarded()).order_by(col(Metadata.id))
                for number, title, release, actors in (await session.exec(films)).all():
                    library[number.upper()].append(LibraryTitle(title, release, list(actors or [])))
        return [SeriesTitleGap(w, library.get(wanted[w.number] or "", [])) for w in works]

    async def fill_series_titles(self, fills: Sequence[SeriesTitleFill]) -> tuple[int, list[int]]:
        """(fork) 补日文标题与空着的演员, 返回改了的作品数与它们所在的清单.

        改了的作品规则版本归零 (人工分类的除外): 下次分类重判, 以前按英文标题问到的大模型答复在有疑例时重问 (规则没有结论的合集判定保留)."""
        changed = 0
        catalogs: set[int] = set()
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for fill in fills:
                row = await session.get(SeriesCatalogWork, fill.work_id)
                if row is None:
                    continue
                title = fill.title if fill.title and not has_japanese(row.title or "") else None
                actors = fill.actors if fill.replace_actors or not row.actors else []
                if not title and not actors:
                    continue
                row.title = title or row.title
                row.actors = actors or row.actors
                if row.kind_source is not SeriesKindSource.MANUAL:
                    row.kind_version = 0
                    # 留底也归零: 有疑例时重问, 没有疑例的合集判定仍可恢复
                    row.llm_answer = {**row.llm_answer, "kind_version": 0} if row.llm_answer else None
                session.add(row)
                changed += 1
                catalogs.add(row.catalog_id)
            await session.commit()
        return changed, sorted(catalogs)

    async def save_series_work_facts(self, facts: Sequence[WorkFact]) -> None:
        """(fork) 官方资料库的资料: 片长覆盖, 发售日与演员只补空的, 实体发售日另存 (以这次算出的为准, 可清空旧值)."""
        if not facts:
            return
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for fact in facts:
                row = await session.get(SeriesCatalogWork, fact.work_id)
                if row is None:
                    continue
                row.release = row.release or fact.release
                row.official_release = fact.official_release
                row.actors = row.actors or fact.actors
                row.runtime_mins = fact.runtime_mins or row.runtime_mins
                session.add(row)
            await session.commit()

    async def series_work_facts(self) -> SeriesWorkFacts:
        """(fork) 全部清单里的重发对与分割版."""
        async with self._session() as session:
            return await read_series_work_facts(session)

    async def series_catalog_ids_for_numbers(self, numbers: Collection[str]) -> list[int]:
        """(fork) 收了这些番号 (按比对键比) 的清单."""
        wanted = {compilation_key(number) for number in numbers}
        if not wanted:
            return []
        async with self._session() as session:
            rows = (await session.exec(select(SeriesCatalogWork.catalog_id, SeriesCatalogWork.number))).all()
        return await asyncio.to_thread(
            lambda: sorted({catalog_id for catalog_id, number in rows if compilation_key(number) in wanted})
        )

    async def apply_series_work_kinds(self, updates: Sequence[WorkKindUpdate]) -> int:
        """写入分类结果, 返回种类或来源变了的作品数; 人工分类的作品不改."""
        if not updates:
            return 0
        changed = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for update_ in updates:
                row = await session.get(SeriesCatalogWork, update_.work_id)
                if row is None or row.kind_source is SeriesKindSource.MANUAL:
                    continue
                if (row.kind, row.kind_source, row.kind_of) != (update_.kind, update_.source, update_.of):
                    changed += 1
                row.kind = update_.kind
                row.kind_source = update_.source
                row.kind_reason = update_.reason
                row.kind_of = update_.of
                row.kind_version = update_.version
                row.llm_answer = update_.llm_answer
                session.add(row)
            await session.commit()
        return changed

    async def set_series_work_kind(
        self, work_id: int, kind: SeriesWorkKind | None, original: str | None = None
    ) -> SeriesCatalogWork | None:
        """人工改作品种类 (记为 manual, 之后自动分类不覆盖); ``kind`` 为空表示撤销人工分类, 回到未分类, 下次分类时重判. 作品不存在返回 None."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = await session.get(SeriesCatalogWork, work_id)
            if row is None:
                return None
            row.llm_answer = None
            if kind is None:
                row.kind, row.kind_source, row.kind_reason, row.kind_of, row.kind_version = (
                    SeriesWorkKind.ORIGINAL,
                    None,
                    None,
                    None,
                    0,
                )
            else:
                row.kind = kind
                row.kind_source = SeriesKindSource.MANUAL
                row.kind_reason = "人工指定"
                row.kind_of = (
                    original if kind is not SeriesWorkKind.ORIGINAL and kind is not SeriesWorkKind.COMPILATION else None
                )
                row.kind_version = 0
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def library_covers_by_number(self, numbers: Sequence[str]) -> dict[str, LibraryCover]:
        """片库里已有这些番号 (大小写不敏感) 的影片及其封面; 键为大写番号. 同号有多个条目时取第一个有封面的, 都没有就取第一个."""
        out: dict[str, LibraryCover] = {}
        unique = list(dict.fromkeys(numbers))
        async with self._session() as session:
            for start in range(0, len(unique), 400):
                chunk = unique[start : start + 400]
                stmt = (
                    sa_select(
                        col(Metadata.id),
                        col(Metadata.number),
                        col(Metadata.thumb_urls),
                        col(Metadata.poster_urls),
                        col(Metadata.extrafanart_urls),
                        col(Metadata.release),
                    )
                    .where(col(Metadata.number).collate("NOCASE").in_(chunk))
                    .order_by(col(Metadata.id))
                )
                conn = await session.connection()
                rows: list[Any] = list((await conn.execute(stmt)).all())
                for metadata_id, number, thumbs, posters, stills, release in rows:
                    if metadata_id is None:
                        continue
                    url = next(iter(thumbs or posters or []), None)
                    key = number.upper()
                    kept = out.get(key)
                    if kept is None or (kept.cover_url is None and url is not None):
                        first_source = next(iter((stills or {}).values()), [])
                        out[key] = LibraryCover(
                            metadata_id=metadata_id, cover_url=url, still_urls=list(first_source), release=release
                        )
        return out

    async def get_series_link_error(self, series_id: int) -> str | None:
        """本地系列最近一次解析失败的原因; 已有清单或没试过返回 None."""
        async with self._session() as session:
            link = await session.get(SeriesCatalogLink, series_id)
            return link.error if link is not None and link.catalog_id is None else None
