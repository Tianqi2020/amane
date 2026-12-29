"""(fork) 「暂时找不到」记录的数据访问 (业务见 ``amane.handlers.source_gaps``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import delete, func, tuple_
from sqlmodel import col, select

from ...enums import CompletenessItem, MetadataField, SiteName
from ..models import Metadata, Resource, metadata_not_discarded
from ..source_gap_models import SourceGap
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

DEAD_URL_STATES = ("nosource", "partial")
"""算进完整度「暂时找不到」的状态 (与 ``db.completeness`` 同一口径)."""


class SourceGapsRepoMixin(RepositoryMixinBase):
    async def source_gaps(self, metadata_ids: Collection[int] | None = None) -> list[SourceGap]:
        """这些影片的记录; ``metadata_ids`` 不给时取全部."""
        async with self._session() as session:
            if metadata_ids is None:
                return list((await session.exec(select(SourceGap))).all())
            out: list[SourceGap] = []
            for batch in chunks(sorted(set(metadata_ids))):
                rows = await session.exec(select(SourceGap).where(col(SourceGap.metadata_id).in_(batch)))
                out.extend(rows.all())
            return out

    async def dead_url_items(self, metadata_ids: Collection[int]) -> dict[int, frozenset[CompletenessItem]]:
        """这些影片里「地址都不能用」且记为暂时找不到的项 (``completeness.evaluate`` 的 ``dead``)."""
        known = {str(item) for item in CompletenessItem}
        out: dict[int, set[CompletenessItem]] = {}
        for row in await self.source_gaps(metadata_ids):
            if row.kind == "dead_urls" and row.state in DEAD_URL_STATES and row.item in known:
                out.setdefault(row.metadata_id, set()).add(CompletenessItem(row.item))
        return {k: frozenset(v) for k, v in out.items()}

    async def nfo_plot_metadata_ids(self) -> list[int]:
        """简介取自旧 NFO 的片 (``field_sources``), 不含弃置的."""
        source = func.json_extract(col(Metadata.field_sources), f"$.{MetadataField.PLOT}")
        async with self._session() as session:
            rows = await session.exec(
                select(col(Metadata.id)).where(
                    source.startswith(str(SiteName.LOCAL_NFO), autoescape=True), metadata_not_discarded()
                )
            )
            return [i for i in rows.all() if i is not None]

    async def placeholder_resource_keys(self, keys: Collection[str]) -> set[str]:
        """``keys`` 里资源表有行、且被认成占位图的."""
        found: set[str] = set()
        async with self._session() as session:
            for batch in chunks(sorted(set(keys))):
                rows = await session.exec(
                    select(col(Resource.url)).where(
                        col(Resource.url).in_(batch),
                        func.json_extract(col(Resource.meta), "$.placeholder").is_not(None),
                    )
                )
                found.update(rows.all())
        return found

    async def save_source_gaps(self, rows: Sequence[SourceGap]) -> None:
        """按 (影片, 项) 新增或整行替换."""
        if not rows:
            return
        async with self._write_session() as session:
            for row in rows:
                await session.merge(SourceGap(**row.model_dump()))
            await session.commit()

    async def delete_source_gaps(self, keys: Collection[tuple[int, str]]) -> None:
        if not keys:
            return
        async with self._write_session() as session:
            for batch in chunks(sorted(set(keys))):
                await session.exec(
                    delete(SourceGap).where(tuple_(col(SourceGap.metadata_id), col(SourceGap.item)).in_(batch))  # type: ignore[call-overload]
                )
            await session.commit()

    async def source_gap_counts(self) -> dict[tuple[str, str], int]:
        """(项, 状态) → 部数; 不含弃置的片."""
        async with self._session() as session:
            rows = await session.exec(
                select(col(SourceGap.item), col(SourceGap.state), func.count())
                .join(Metadata, col(Metadata.id) == col(SourceGap.metadata_id))
                .where(metadata_not_discarded())
                .group_by(col(SourceGap.item), col(SourceGap.state))
            )
            return {(item, state): int(count) for item, state, count in rows.all()}
