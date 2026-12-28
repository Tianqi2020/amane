"""(fork) 分类浏览页的海报模式: 每个分类取一部代表影片的海报.

代表影片 = 这个分类里有海报、发行日最晚的一部 (发行日缺失的排最后, 同一天按 id 大的在前). 只读.
系列另给最新的 4 部供前端拼 2x2 封面; 同号的几个条目只算一部, 不足 4 部时不给.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func
from sqlalchemy import select as sa_select
from sqlmodel import col, select

from ...utils.collections import unique_ids
from ..models import FacetKind, Metadata, metadata_not_discarded
from .base import RepositoryMixinBase
from .facet_helpers import LINK_FACETS, SCALAR_FACETS

MOSAIC_SIZE = 4
#: 同号的兄弟条目会占掉名次, 多取几部再按番号去重.
_MOSAIC_CANDIDATES = MOSAIC_SIZE * 3


@dataclass(frozen=True, slots=True)
class FacetCover:
    metadata_id: int
    number: str
    poster_url: str
    #: 只有系列、且凑得齐 4 部时给, 新的在前 (第一张就是 ``poster_url``).
    mosaic_urls: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SeriesFilm:
    metadata_id: int
    number: str
    release: str | None
    cover_url: str
    still_urls: tuple[str, ...] = ()


class FacetCoversRepoMixin(RepositoryMixinBase):
    async def facet_covers(self, kind: FacetKind, facet_ids: Sequence[int]) -> dict[int, FacetCover]:
        """分类 id → 代表影片; 没有带海报影片的分类不在结果里. 不认识的分类类型返回空."""
        ids = unique_ids(facet_ids)
        if not ids:
            return {}
        if kind in LINK_FACETS:
            spec = LINK_FACETS[kind]
            facet_col = col(spec.link_fk)
            facet_table = spec.link
            on = col(spec.link.metadata_id) == col(Metadata.id)
        elif kind in SCALAR_FACETS:
            scalar = SCALAR_FACETS[kind]
            facet_col = col(scalar.entity.id)
            facet_table = scalar.entity
            on = scalar.meta_col == col(scalar.entity.name)
        else:
            return {}
        # SQLite 里 NULL 比任何值小, 倒序时自然排在最后; 发行日是 YYYY-MM-DD 文本, 空串同样排最后.
        rank = func.row_number().over(
            partition_by=facet_col, order_by=(col(Metadata.release).desc(), col(Metadata.id).desc())
        )
        ranked = (
            select(facet_col.label("facet_id"), col(Metadata.id).label("metadata_id"), rank.label("rank"))
            .select_from(facet_table)
            .join(Metadata, on)
            .where(
                facet_col.in_(ids),
                func.json_array_length(col(Metadata.poster_urls)) > 0,
                metadata_not_discarded(),  # (fork) 弃置片不当代表封面
            )
            .subquery()
        )
        stmt = (
            select(
                ranked.c.facet_id,
                col(Metadata.id),
                col(Metadata.number),
                func.json_extract(col(Metadata.poster_urls), "$[0]"),
            )
            .join_from(ranked, Metadata, col(Metadata.id) == ranked.c.metadata_id)
            .where(ranked.c.rank <= (_MOSAIC_CANDIDATES if kind is FacetKind.SERIES else 1))
            .order_by(ranked.c.facet_id, ranked.c.rank)
        )
        async with self._session() as session:
            rows = (await session.exec(stmt)).all()
        films: dict[int, dict[str, tuple[int, str, str]]] = {}
        for facet_id, metadata_id, number, url in rows:
            if metadata_id is not None and url:
                films.setdefault(int(facet_id), {}).setdefault(
                    str(number).upper(), (int(metadata_id), str(number), str(url))
                )
        result: dict[int, FacetCover] = {}
        for facet_id, by_number in films.items():
            newest = list(by_number.values())[:MOSAIC_SIZE]
            metadata_id, number, url = newest[0]
            mosaic = tuple(item[2] for item in newest) if len(newest) == MOSAIC_SIZE else ()
            result[facet_id] = FacetCover(metadata_id=metadata_id, number=number, poster_url=url, mosaic_urls=mosaic)
        return result

    async def latest_series_films(self, names: Sequence[str]) -> dict[str, list[SeriesFilm]]:
        """(fork) 系列名 → 片库里最新发行的至多 4 部 (有图、未弃置, 同号只算一部), 供系列补全总览的封面.

        图的取法同 ``library_covers_by_number``: 先横版 (``thumb_urls``), 没有再用海报."""
        wanted = list(dict.fromkeys(names))
        cover = func.coalesce(
            func.json_extract(col(Metadata.thumb_urls), "$[0]"), func.json_extract(col(Metadata.poster_urls), "$[0]")
        )
        rank = func.row_number().over(
            partition_by=col(Metadata.series), order_by=(col(Metadata.release).desc(), col(Metadata.id).desc())
        )
        found: dict[str, dict[str, SeriesFilm]] = {}
        async with self._session() as session:
            for offset in range(0, len(wanted), 500):
                ranked = (
                    select(col(Metadata.id).label("id"), cover.label("cover"), rank.label("rank"))
                    .where(
                        col(Metadata.series).in_(wanted[offset : offset + 500]),
                        cover.is_not(None),
                        metadata_not_discarded(),
                    )
                    .subquery()
                )
                # 只取要用的列: 整行带着几十 KB 的 ``raw``
                stmt = (
                    sa_select(
                        col(Metadata.id),
                        col(Metadata.number),
                        col(Metadata.release),
                        col(Metadata.series),
                        col(Metadata.extrafanart_urls),
                        ranked.c.cover,
                    )
                    .join_from(ranked, Metadata, col(Metadata.id) == ranked.c.id)
                    .where(ranked.c.rank <= _MOSAIC_CANDIDATES)
                    .order_by(ranked.c.rank)
                )
                conn = await session.connection()
                for film_id, number, release, series, extrafanart, url in (await conn.execute(stmt)).all():
                    if film_id is None or series is None or not url:
                        continue
                    stills = next(iter((extrafanart or {}).values()), [])
                    found.setdefault(series, {}).setdefault(
                        number.upper(), SeriesFilm(film_id, number, release, str(url), tuple(stills))
                    )
        return {name: list(by_number.values())[:MOSAIC_SIZE] for name, by_number in found.items()}
