"""(fork, Q627) 弃置→取消弃置、删媒体行→放回、删库→放回: 跨表快照比对."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.handlers.models import DiscardRestorePayload
from tests.handlers.test_discard import _make
from tests.undo_snapshot import assert_restored, snapshot

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _organized(repo: Repository, media_id: int, source: Path, dest: Path, library_id: int) -> None:
    """这个文件整理过: 留下来源记录和一条还没清掉的整理意图."""
    await repo.add_organize_history(
        media_file_id=media_id,
        metadata_id=None,
        number="ABC-123",
        source_library_id=library_id,
        source_path=str(source),
        dest_path=str(dest),
        dest_library_id=library_id,
    )
    await repo.begin_organize_intent(
        media_id,
        source_path=str(source),
        dest_path=str(dest),
        library_root=str(dest.parent),
        dest_library_id=library_id,
    )


async def test_discard_then_cancel_keeps_every_table(repo: Repository, tmp_path: Path, fake_rar: str) -> None:
    case = await _make(repo, tmp_path, fake_rar)
    media = await repo.get_media_file_by_path(str(case.videos[0]))
    assert media is not None and media.id is not None and case.library.id is not None
    assert case.metadata.id is not None
    await _organized(repo, media.id, tmp_path / "from.mp4", case.videos[0], case.library.id)
    before = await snapshot(repo)

    assert (await case.discard().handle(case.payload())).success is True
    assert (await case.restore().handle(DiscardRestorePayload(metadata_id=case.metadata.id))).success is True

    # 重新登记时按磁盘上的文件填上大小和外挂字幕判定 (造数据时没扫描过).
    derived = {"size", "has_external_subtitle", "chinese_subtitle", "subtitle_judgement"}
    assert_restored(before, await snapshot(repo), allowed={"discard_packs"}, columns={"media_files": derived})
    back = await repo.get_media_file_by_path(str(case.videos[0]))
    assert back is not None and back.id is not None
    assert [h.source_path for h in await repo.list_organize_history(media_file_id=back.id)]


@pytest.mark.parametrize("how", ["media", "library"])
async def test_deleted_rows_come_back_in_every_table(repo: Repository, tmp_path: Path, how: str) -> None:
    library = await repo.create_library(name="lib", path=str(tmp_path))
    assert library.id is not None
    meta = await repo.upsert_metadata(number="ABC-123", tags=["a"], actors=["甲"])
    media = await repo.create_media_file(library.id, path=str(tmp_path / "ABC-123.mp4"), metadata_id=meta.id)
    assert media.id is not None
    await _organized(repo, media.id, tmp_path / "from.mp4", tmp_path / "ABC-123.mp4", library.id)
    before = await snapshot(repo)

    if how == "media":
        await repo.delete_media_file(media.id)
    else:
        await repo.delete_library(library.id)
    records, _ = await repo.list_undo_records(limit=1)
    assert await repo.restore_undo(records[0].id or 0) is not None

    assert_restored(before, await snapshot(repo))


@pytest.mark.parametrize("at", ["source", "dest"])
async def test_restored_file_takes_over_an_intent_by_either_path(repo: Repository, tmp_path: Path, at: str) -> None:
    """(Q627) 放回的文件行一定是新号: 中断在「已挪、未提交」时库行还在 source_path, 两头哪一头对上都要改指新行."""
    library = await repo.create_library(name="lib", path=str(tmp_path))
    assert library.id is not None
    here, other = tmp_path / "ABC-123.mp4", tmp_path / "dst" / "ABC-123.mp4"
    old = await repo.create_media_file(library.id, path=str(here))
    assert old.id is not None
    await repo.begin_organize_intent(
        old.id,
        source_path=str(here if at == "source" else other),
        dest_path=str(other if at == "source" else here),
        library_root=str(tmp_path),
        dest_library_id=library.id,
    )
    await repo.delete_media_file(old.id)
    new = await repo.create_media_file(library.id, path=str(here))
    assert new.id is not None and new.id != old.id

    await repo.adopt_organize_history(new.id, str(here))

    intent = await repo.get_organize_intent(new.id)
    assert intent is not None
