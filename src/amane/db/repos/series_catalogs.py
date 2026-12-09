"""系列补全清单: 清单与作品的读写, 以及按番号现算的「有视频 / 只有资料 / 没有」状态."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case
from sqlalchemy.sql.elements import ColumnElement
from sqlmodel import col, exists, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from ...crawlers.models import SeriesWork
from ...crawlers.work_number import canonical_number, limited_edition_numbers
from ..models import (
    MediaFile,
    Metadata,
    Series,
    SeriesCatalog,
    SeriesCatalogLink,
    SeriesCatalogWork,
    SeriesWorkStatus,
    metadata_number_matches,
)
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


@dataclass(frozen=True)
class SeriesRef:
    id: int
    name: str


@dataclass(frozen=True)
class SeriesWorkRow:
    work: SeriesCatalogWork
    status: SeriesWorkStatus
    limited: bool = False
    """FANZA 限定版 (见 ``limited_edition_numbers``): 不计入各类计数."""


@dataclass(frozen=True)
class SeriesCatalogSummary:
    catalog: SeriesCatalog
    series: list[SeriesRef]
    counts: Counter[SeriesWorkStatus]
    """``MISSING`` 不含来源已无的作品: 它们没法再刮削, 不算缺口."""
    new: int
    total: int
    limited: int = 0


@dataclass(frozen=True)
class SeriesCatalogDetail:
    catalog: SeriesCatalog
    series: list[SeriesRef]
    works: list[SeriesWorkRow]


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
        async with self._session() as session:
            stmt = select(Series).where(has_films, ~linked).order_by(col(Series.id))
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

    async def list_series_catalog_ids(self) -> list[int]:
        async with self._session() as session:
            rows = (await session.exec(select(SeriesCatalog).order_by(col(SeriesCatalog.id)))).all()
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
            stmt = select(SeriesCatalogWork).where(col(SeriesCatalogWork.catalog_id) == catalog_id)
            existing = {row.number: row for row in (await session.exec(stmt)).all()}
            seen: set[str] = set()
            added = 0
            for work in works:
                number = work.number.upper()
                if number in seen:
                    continue
                seen.add(number)
                row = existing.get(number)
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

    async def mark_series_works_seen(self, catalog_ids: Sequence[int] | None = None) -> int:
        """清除「新」标记; ``catalog_ids`` 为空表示全部清单. 返回清除的作品数."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = update(SeriesCatalogWork).where(col(SeriesCatalogWork.is_new))
            if catalog_ids is not None:
                stmt = stmt.where(col(SeriesCatalogWork.catalog_id).in_(list(catalog_ids)))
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
            numbers: dict[int, list[str]] = {i: [] for i in ids}
            for work, _status in rows:
                numbers[work.catalog_id].append(work.number)
            limited_by_catalog = {i: limited_edition_numbers(n) for i, n in numbers.items()}
            counts: dict[int, Counter[SeriesWorkStatus]] = {i: Counter() for i in ids}
            new: Counter[int] = Counter()
            total: Counter[int] = Counter()
            limited: Counter[int] = Counter()
            for work, raw_status in rows:
                catalog_id = work.catalog_id
                if canonical_number(work.number) in limited_by_catalog[catalog_id]:
                    limited[catalog_id] += 1
                    continue
                status = SeriesWorkStatus(raw_status)
                total[catalog_id] += 1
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
            )
            for catalog in catalogs
            if catalog.id is not None
        ]
        summaries.sort(key=lambda s: (-s.counts[SeriesWorkStatus.MISSING], s.catalog.name, s.catalog.id))
        return summaries

    async def list_unresolved_series(self) -> list[UnresolvedSeries]:
        async with self._session() as session:
            stmt = (
                select(Series, SeriesCatalogLink)
                .join(SeriesCatalogLink, col(SeriesCatalogLink.series_id) == col(Series.id))
                .where(col(SeriesCatalogLink.catalog_id).is_(None))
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
            limited = limited_edition_numbers(w.number for w, _ in found)
            works = [
                SeriesWorkRow(work=w, status=SeriesWorkStatus(s), limited=canonical_number(w.number) in limited)
                for w, s in found
            ]
        return SeriesCatalogDetail(catalog=catalog, series=series, works=works)

    async def get_series_link_error(self, series_id: int) -> str | None:
        """本地系列最近一次解析失败的原因; 已有清单或没试过返回 None."""
        async with self._session() as session:
            link = await session.get(SeriesCatalogLink, series_id)
            return link.error if link is not None and link.catalog_id is None else None
