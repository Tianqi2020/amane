from collections.abc import Collection, Sequence
from datetime import UTC, datetime

from sqlmodel import col, select

from ..models import OrganizeHistory
from .base import RepositoryMixinBase, acquire_write_lock, chunks


class OrganizeHistoryRepoMixin(RepositoryMixinBase):
    """整理成功后留下的「从哪来」记录, 见 ``OrganizeHistory``."""

    async def add_organize_history(
        self,
        *,
        media_file_id: int,
        metadata_id: int | None,
        number: str | None,
        source_library_id: int,
        source_path: str,
        dest_path: str,
        dest_library_id: int | None,
        organized_at: datetime | None = None,
        backfilled: bool = False,
    ) -> OrganizeHistory:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = OrganizeHistory(
                media_file_id=media_file_id,
                metadata_id=metadata_id,
                number=number,
                source_library_id=source_library_id,
                source_path=source_path,
                dest_path=dest_path,
                dest_library_id=dest_library_id,
                backfilled=backfilled,
            )
            if organized_at is not None:
                row.organized_at = organized_at
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def list_organize_history(self, *, media_file_id: int) -> list[OrganizeHistory]:
        """一个文件的全部整理记录, 新的在后."""
        async with self._session() as session:
            stmt = (
                select(OrganizeHistory)
                .where(col(OrganizeHistory.media_file_id) == media_file_id)
                .order_by(col(OrganizeHistory.id))
            )
            return list((await session.exec(stmt)).all())

    async def latest_sources(self, dest_library_id: int, skip: Collection[int] = ()) -> dict[int, int]:
        """(fork) 整理进过本库的文件 -> 沿整理记录往前最近的一个来源库; 本库与 ``skip`` 里的库只是中转, 不算."""
        arrived = select(col(OrganizeHistory.media_file_id)).where(
            col(OrganizeHistory.dest_library_id) == dest_library_id
        )
        async with self._session() as session:
            stmt = (
                select(col(OrganizeHistory.media_file_id), col(OrganizeHistory.source_library_id))
                .where(
                    col(OrganizeHistory.media_file_id).in_(arrived),
                    col(OrganizeHistory.source_library_id).not_in({dest_library_id, *skip}),
                )
                .order_by(col(OrganizeHistory.id))
            )
            return dict((await session.exec(stmt)).all())

    async def list_organize_history_by_source_library(self, source_library_id: int) -> list[OrganizeHistory]:
        """某源库的全部整理记录 (含已清除的), 按 id 升序."""
        async with self._session() as session:
            stmt = (
                select(OrganizeHistory)
                .where(col(OrganizeHistory.source_library_id) == source_library_id)
                .order_by(col(OrganizeHistory.id))
            )
            return list((await session.exec(stmt)).all())

    async def list_organize_history_by_ids(self, history_ids: Sequence[int]) -> list[OrganizeHistory]:
        if not history_ids:
            return []
        async with self._session() as session:
            found: list[OrganizeHistory] = []
            for part in chunks(sorted(set(history_ids))):
                stmt = select(OrganizeHistory).where(col(OrganizeHistory.id).in_(part))
                found.extend((await session.exec(stmt.order_by(col(OrganizeHistory.id)))).all())
            return found

    async def mark_organize_history_cleaned(self, history_ids: Sequence[int], *, batch: str | None) -> int:
        """记下旧文件已清除 (再次清除时覆盖时间与批次), 返回改动行数."""
        if not history_ids:
            return 0
        now = datetime.now(UTC)
        changed = 0
        async with self._write_session() as session:
            await acquire_write_lock(session)
            for part in chunks(sorted(set(history_ids))):
                rows = (await session.exec(select(OrganizeHistory).where(col(OrganizeHistory.id).in_(part)))).all()
                for row in rows:
                    row.cleaned_at = now
                    row.cleanup_batch = batch
                    session.add(row)
                    changed += 1
            await session.commit()
        return changed
