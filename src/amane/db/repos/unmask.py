from collections.abc import Sequence

from sqlmodel import col, delete, select

from ...aggregate.unmask import FieldUnmask
from ...aggregate.unmask_tags import TagRestore
from ...enums import MetadataField
from ..models import UnmaskRecord
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


class UnmaskRepoMixin(RepositoryMixinBase):
    async def replace_unmask_records(
        self, metadata_id: int, records: Sequence[FieldUnmask], *, tags: TagRestore | None = None
    ) -> None:
        """整部替换打码还原记录: 这次没有打码的字段不留旧行 (``ScrapeHandler`` 写库之后调用).

        ``tags`` 是补回的敏感类别, 存成 ``field=tags`` 的一行: 原文 / 结果是换行分隔的标签, ``spans`` 是每个类别的判定.
        """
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
            if tags is not None:
                session.add(
                    UnmaskRecord(
                        metadata_id=metadata_id,
                        field=MetadataField.TAGS,
                        original="\n".join(tags.original),
                        restored="\n".join(tags.tags),
                        spans=[item.model_dump(mode="json") for item in tags.items],
                        pending=tags.pending,
                        lexicon_version=tags.lexicon_version,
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
