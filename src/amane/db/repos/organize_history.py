from collections.abc import Sequence
from datetime import UTC, datetime

from sqlmodel import col, or_, select, update

from ..models import MediaFile, OrganizeHistory, OrganizeIntent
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

    async def adopt_organize_history(self, media_file_id: int, dest_path: str) -> None:
        """(fork, Q627) 弃置后放回的文件换了行号: 整理到这个路径、而原行已经没了的来源记录与整理意图改指新行."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            stmt = (
                update(OrganizeHistory)
                .where(
                    col(OrganizeHistory.dest_path) == dest_path,
                    col(OrganizeHistory.media_file_id).not_in(select(col(MediaFile.id))),
                )
                .values(media_file_id=media_file_id)
            )
            await session.exec(stmt)
            # 没做完的整理意图同样按路径改指新行, 否则对账按旧行号找不到文件, 撤销没放回这张表.
            # 中断在「已挪、未提交」时库行还在 source_path: 两头哪一头是放回的路径都接管.
            await session.exec(
                update(OrganizeIntent)
                .where(
                    or_(col(OrganizeIntent.dest_path) == dest_path, col(OrganizeIntent.source_path) == dest_path),
                    col(OrganizeIntent.media_file_id).not_in(select(col(MediaFile.id))),
                )
                .values(media_file_id=media_file_id)
            )
            await session.commit()

    async def list_organize_history(self, *, media_file_id: int) -> list[OrganizeHistory]:
        """一个文件的全部整理记录, 新的在后."""
        async with self._session() as session:
            stmt = (
                select(OrganizeHistory)
                .where(col(OrganizeHistory.media_file_id) == media_file_id)
                .order_by(col(OrganizeHistory.id))
            )
            return list((await session.exec(stmt)).all())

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
