import hashlib
from collections.abc import Sequence

from sqlmodel import col, select
from sqlmodel.sql.expression import SelectOfScalar

from ...aggregate.unmask import FieldUnmask
from ...aggregate.unmask_tags import TagRestore
from ...enums import MetadataField
from ...version import get_version
from ..models import UnmaskRecord
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, acquire_write_lock


def record_code_version() -> str:
    """还原记录里写的代码版本. 只在这一处取, 以后换口径 (如加 git 短哈希) 只改这里."""
    return get_version()


def current_unmask_records() -> SelectOfScalar[UnmaskRecord]:
    """当前有效的还原记录 (没被取代的行). 列表、待审计数、审核页等只看当前判定的查询都从这里起, 别直接查表."""
    return select(UnmaskRecord).where(col(UnmaskRecord.superseded_at).is_(None))


def _original_hash(original: str) -> str:
    return hashlib.sha256(original.encode("utf-8")).hexdigest()[:16]


def _rows(metadata_id: int, records: Sequence[FieldUnmask], tags: TagRestore | None) -> list[UnmaskRecord]:
    code_version = record_code_version()
    rows = [
        UnmaskRecord(
            metadata_id=metadata_id,
            field=record.field,
            original=record.original,
            original_hash=_original_hash(record.original),
            restored=record.restored,
            spans=[span.model_dump(mode="json") for span in record.spans],
            pending=record.pending,
            lexicon_version=record.lexicon_version,
            code_version=code_version,
        )
        for record in records
    ]
    if tags is not None:
        original = "\n".join(tags.original)
        rows.append(
            UnmaskRecord(
                metadata_id=metadata_id,
                field=MetadataField.TAGS,
                original=original,
                original_hash=_original_hash(original),
                restored="\n".join(tags.tags),
                spans=[item.model_dump(mode="json") for item in tags.items],
                pending=tags.pending,
                lexicon_version=tags.lexicon_version,
                code_version=code_version,
            )
        )
    return rows


def _same(a: UnmaskRecord, b: UnmaskRecord) -> bool:
    return (a.field, a.original, a.restored, a.spans, a.pending, a.lexicon_version, a.code_version) == (
        b.field,
        b.original,
        b.restored,
        b.spans,
        b.pending,
        b.lexicon_version,
        b.code_version,
    )


class UnmaskRepoMixin(RepositoryMixinBase):
    async def record_unmask(
        self, metadata_id: int, records: Sequence[FieldUnmask], *, tags: TagRestore | None = None
    ) -> None:
        """写这部的打码还原记录 (``ScrapeHandler`` 写库之后调用). 只追加: 与当前行完全相同的保留, 其余当前行
        (包括这次没有打码的字段) 标 ``superseded_at``, 新结果另起一行.

        ``tags`` 是补回的敏感类别, 存成 ``field=tags`` 的一行: 原文 / 结果是换行分隔的标签, ``spans`` 是每个类别的判定.
        """
        new = _rows(metadata_id, records, tags)
        async with self._write_session() as session:
            await acquire_write_lock(session)
            current = list(
                (await session.exec(current_unmask_records().where(col(UnmaskRecord.metadata_id) == metadata_id))).all()
            )
            now = _utcnow()
            kept: set[int | None] = set()
            added: list[UnmaskRecord] = []
            for row in new:
                same = next((old for old in current if old.id not in kept and _same(old, row)), None)
                if same is not None:
                    kept.add(same.id)
                else:
                    row.created_at = now
                    added.append(row)
            for old in current:
                if old.id not in kept:
                    old.superseded_at = now
                    session.add(old)
            # 先落下取代, 再写新行: 部分唯一索引不许同一字段同时有两条当前行.
            await session.flush()
            session.add_all(added)
            await session.commit()

    async def list_unmask_records(self, metadata_id: int) -> list[UnmaskRecord]:
        """这部当前有效的还原记录 (每字段至多一行)."""
        async with self._session() as session:
            rows = await session.exec(
                current_unmask_records()
                .where(col(UnmaskRecord.metadata_id) == metadata_id)
                .order_by(col(UnmaskRecord.field))
            )
            return list(rows.all())

    async def list_unmask_history(self, metadata_id: int) -> list[UnmaskRecord]:
        """这部全部还原记录, 含已被取代的, 按写入先后."""
        async with self._session() as session:
            rows = await session.exec(
                select(UnmaskRecord)
                .where(col(UnmaskRecord.metadata_id) == metadata_id)
                .order_by(col(UnmaskRecord.created_at), col(UnmaskRecord.id))
            )
            return list(rows.all())
