"""(fork) 分类浏览页的海报模式: 每个分类取一部代表影片的海报.

代表影片 = 这个分类里有海报、发行日最晚的一部 (发行日缺失的排最后, 同一天按 id 大的在前). 只读.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func
from sqlmodel import col, select

from ...utils.collections import unique_ids
from ..models import FacetKind, Metadata, metadata_not_discarded
from .base import RepositoryMixinBase
from .facet_helpers import LINK_FACETS, SCALAR_FACETS


@dataclass(frozen=True, slots=True)
class FacetCover:
    metadata_id: int
    number: str
    poster_url: str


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
            .where(ranked.c.rank == 1)
        )
        async with self._session() as session:
            rows = (await session.exec(stmt)).all()
        return {
            int(facet_id): FacetCover(metadata_id=int(metadata_id), number=str(number), poster_url=str(url))
            for facet_id, metadata_id, number, url in rows
            if metadata_id is not None and url
        }
