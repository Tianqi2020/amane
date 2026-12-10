from collections.abc import Sequence

from sqlmodel import col, delete, select

from ...aggregate.unmask import FieldUnmask
from ..models import UnmaskRecord
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


class UnmaskRepoMixin(RepositoryMixinBase):
    async def replace_unmask_records(self, metadata_id: int, records: Sequence[FieldUnmask]) -> None:
        """整部替换打码还原记录: 这次没有打码的字段不留旧行 (``ScrapeHandler`` 写库之后调用)."""
        async with self._write_session() as session:
            await acquire_write_lock(session)
            await session.exec(delete(UnmaskRecord).where(col(UnmaskRecord.metadata_id) == metadata_id))
            now = _utcnow()
            for record in records:
                session.add(
                    UnmaskRecord(
                        metadata_id=metadata_id,
                        field=record.field,
                        original=record.original,
                        restored=record.restored,
                        spans=[span.model_dump(mode="json") for span in record.spans],
                        pending=record.pending,
                        lexicon_version=record.lexicon_version,
                        updated_at=now,
                    )
                )
            await session.commit()

    async def list_unmask_records(self, metadata_id: int) -> list[UnmaskRecord]:
        async with self._session() as session:
            rows = await session.exec(
                select(UnmaskRecord)
                .where(col(UnmaskRecord.metadata_id) == metadata_id)
                .order_by(col(UnmaskRecord.field))
            )
            return list(rows.all())
