"""(fork) 片库「系列」页签: 每个系列一行. 只读.

列出的系列: 片库里至少有一部影片的; 只看收藏时改为全部收藏的系列 (片库里还没有影片的也列出, 影片数为 0).
发行日是 YYYY-MM-DD 文本, 空串与 NULL 一样当缺失: 不进最早 / 最晚, 按最新发行排序时缺失的总在最后.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import asc, desc, func, or_
from sqlalchemy import select as sa_select
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...enums import NameKind
from ..models import Metadata, Series, SortOrder, metadata_not_discarded
from ..search_pattern import LIKE_ESCAPE, contains_pattern  # (fork)
from .base import RepositoryMixinBase
from .localized_names import localized_match


class SeriesShelfSort(StrEnum):
    LATEST = "latest"
    NAME = "name"
    COUNT = "count"


@dataclass(frozen=True, slots=True)
class SeriesShelfRow:
    id: int
    name: str
    is_favorite: bool
    count: int
    release_first: str | None
    release_last: str | None
    #: 这个系列里影片最多的制作商, 同数取名字靠前的; 影片都没有制作商时为空.
    studio: str | None
    #: 发行日最晚的一部, 同一天取 id 大的; 没有影片时为空.
    latest_id: int | None
    latest_number: str | None


@dataclass(frozen=True, slots=True)
class _SeriesExtra:
    studio: str | None = None
    latest_id: int | None = None
    latest_number: str | None = None


class SeriesShelfRepoMixin(RepositoryMixinBase):
    async def series_shelf(
        self,
        *,
        search: str | None = None,
        favorite: bool = False,
        sort_by: SeriesShelfSort = SeriesShelfSort.LATEST,
        order: SortOrder = SortOrder.DESC,
        offset: int = 0,
        limit: int = 20,
    ) -> tuple[list[SeriesShelfRow], int]:
        release = func.nullif(col(Metadata.release), "")
        films = (
            select(
                col(Metadata.series).label("name"),
                func.count(col(Metadata.id)).label("films"),
                func.min(release).label("first"),
                func.max(release).label("last"),
            )
            .where(col(Metadata.series).is_not(None), metadata_not_discarded())  # (fork) 弃置片不计
            .group_by(col(Metadata.series))
            .subquery()
        )
        film_count = func.coalesce(films.c.films, 0)
        # 六列超出 sqlmodel ``select`` 的重载, 用 SQLAlchemy 的.
        base = sa_select(
            col(Series.id), col(Series.name), col(Series.is_favorite), film_count, films.c.first, films.c.last
        )
        if favorite:
            base = base.outerjoin(films, films.c.name == col(Series.name)).where(col(Series.is_favorite).is_(True))
        else:
            base = base.join(films, films.c.name == col(Series.name))
        if search:
            pattern = contains_pattern(search)
            base = base.where(
                or_(
                    col(Series.name).ilike(pattern, escape=LIKE_ESCAPE),
                    localized_match(NameKind.SERIES, Series.name, pattern),
                )
            )
        direction = asc if order is SortOrder.ASC else desc
        keys: list[Any]
        if sort_by is SeriesShelfSort.LATEST:
            # 布尔升序: 有发行日的 (假) 在前, 两个方向都把缺失的放最后.
            keys = [films.c.last.is_(None), direction(films.c.last)]
        elif sort_by is SeriesShelfSort.COUNT:
            keys = [direction(film_count)]
        else:
            keys = [direction(col(Series.name))]
        stmt = base.order_by(*keys, col(Series.id).asc()).offset(offset).limit(limit)
        async with self._session() as session:
            total = (await session.exec(select(func.count()).select_from(base.subquery()))).one()
            conn = await session.connection()
            rows = (await conn.execute(stmt)).all()
            extras = await self._series_extras(session, [str(row[1]) for row in rows])
        result: list[SeriesShelfRow] = []
        for series_id, name, is_favorite, count, first, last in rows:
            if series_id is None:
                continue
            extra = extras.get(name, _SeriesExtra())
            result.append(
                SeriesShelfRow(
                    id=series_id,
                    name=name,
                    is_favorite=bool(is_favorite),
                    count=int(count),
                    release_first=first,
                    release_last=last,
                    studio=extra.studio,
                    latest_id=extra.latest_id,
                    latest_number=extra.latest_number,
                )
            )
        return result, int(total)

    async def _series_extras(self, session: AsyncSession, names: Sequence[str]) -> dict[str, _SeriesExtra]:
        """一页系列的制作商与最新一部; 只查这一页, 不随全库系列数变慢."""
        if not names:
            return {}
        studio_rank = func.row_number().over(
            partition_by=col(Metadata.series),
            order_by=(func.count(col(Metadata.id)).desc(), col(Metadata.studio).asc()),
        )
        studios = (
            select(col(Metadata.series).label("name"), col(Metadata.studio).label("studio"), studio_rank.label("rank"))
            .where(col(Metadata.series).in_(names), col(Metadata.studio).is_not(None), col(Metadata.studio) != "")
            .group_by(col(Metadata.series), col(Metadata.studio))
            .subquery()
        )
        # SQLite 里 NULL 比任何值小、空串比非空串小, 倒序时缺发行日的自然排在最后.
        latest_rank = func.row_number().over(
            partition_by=col(Metadata.series), order_by=(col(Metadata.release).desc(), col(Metadata.id).desc())
        )
        latest = (
            select(
                col(Metadata.series).label("name"),
                col(Metadata.id).label("id"),
                col(Metadata.number).label("number"),
                latest_rank.label("rank"),
            )
            .where(col(Metadata.series).in_(names))
            .subquery()
        )
        studio_rows = (await session.exec(select(studios.c.name, studios.c.studio).where(studios.c.rank == 1))).all()
        latest_rows = (
            await session.exec(select(latest.c.name, latest.c.id, latest.c.number).where(latest.c.rank == 1))
        ).all()
        studio_of = {str(name): str(studio) for name, studio in studio_rows}
        extras: dict[str, _SeriesExtra] = {}
        for name, metadata_id, number in latest_rows:
            extras[str(name)] = _SeriesExtra(
                studio=studio_of.get(str(name)), latest_id=int(metadata_id), latest_number=str(number)
            )
        return extras
