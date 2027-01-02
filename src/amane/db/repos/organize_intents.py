from sqlalchemy import delete as sqla_delete
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ..models import INTENT_SIDECARS_PENDING, MediaFile, OrganizeIntent
from ..removal_log import record_media
from ..repo_types import RemovedMediaFiles
from ..transcode_models import TranscodeJob
from .base import RepositoryMixinBase, acquire_write_lock


async def reserved_media_id(session: AsyncSession) -> int | None:
    """(fork, Q626) 新的文件行该显式取的编号; None 表示照常自动编号. 在写锁内调.

    删行不删整理意图, 而 ``media_files`` 删掉的末尾编号会被复用: 意图占着的编号不能给别的文件.
    """
    held = (await session.exec(select(func.max(OrganizeIntent.media_file_id)))).one()
    if held is None:
        return None
    top = (await session.exec(select(func.max(MediaFile.id)))).one() or 0
    return held + 1 if held > top else None


class OrganizeIntentsRepoMixin(RepositoryMixinBase):
    """整理挪动前的意图记录, 见 ``OrganizeIntent``."""

    async def begin_organize_intent(
        self,
        media_file_id: int,
        *,
        source_path: str,
        dest_path: str,
        library_root: str,
        dest_library_id: int | None,
        move_mode: str | None = None,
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
                    move_mode=move_mode,
                )
            else:
                # 待补附属文件的标记不随补排整理的这次「挪动」意图降级, 要等整理成功落盘由 clear 清除.
                row.source_path = source_path
                row.dest_path = dest_path
                row.library_root = library_root
                row.dest_library_id = dest_library_id
                row.move_mode = move_mode
            session.add(row)
            await session.commit()

    async def mark_organize_intent_pending(self, media_file_id: int) -> None:
        """路径已补提交, 附属文件待补: 记录改为 ``sidecars_pending`` 保留 (见 ``OrganizeIntent.phase``)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            row = (
                await session.exec(select(OrganizeIntent).where(col(OrganizeIntent.media_file_id) == media_file_id))
            ).first()
            if row is not None:
                row.phase = INTENT_SIDECARS_PENDING
                session.add(row)
            await session.commit()

    async def clear_organize_intent(self, media_file_id: int) -> None:
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(sqla_delete(OrganizeIntent).where(col(OrganizeIntent.media_file_id) == media_file_id))
            await session.commit()

    async def get_organize_intent(self, media_file_id: int) -> OrganizeIntent | None:
        async with self._session() as session:
            stmt = select(OrganizeIntent).where(col(OrganizeIntent.media_file_id) == media_file_id)
            return (await session.exec(stmt)).first()

    async def list_organize_intents(self) -> list[OrganizeIntent]:
        async with self._session() as session:
            return list((await session.exec(select(OrganizeIntent).order_by(col(OrganizeIntent.id)))).all())

    async def has_unfinished_move(self, media_file_id: int) -> bool:
        """(fork) 这个文件有没收尾的整理意图, 或转码换到一半 (与 ``delete_missing_media_file`` 不删行的条件一致)."""
        intent = select(OrganizeIntent.media_file_id).where(col(OrganizeIntent.media_file_id) == media_file_id)
        swap = select(TranscodeJob.media_file_id).where(
            col(TranscodeJob.media_file_id) == media_file_id,
            func.json_extract(col(TranscodeJob.plan), "$.swap").is_not(None),
        )
        async with self._session() as session:
            return (await session.exec(intent)).first() is not None or (await session.exec(swap)).first() is not None

    async def delete_missing_media_file(self, media_id: int, path: str) -> RemovedMediaFiles:
        """按「文件已不在磁盘」删一行, 统一给监控 / 刷新 / 整理清理 / 全局清理用.

        同一个写事务里带三个条件: 行的路径仍是调用方看到的那条 (整理已提交新路径则不删),
        这行没有未收尾的整理意图 (文件可能正在被整理挪走),
        且 (fork) 没有换到一半的转码 (``transcode_jobs.plan.swap``: 文件这时可能在改过的名字下).
        返回删掉的行 (没删为假值); 删后须交给 ``recheck_after_removal``.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            intents = select(col(OrganizeIntent.media_file_id))
            swapping = select(col(TranscodeJob.media_file_id)).where(
                col(TranscodeJob.media_file_id).is_not(None),  # NOT IN 里有 NULL 时一行都删不掉
                func.json_extract(col(TranscodeJob.plan), "$.swap").is_not(None),
            )
            result = await session.exec(
                sqla_delete(MediaFile)
                .where(
                    col(MediaFile.id) == media_id,
                    col(MediaFile.path) == path,
                    col(MediaFile.id).not_in(intents),
                    col(MediaFile.id).not_in(swapping),
                )
                .returning(col(MediaFile.metadata_id), col(MediaFile.id), col(MediaFile.created_at))
            )
            rows = result.all()
            for _, row_id, created in rows:  # (fork)
                record_media(row_id, created)
            await session.commit()
            return RemovedMediaFiles(len(rows), frozenset(row[0] for row in rows if row[0] is not None))
