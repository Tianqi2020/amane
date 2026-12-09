"""弃置状态的落库: 写状态与删文件行同一事务、筛选、合并拒绝、清除."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.models import MediaFileStatus

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _record() -> DiscardRecord:
    return DiscardRecord(
        reasons=["画质差"],
        comment="c",
        archives=[
            DiscardedArchive(
                library_id=1,
                archive_path="/up/lib/A/a.rar",
                video=DiscardedMember(path="/lib/A/a.mp4", size=3),
                subtitles=[DiscardedMember(path="/lib/A/a.srt", size=1)],
            )
        ],
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_apply_discard_writes_state_and_removes_media_rows(repo: Repository) -> None:
    lib = await repo.create_library(name="t", path="/lib")
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="ABC-123")
    other = await repo.upsert_metadata(number="OTHER-1")
    assert meta.id is not None and other.id is not None
    mine = await repo.create_media_file(
        lib.id, path="/lib/A/a.mp4", number="ABC-123", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    kept = await repo.create_media_file(
        lib.id, path="/lib/B/b.mp4", number="OTHER-1", status=MediaFileStatus.SCRAPED, metadata_id=other.id
    )
    assert mine.id is not None and kept.id is not None

    updated = await repo.apply_metadata_discard(meta.id, _record(), [mine.id])

    assert updated is not None and updated.discarded_at is not None
    assert DiscardRecord.model_validate(updated.discard) == _record()
    assert await repo.get_media_file(mine.id) is None
    assert await repo.get_media_file(kept.id) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_apply_discard_refuses_missing_and_already_discarded(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-123")
    assert meta.id is not None

    assert await repo.apply_metadata_discard(999, _record(), []) is None
    assert await repo.apply_metadata_discard(meta.id, _record(), []) is not None
    again = await repo.apply_metadata_discard(meta.id, DiscardRecord(reasons=["other"]), [])
    assert again is None
    kept = await repo.get_metadata(meta.id)
    assert kept is not None and DiscardRecord.model_validate(kept.discard).reasons == ["画质差"]


@pytest.mark.asyncio(loop_scope="function")
async def test_clear_discard(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="ABC-123")
    assert meta.id is not None
    await repo.apply_metadata_discard(meta.id, _record(), [])

    cleared = await repo.clear_metadata_discard(meta.id)

    assert cleared is not None and cleared.discarded_at is None and cleared.discard is None
    plain = await repo.clear_metadata_discard(meta.id)
    assert plain is not None and plain.discarded_at is None
    assert await repo.clear_metadata_discard(999) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_discarded_entries_cannot_be_merged(repo: Repository) -> None:
    kept = await repo.upsert_metadata(number="ABC-123")
    gone = await repo.upsert_metadata(number="ABC-124")
    assert kept.id is not None and gone.id is not None
    await repo.apply_metadata_discard(gone.id, _record(), [])

    with pytest.raises(ValueError, match="已弃置"):
        await repo.merge_metadata_entries(kept.id, [gone.id])
    with pytest.raises(ValueError, match="已弃置"):
        await repo.merge_metadata_entries(gone.id, [kept.id])

    assert await repo.get_metadata(gone.id) is not None  # 没有被合并删掉


@pytest.mark.asyncio(loop_scope="function")
async def test_list_discarded_video_dirs(repo: Repository) -> None:
    kept = await repo.upsert_metadata(number="ABC-123")
    plain = await repo.upsert_metadata(number="ABC-124")
    assert kept.id is not None and plain.id is not None
    await repo.apply_metadata_discard(kept.id, _record(), [])

    folders = await repo.list_discarded_video_dirs()

    assert [folder.replace("\\", "/") for folder in folders] == ["/lib/A"]
