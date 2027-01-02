"""(fork, Q626) 删文件行 / 删库 / 弃置不带走整理意图记录: 整理被打断后启动对账靠它补提交, 撤销后照样在."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from amane.db.discard import DiscardRecord
from amane.db.repository import Repository
from amane.handlers.file import reconcile_organize_intents
from tests.undo.invariant import assert_all_back, snapshot

pytestmark = pytest.mark.asyncio


async def _interrupted(repo: Repository, tmp_path: Path) -> tuple[int, int, Path, Path]:
    """视频已挪到目标、库记录还指着源, 意图记录在."""
    root = tmp_path / "lib"
    (root / "new").mkdir(parents=True)
    library = await repo.create_library(name="库", path=str(root))
    source, dest = root / "AAA-001.mp4", root / "new" / "AAA-001.mp4"
    source.write_bytes(b"video")
    media = await repo.create_media_file(library_id=library.id or 0, path=str(source))
    assert media.id is not None and library.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(source),
        dest_path=str(dest),
        library_root=str(root),
        dest_library_id=None,
        move_mode="move",
    )
    source.rename(dest)
    return library.id, media.id, source, dest


async def _intent_ids(repo: Repository) -> list[int]:
    return [i.media_file_id for i in await repo.list_organize_intents()]


async def _delete(repo: Repository, how: str, library_id: int, media_id: int) -> None:
    if how == "one":
        await repo.delete_media_file(media_id)
    elif how == "batch":
        await repo.batch_delete_media_files([media_id])
    else:
        await repo.delete_library(library_id)


@pytest.mark.parametrize("how", ["one", "batch", "library"])
async def test_delete_keeps_intent_and_restore_puts_all_back(repo: Repository, tmp_path: Path, how: str) -> None:
    library_id, media_id, _, dest = await _interrupted(repo, tmp_path)
    before = await snapshot(repo, tmp_path / "lib")

    await _delete(repo, how, library_id, media_id)
    assert await _intent_ids(repo) == [media_id]

    # 行删掉期间启动对账: 记录不能当作无主清掉, 撤销后还要靠它
    await reconcile_organize_intents(repo)
    assert await _intent_ids(repo) == [media_id]
    assert dest.is_file()

    [record], _ = await repo.list_undo_records()
    result = await repo.restore_undo(record.id or 0)
    assert result is not None and not result.missing
    for worklog in (tmp_path / "lib").glob("_amane*"):  # 对账写的工作记录不算这次操作的
        worklog.unlink()
    await assert_all_back(repo, before, tmp_path / "lib")

    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    row = await repo.get_media_file(media_id)
    assert row is not None and Path(row.path) == dest


async def test_discard_keeps_intent(repo: Repository, tmp_path: Path) -> None:
    _, media_id, _, _ = await _interrupted(repo, tmp_path)
    film = await repo.upsert_metadata("AAA-001")
    assert film.id is not None
    await repo.update_media_file(media_id, metadata_id=film.id)

    assert await repo.apply_metadata_discard(film.id, DiscardRecord(), [media_id], at=datetime.now(UTC))

    assert await _intent_ids(repo) == [media_id]


async def test_deleted_id_is_not_taken_by_a_new_file(repo: Repository, tmp_path: Path) -> None:
    library_id, media_id, _, _ = await _interrupted(repo, tmp_path)
    await repo.delete_media_file(media_id)

    other = await repo.create_media_file(library_id=library_id, path=str(tmp_path / "lib" / "BBB-002.mp4"))

    assert other.id != media_id
    assert await repo.get_organize_intent(other.id or 0) is None
