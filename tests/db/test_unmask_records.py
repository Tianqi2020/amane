"""unmask_records 只追加: 相同结果不重复写, 变了的旧行标已取代, 当前 / 历史两种查法."""

import hashlib
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.exc import IntegrityError

from amane.aggregate.unmask import FieldUnmask, UnmaskSpan, UnmaskStatus
from amane.aggregate.unmask_tags import TagRestore
from amane.db.models import UnmaskRecord
from amane.db.repos.unmask import current_unmask_records, record_code_version
from amane.enums import MetadataField

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _title(restored: str, version: str = "v1") -> FieldUnmask:
    span = UnmaskSpan(start=1, end=2, masked="●", context="痴●電車", status=UnmaskStatus.APPLIED, fill=restored[1])
    return FieldUnmask(
        field=MetadataField.TITLE, original="痴●電車", restored=restored, spans=[span], lexicon_version=version
    )


async def _meta(repo: Repository) -> int:
    meta = await repo.upsert_metadata("MIDV-123", title="痴●電車")
    assert meta.id is not None
    return meta.id


@pytest.mark.asyncio(loop_scope="function")
async def test_same_result_not_appended_again(repo: Repository) -> None:
    meta_id = await _meta(repo)
    await repo.record_unmask(meta_id, [_title("痴漢電車")])
    await repo.record_unmask(meta_id, [_title("痴漢電車")])

    [row] = await repo.list_unmask_history(meta_id)
    assert row.superseded_at is None
    assert row.original_hash == hashlib.sha256("痴●電車".encode()).hexdigest()[:16]
    assert (row.code_version, row.lexicon_version) == (record_code_version(), "v1")
    assert row.code_version


@pytest.mark.asyncio(loop_scope="function")
async def test_changed_result_supersedes_and_appends(repo: Repository) -> None:
    """词表版本或结果变了: 旧行标已取代、新行另起; 这次没打码的字段 (tags) 旧行也标已取代."""
    meta_id = await _meta(repo)
    tags = TagRestore(original=["巨乳"], tags=["巨乳", "レイプ"], items=[], lexicon_version="v1")
    await repo.record_unmask(meta_id, [_title("痴漢電車")], tags=tags)
    await repo.record_unmask(meta_id, [_title("痴漢電車", version="v2")])

    history = await repo.list_unmask_history(meta_id)
    assert [(r.field, r.lexicon_version, r.superseded_at is None) for r in history] == [
        (MetadataField.TITLE, "v1", False),
        (MetadataField.TAGS, "v1", False),
        (MetadataField.TITLE, "v2", True),
    ]
    [current] = await repo.list_unmask_records(meta_id)
    assert (current.field, current.lexicon_version) == (MetadataField.TITLE, "v2")
    assert history[0].superseded_at == history[1].superseded_at == current.created_at


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_supersedes_all(repo: Repository) -> None:
    """关闭还原后重刮: 当前行全部标已取代, 历史仍在."""
    meta_id = await _meta(repo)
    await repo.record_unmask(meta_id, [_title("痴漢電車")])
    await repo.record_unmask(meta_id, [])
    assert await repo.list_unmask_records(meta_id) == []
    assert len(await repo.list_unmask_history(meta_id)) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_one_current_row_per_field(repo: Repository) -> None:
    """部分唯一索引: 同一部同一字段不能同时有两条当前行; 已取代的不算."""
    meta_id = await _meta(repo)
    await repo.record_unmask(meta_id, [_title("痴漢電車")])
    await repo.record_unmask(meta_id, [_title("痴漢電車", version="v2")])
    async with repo._write_session() as session:
        session.add(UnmaskRecord(metadata_id=meta_id, field=MetadataField.TITLE, original="x", restored="x"))
        with pytest.raises(IntegrityError):
            await session.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_current_query_skips_superseded(repo: Repository) -> None:
    """待审计数这类汇总从 ``current_unmask_records`` 起, 已取代的待审处不算."""
    meta_id = await _meta(repo)
    review = UnmaskSpan(start=1, end=2, masked="●", context="痴●電車", status=UnmaskStatus.REVIEW)
    pending = FieldUnmask(field=MetadataField.TITLE, original="痴●電車", restored="痴●電車", spans=[review])
    await repo.record_unmask(meta_id, [pending])
    await repo.record_unmask(meta_id, [_title("痴漢電車")])
    async with repo._session() as session:
        rows = (await session.exec(current_unmask_records())).all()
    assert [row.pending for row in rows] == [0]
    assert [row.pending for row in await repo.list_unmask_history(meta_id)] == [1, 0]
