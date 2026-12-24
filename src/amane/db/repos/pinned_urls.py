"""用户指定详情页网址的数据访问 (fork 自有; 业务见 ``amane.aggregate.pinned``)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlmodel import col, select

from ...undo import recording  # (fork)
from ..pinned_url_models import PinnedSourceUrl
from .base import RepositoryMixinBase


class PinnedUrlsRepoMixin(RepositoryMixinBase):
    async def list_pinned_urls(self, metadata_id: int) -> list[PinnedSourceUrl]:
        """一部片指定过的全部站, 按站名排序."""
        async with self._session() as session:
            rows = await session.exec(
                select(PinnedSourceUrl)
                .where(PinnedSourceUrl.metadata_id == metadata_id)
                .order_by(col(PinnedSourceUrl.site))
            )
            return list(rows.all())

    async def set_pinned_url(self, metadata_id: int, site: str, url: str) -> PinnedSourceUrl:
        """指定 (或改) 一个站的详情页网址; 网址没变时不动指定时间."""
        async with self._write_session() as session:
            row = (
                await session.exec(
                    select(PinnedSourceUrl).where(
                        PinnedSourceUrl.metadata_id == metadata_id, PinnedSourceUrl.site == site
                    )
                )
            ).first()
            if row is None:
                row = PinnedSourceUrl(metadata_id=metadata_id, site=site, url=url)
            elif row.url != url:
                row.url, row.updated_at = url, datetime.now(UTC)
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def delete_pinned_url(self, metadata_id: int, site: str) -> bool:
        """取消一个站的指定; 没有这条时返回 ``False``."""
        async with (
            self._write_session() as session,
            recording(
                session,
                kind="pinned_url_delete",
                title=f"删除指定链接: {site}",
                action="delete",
                entity="metadata",
                entity_id=metadata_id,
            ) as entry,
        ):
            row = (
                await session.exec(
                    select(PinnedSourceUrl).where(
                        PinnedSourceUrl.metadata_id == metadata_id, PinnedSourceUrl.site == site
                    )
                )
            ).first()
            if row is None:
                return False
            await entry.capture(str(PinnedSourceUrl.__tablename__), [row.id])
            await session.delete(row)
            await entry.commit()
            return True
