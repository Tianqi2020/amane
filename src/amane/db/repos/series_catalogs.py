"""系列补全清单: 清单与作品的读写, 以及按番号现算的「有视频 / 只有资料 / 没有」状态."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import case
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, exists, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from ...crawlers.models import SeriesWork
from ...crawlers.series_numbers import group_same_work, merge_columns, normalize_works, pick_primary
from ...crawlers.work_editions import CatalogEntry, Edition, classify_editions, editions_of, other_edition_numbers
from ...crawlers.work_formats import WorkFormat, chosen_formats, format_counts, shown_formats, work_format
from ...crawlers.work_number import canonical_number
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
    metadata_number_matches,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock
from .series_catalog_links import (
    FOREIGN_LINK_ERROR,
    FilmCatalogMatch,
    LinkPruneReport,
    catalog_by_films,
    foreign_reason,
    prune_links,
)


@dataclass(frozen=True)
class SeriesRef:
    id: int
    name: str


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
    """(fork) 画面形态 (``crawlers/work_formats.py``)."""


@dataclass(frozen=True)
class CatalogFormats:
    """(fork) 清单里的画面形态与这次显示哪些: 没显示的形态不计入计数、新片与代表作."""

    counts: dict[WorkFormat, int]
    """各形态的正片部数 (清单只有非正片时按全部作品数), 只列出现过的形态."""
    shown: frozenset[WorkFormat]
    chosen: bool
    """用户为这个清单选过 (且选的形态仍在清单里); 否则 ``shown`` 是部数最多的一种."""


def catalog_formats(catalog: SeriesCatalog, works: Sequence[tuple[str | None, bool]]) -> CatalogFormats:
    """``works``: 清单全部作品的 (标题, 是否非正片)."""
    originals = [title for title, limited in works if not limited]
    counts = format_counts(originals or [title for title, _ in works])
    chosen = chosen_formats(catalog.shown_formats, counts)
    return CatalogFormats(counts=counts, shown=shown_formats(catalog.shown_formats, counts), chosen=chosen is not None)


@dataclass(frozen=True)
class WorkTraitsUpdate:
    """r18dev 补来的片长与相关分类 (种类判定用)."""

    work_id: int
    runtime_mins: int | None
    category_ids: list[int]


@dataclass(frozen=True)
class WorkKindUpdate:
    """一次分类的结果; 人工分类的作品落库时跳过."""

    work_id: int
    kind: SeriesWorkKind
    source: SeriesKindSource | None
    reason: str | None
    of: str | None
    version: int


@dataclass(frozen=True)
class LibraryCover:
    """片库里与清单作品同号的影片: 用它的封面代替下载."""

    metadata_id: int
    cover_url: str | None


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
    cover: SeriesCatalogWork | None = None
    """(fork) 总览海报用的代表作: 正片里片库有的最新一部, 片库一部都没有时取最新一部; 清单没有正片为空."""
    formats: CatalogFormats = field(default_factory=lambda: CatalogFormats({}, frozenset({WorkFormat.FLAT}), False))
    """(fork) 以上各项只算显示的画面形态 (``CatalogFormats``)."""


@dataclass(frozen=True)
class SeriesCatalogDetail:
    catalog: SeriesCatalog
    series: list[SeriesRef]
    works: list[SeriesWorkRow]
    formats: CatalogFormats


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


def _status_expr() -> ColumnElement[str]:
    """作品对应的本地状态; 与 ``Metadata`` 按番号 (大小写不敏感) 外连接, 必须先 ``outerjoin(Metadata, …)``."""
    has_file = exists(select(col(MediaFile.id)).where(col(MediaFile.metadata_id) == col(Metadata.id)))
    return case(
        (col(Metadata.id).is_(None), SeriesWorkStatus.MISSING.value),
        (has_file, SeriesWorkStatus.OWNED.value),
        else_=SeriesWorkStatus.METADATA_ONLY.value,
    )


def is_kind_unsure(work: SeriesCatalogWork) -> bool:
    """种类「拿不准」: 暂按正片、判定来源是规则、规则版本 0 (= 待大模型判定 / 大模型也拿不准, 下次分类再问).

    规则与大模型的正式结论都带当前规则版本 (>= 1), 人工分类的来源是 ``manual``, 都不算.
    """
    return work.kind is SeriesWorkKind.ORIGINAL and work.kind_source is SeriesKindSource.RULE and work.kind_version == 0


_STATUS_RANK = {
    SeriesWorkStatus.OWNED.value: 2,
    SeriesWorkStatus.METADATA_ONLY.value: 1,
    SeriesWorkStatus.MISSING.value: 0,
}


def _one_row_per_work[W: SeriesCatalogWork](rows: Sequence[tuple[W, str]]) -> list[tuple[W, str]]:
    """同号有多个条目 (兄弟条目, 见 ``Metadata.variant``) 时按番号外连接会给同一作品出多行; 每个作品只留一行,
    状态取最好的 (有文件 > 只有资料 > 缺), 保持首次出现的顺序."""
    best: dict[int, tuple[W, str]] = {}
    for work, status in rows:
        key = work.id if work.id is not None else id(work)
        kept = best.get(key)
        if kept is None or _STATUS_RANK[status] > _STATUS_RANK[kept[1]]:
            best[key] = (work, status)
    return list(best.values())


class SeriesCatalogsRepoMixin(RepositoryMixinBase):
    # --- 解析: 本地系列 ↔ DMM 系列 ID ---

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

    async def mark_series_unresolved(self, series_id: int, error: str) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            link = await session.get(SeriesCatalogLink, series_id)
            if link is None:
                link = SeriesCatalogLink(series_id=series_id)
            link.catalog_id = None
            link.error = error
            link.checked_at = _utcnow()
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

    async def apply_series_works(self, catalog_id: int, works: Sequence[SeriesWork], name: str | None = None) -> int:
        """合并一次刷新的结果, 返回新出现的作品数. 只增不删: 来源不再给出的作品保留并标 ``in_source = False``.

        首次刷新带入的作品不算新; 之后新出现的标 ``is_new``, 直到用户标为已看.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            catalog = await session.get(SeriesCatalog, catalog_id)
            if catalog is None:
                return 0
            now = _utcnow()
            works = normalize_works(works)  # 同一部作品只留一条
            stmt = select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id) == catalog_id)
            existing_rows = list((await session.exec(stmt)).all())
            await self._consolidate_works(session, existing_rows)
            existing = {row.number: row for row in existing_rows}
            by_cid = {row.content_id.lower(): row for row in existing_rows if row.content_id}
            seen: set[str] = set()
            added = 0
            for work in works:
                number = work.number.upper()
                if number in seen:
                    continue
                seen.add(number)
                row = existing.get(number)
                if row is None and work.content_id:
                    row = by_cid.get(work.content_id.lower())  # 同一个 cid 换了番号写法: 还是那一部
                    if row is not None:
                        if row.number in seen:
                            continue
                        seen.add(row.number)
                if row is None:
                    session.add(
                        SeriesCatalogWork(
                            catalog_id=catalog_id,
                            number=number,
                            content_id=work.content_id,
                            title=work.title,
                            release=work.release,
                            cover_url=work.cover_url,
                            actors=work.actors,
                            first_seen_at=now,
                            is_new=catalog.initialized,
                        )
                    )
                    added += 1
                    continue
                row.content_id = work.content_id or row.content_id
                row.title = work.title or row.title
                row.release = work.release or row.release
                row.cover_url = work.cover_url or row.cover_url
                row.actors = work.actors or row.actors
                row.in_source = True
                session.add(row)
            for number, row in existing.items():
                if number not in seen and row.in_source:
                    row.in_source = False
                    session.add(row)
            catalog.initialized = True
            catalog.refreshed_at = now
            catalog.refresh_error = None
            if name:
                catalog.name = name
            session.add(catalog)
            await session.commit()
            return added

    @staticmethod
    async def _consolidate_works(session: AsyncSession, rows: list[SeriesCatalogWork]) -> int:
        """同一清单里指向同一部作品的条目 (同 cid 或番号修正后相同, 见 ``crawlers.series_numbers``) 并成一条; 返回并掉的条数.

        ``rows`` 就地更新 (去掉并掉的). 人工判定的种类原样保留.
        """
        columns = (
            "number",
            "content_id",
            "title",
            "release",
            "cover_url",
            "actors",
            "first_seen_at",
            "is_new",
            "in_source",
            "runtime_mins",
            "category_ids",
            "kind",
            "kind_source",
            "kind_reason",
            "kind_of",
            "kind_version",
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
        if not dropped:
            return 0
        for row in dropped:
            await session.delete(row)
        await session.flush()  # 先删再改号: (catalog_id, number) 唯一
        for row, merged in keepers:
            for column, value in merged.items():
                setattr(row, column, value)
            session.add(row)
        gone = {id(r) for r in dropped}
        rows[:] = [r for r in rows if id(r) not in gone]
        return len(dropped)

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
            if subscribed:
                stmt = stmt.where(col(SeriesCatalog.subscribed_at).is_(None)).values(subscribed_at=_utcnow())
            else:
                stmt = stmt.where(col(SeriesCatalog.subscribed_at).is_not(None)).values(subscribed_at=None)
            result = await session.exec(stmt)
            await session.commit()
            return result.rowcount or 0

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
            stmt = select(SeriesCatalogWork, _status_expr()).outerjoin(
                Metadata, metadata_number_matches(col(SeriesCatalogWork.number))
            )
            rows = _one_row_per_work((await session.exec(stmt)).all())
            entries: dict[int, list[CatalogEntry]] = {i: [] for i in ids}
            for work, _status in rows:
                entries[work.catalog_id].append(CatalogEntry(work.number, work.content_id, work.title))
            limited_by_catalog = {i: other_edition_numbers(n) for i, n in entries.items()}

            def is_limited(work: SeriesCatalogWork) -> bool:
                return (
                    work.kind is not SeriesWorkKind.ORIGINAL
                    or canonical_number(work.number) in limited_by_catalog[work.catalog_id]
                )

            titles: dict[int, list[tuple[str | None, bool]]] = {i: [] for i in ids}
            for work, _status in rows:
                titles[work.catalog_id].append((work.title, is_limited(work)))
            formats = {c.id: catalog_formats(c, titles[c.id]) for c in catalogs if c.id is not None}
            counts: dict[int, Counter[SeriesWorkStatus]] = {i: Counter() for i in ids}
            new: Counter[int] = Counter()
            total: Counter[int] = Counter()
            limited: Counter[int] = Counter()
            limited_kinds: dict[int, Counter[SeriesWorkKind]] = {i: Counter() for i in ids}
            unsure: Counter[int] = Counter()
            covers: dict[int, tuple[tuple[bool, str, str], SeriesCatalogWork]] = {}
            for work, raw_status in rows:
                catalog_id = work.catalog_id
                if work_format(work.title) not in formats[catalog_id].shown:
                    continue
                if is_limited(work):
                    limited[catalog_id] += 1
                    limited_kinds[catalog_id][
                        SeriesWorkKind.EDITION if work.kind is SeriesWorkKind.ORIGINAL else work.kind
                    ] += 1
                    continue
                status = SeriesWorkStatus(raw_status)
                cover_key = (status is not SeriesWorkStatus.MISSING, work.release or "", work.number)
                if catalog_id not in covers or cover_key > covers[catalog_id][0]:
                    covers[catalog_id] = (cover_key, work)
                total[catalog_id] += 1
                if is_kind_unsure(work):
                    unsure[catalog_id] += 1
                if status is not SeriesWorkStatus.MISSING or work.in_source:
                    counts[catalog_id][status] += 1
                if work.is_new:
                    new[catalog_id] += 1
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
                cover=covers[catalog.id][1] if catalog.id in covers else None,
                formats=formats[catalog.id],
            )
            for catalog in catalogs
            if catalog.id is not None
        ]
        summaries.sort(key=lambda s: (-s.counts[SeriesWorkStatus.MISSING], s.catalog.name, s.catalog.id))
        return summaries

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
        entries: dict[int, list[CatalogEntry]] = {i: [] for i in catalog_ids}
        kinds: dict[int, list[SeriesWorkKind]] = {i: [] for i in catalog_ids}
        works = await session.exec(select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id).in_(catalog_ids)))
        for work in works.all():
            entries[work.catalog_id].append(CatalogEntry(work.number, work.content_id, work.title))
            kinds[work.catalog_id].append(work.kind)
        limited = {i: other_edition_numbers(n) for i, n in entries.items()}
        # (fork) 没显示的画面形态不提醒 (与计数同口径)
        catalogs = (await session.exec(select(SeriesCatalog).where(col(SeriesCatalog.id).in_(catalog_ids)))).all()
        shown = {
            c.id: catalog_formats(
                c,
                [
                    (e.title, kind is not SeriesWorkKind.ORIGINAL or canonical_number(e.number) in limited[c.id])
                    for e, kind in zip(entries[c.id], kinds[c.id], strict=True)
                ],
            ).shown
            for c in catalogs
            if c.id is not None
        }
        return [
            (w, name)
            for w, name in rows
            if canonical_number(w.number) not in limited[w.catalog_id] and work_format(w.title) in shown[w.catalog_id]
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
        """没能确定 DMM 系列 ID 的本地系列; 名下已经没有影片的不列 (刷新也不再解析它, 见 ``list_series_without_catalog``)."""
        async with self._session() as session:
            has_films = exists(select(col(Metadata.id)).where(col(Metadata.series) == col(Series.name)))
            stmt = (
                select(Series, SeriesCatalogLink)
                .join(SeriesCatalogLink, col(SeriesCatalogLink.series_id) == col(Series.id))
                .where(col(SeriesCatalogLink.catalog_id).is_(None), has_films)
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
                .order_by(col(SeriesCatalogWork.release).desc(), col(SeriesCatalogWork.number))
            )
            found = _one_row_per_work((await session.exec(stmt)).all())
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
                )
                for w, s in found
            ]
        formats = catalog_formats(catalog, [(row.work.title, row.limited) for row in works])
        return SeriesCatalogDetail(catalog=catalog, series=series, works=works, formats=formats)

    # --- 作品种类 (``handlers/series_classify.py``) ---

    async def list_series_catalog_works(self, catalog_id: int) -> list[SeriesCatalogWork]:
        async with self._session() as session:
            stmt = select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id) == catalog_id)
            return list((await session.exec(stmt.order_by(col(SeriesCatalogWork.id)))).all())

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
                    select(Metadata.id, Metadata.number, Metadata.thumb_urls, Metadata.poster_urls)
                    .where(col(Metadata.number).collate("NOCASE").in_(chunk))
                    .order_by(col(Metadata.id))
                )
                for metadata_id, number, thumbs, posters in (await session.exec(stmt)).all():
                    if metadata_id is None:
                        continue
                    url = next(iter(thumbs or posters or []), None)
                    key = number.upper()
                    kept = out.get(key)
                    if kept is None or (kept.cover_url is None and url is not None):
                        out[key] = LibraryCover(metadata_id=metadata_id, cover_url=url)
        return out

    async def get_series_link_error(self, series_id: int) -> str | None:
        """本地系列最近一次解析失败的原因; 已有清单或没试过返回 None."""
        async with self._session() as session:
            link = await session.get(SeriesCatalogLink, series_id)
            return link.error if link is not None and link.catalog_id is None else None
