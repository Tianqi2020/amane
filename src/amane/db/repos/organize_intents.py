from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select

from ..models import OrganizeIntent
from .base import RepositoryMixinBase, acquire_write_lock


class OrganizeIntentsRepoMixin(RepositoryMixinBase):
    """整理挪动前的意图记录, 见 ``OrganizeIntent``."""

    async def begin_organize_intent(
        self, media_file_id: int, *, source_path: str, dest_path: str, library_root: str, dest_library_id: int | None
    ) -> None:
        """写入 (或覆盖) 一个文件的意图; 必须在移动文件之前提交."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (
                await session.exec(select(OrganizeIntent).where(col(OrganizeIntent.media_file_id) == media_file_id))
            ).first()
            if row is None:
                row = OrganizeIntent(
                    media_file_id=media_file_id,
                    source_path=source_path,
                    dest_path=dest_path,
                    library_root=library_root,
                    dest_library_id=dest_library_id,
                )
            else:
                row.source_path = source_path
                row.dest_path = dest_path
                row.library_root = library_root
                row.dest_library_id = dest_library_id
            session.add(row)
            await session.commit()

    async def clear_organize_intent(self, media_file_id: int) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(sqla_delete(OrganizeIntent).where(col(OrganizeIntent.media_file_id) == media_file_id))
            await session.commit()

    async def list_organize_intents(self) -> list[OrganizeIntent]:
        async with self._session() as session:
            return list((await session.exec(select(OrganizeIntent).order_by(col(OrganizeIntent.id)))).all())

    async def organize_intent_media_ids(self) -> set[int]:
        """有未收尾意图的文件 id: 库监控据此不按旧路径删这些行."""
        async with self._session() as session:
            return set((await session.exec(select(col(OrganizeIntent.media_file_id)))).all())
