"""(fork) 先进回收目录再删库行的操作, 恢复时文件要跟着回来; 回不来的不算恢复."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.handlers import DeleteHandler, DeletePayload
from amane.library import InventoryStore
from tests.api.test_duplicate_reviews import NUMBER, _seed, _trashed
from tests.handlers.test_delete import _inventory_id

if TYPE_CHECKING:
    from httpx import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _latest(repo: Repository):
    records, _ = await repo.list_undo_records(kind="media_delete", limit=1)
    assert records[0].id is not None
    return records[0]


async def _restore(repo: Repository, record_id: int):
    result = await repo.restore_undo(record_id)
    assert result is not None
    return result


@pytest.mark.parametrize("action", ["keep_old", "replace"])
async def test_restore_moves_duplicate_files_back(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, action: str
) -> None:
    seed = await _seed(repo, tmp_path)
    video, sub, row_id = (
        (seed.new, seed.new_sub, seed.new_id) if action == "keep_old" else (seed.old, seed.old_sub, seed.old_id)
    )
    content = video.read_bytes()
    assert (await client.post(seed.url, json={"action": action})).status_code == 200
    assert not video.exists() and await repo.get_media_file(row_id) is None

    result = await _restore(repo, (await _latest(repo)).id or 0)

    assert not result.missing
    assert video.read_bytes() == content and sub.exists()
    assert await repo.get_media_file_by_path(str(video)) is not None
    assert _trashed(seed.root) == []


@pytest.mark.parametrize("trouble", ["occupied", "purged", "busy"])
async def test_restore_reports_files_that_cannot_come_back(
    client: AsyncClient,
    repo: Repository,
    tmp_path: Path,
    stop_worker: None,
    monkeypatch: pytest.MonkeyPatch,
    trouble: str,
) -> None:
    seed = await _seed(repo, tmp_path)
    assert (await client.post(seed.url, json={"action": "keep_old"})).status_code == 200
    stored = next(p for p in (seed.root / ".amane_trash").rglob(f"{NUMBER} a.mp4"))
    record = await _latest(repo)
    with monkeypatch.context() as patch:
        if trouble == "occupied":
            seed.new.write_bytes(b"other")
        elif trouble == "purged":
            stored.rename(tmp_path / "elsewhere.mp4")
        else:

            def busy(*_args: object, **_kwargs: object) -> None:
                raise PermissionError("busy")

            patch.setattr("amane.library.fsops.move", busy)

        result = await _restore(repo, record.id or 0)

    assert await repo.get_media_file_by_path(str(seed.new)) is None
    assert any(str(stored) in m["reason"] for m in result.missing)
    assert not (await _latest(repo)).restored_at
    if trouble == "occupied":
        assert seed.new.read_bytes() == b"other" and stored.exists()
    elif trouble == "busy":
        assert stored.exists()
        assert not (await _restore(repo, record.id or 0)).missing  # 不占用了再点一次
        assert seed.new.exists() and await repo.get_media_file_by_path(str(seed.new)) is not None


async def test_restore_moves_deleted_files_back(repo: Repository, tmp_path: Path) -> None:
    lib_root = tmp_path / "lib"
    (lib_root / "work").mkdir(parents=True)
    ad = lib_root / "work" / "ad-1.mkv"
    ad.write_bytes(b"x" * 10)
    library = await repo.create_library(name="t", path=str(lib_root), write_nfo=False, blacklist_patterns=["ad-"])
    assert library.id is not None
    await repo.create_media_file(library.id, path=str(ad), number="AD-1")
    store = InventoryStore()
    inventory_id = await _inventory_id(repo, store, library.id)
    await DeleteHandler(repo, store).handle(DeletePayload(library_id=library.id, inventory_id=inventory_id))
    assert not ad.exists()

    result = await _restore(repo, (await _latest(repo)).id or 0)

    assert not result.missing
    assert ad.read_bytes() == b"x" * 10 and await repo.get_media_file_by_path(str(ad)) is not None
