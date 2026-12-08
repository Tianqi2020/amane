"""整理的数据安全: 移动之后必提交路径, 取消不打断一个文件的收尾, 启动对账, 监控不误删整理中的行."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.handlers.file import commit_organized_media_file, reconcile_organize_intents

if TYPE_CHECKING:
    from amane.db.repository import Repository
    from amane.media import ResourceStore


async def _setup(repo: Repository, tmp_path: Path, *, write_nfo: bool = True):
    lib_root = tmp_path / "lib"
    src_dir = lib_root / "incoming"
    src_dir.mkdir(parents=True)
    src = src_dir / "NSFS-039.mp4"
    src.write_bytes(b"video")
    lib = await repo.create_library(name="t", path=str(lib_root), write_nfo=write_nfo)
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="NSFS-039", studio="Studio")
    assert meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=str(src), number="NSFS-039", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    dest = lib_root / "Studio" / "NSFS-039" / "NSFS-039.mp4"
    return lib, media, src, dest


@pytest.mark.asyncio(loop_scope="function")
async def test_post_move_error_still_commits_path(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """视频挪走后写 NFO 抛 OSError: 数据库路径仍提交到新位置, 记为失败, 意图记录清除."""
    lib, media, src, dest = await _setup(repo, tmp_path)

    async def boom(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("amane.handlers.file.write_nfo_file", boom)
    assert lib.id is not None
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.success is True and result.result is not None
    assert (result.result.organized, result.result.failed) == (0, 1)
    assert dest.exists() and not src.exists()
    assert media.id is not None
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_after_move_waits_for_commit(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """视频已挪走后任务被取消: 先把这个文件做完 (路径提交) 再传播取消."""
    lib, media, _src, dest = await _setup(repo, tmp_path)
    in_nfo = asyncio.Event()

    async def slow_nfo(*_a: object, **_k: object) -> None:
        in_nfo.set()
        await asyncio.sleep(0.3)

    monkeypatch.setattr("amane.handlers.file.write_nfo_file", slow_nfo)
    assert lib.id is not None
    task = asyncio.create_task(
        OrganizeHandler(repo, HotSettings(), resource_store).handle(OrganizePayload(library_id=lib.id, path=lib.path))
    )
    await asyncio.wait_for(in_nfo.wait(), timeout=5)
    assert dest.exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert media.id is not None
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_before_move_aborts_cleanly(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """挪动之前被取消: 立即中止, 文件与记录原样, 没有意图记录."""
    lib, media, src, dest = await _setup(repo, tmp_path)
    entered = asyncio.Event()

    async def slow_discover(*_a: object, **_k: object) -> list[Path]:
        entered.set()
        await asyncio.sleep(30)
        return []

    monkeypatch.setattr("amane.handlers.file.discover_subtitles", slow_discover)
    assert lib.id is not None
    task = asyncio.create_task(
        OrganizeHandler(repo, HotSettings(), resource_store).handle(OrganizePayload(library_id=lib.id, path=lib.path))
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert src.exists() and not dest.exists()
    assert media.id is not None
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == src
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_commit_failure_keeps_intent_and_reports_failed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交路径抛错: 记为失败, 意图记录保留以便启动对账补上."""
    lib, media, src, dest = await _setup(repo, tmp_path, write_nfo=False)

    async def broken(*_a: object, **_k: object) -> bool:
        raise RuntimeError("db locked")

    monkeypatch.setattr("amane.handlers.file.commit_organized_media_file", broken)
    assert lib.id is not None
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.result is not None and result.result.failed == 1
    assert dest.exists()
    intents = await repo.list_organize_intents()
    assert [(i.media_file_id, i.source_path, i.dest_path) for i in intents] == [(media.id, str(src), str(dest))]


@pytest.mark.asyncio(loop_scope="function")
async def test_commit_reports_missing_row(repo: Repository, tmp_path: Path) -> None:
    """库内找不到这一行时 commit 返回 False, 而不是静默当成已整理."""
    lib, media, _src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.delete_media_file(media.id)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"video")
    assert await commit_organized_media_file(repo, media, dest, Path(lib.path)) is False


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_commits_moved_file(repo: Repository, tmp_path: Path) -> None:
    """意图记录在、目标在、源不在: 启动对账补提交路径并清除记录."""
    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    dest.parent.mkdir(parents=True)
    src.rename(dest)
    assert await reconcile_organize_intents(repo) == (1, 1)
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_clears_intent_when_not_moved(repo: Repository, tmp_path: Path) -> None:
    """源仍在 (没挪成) 或目标不存在: 只清记录, 不动数据库路径."""
    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    assert await reconcile_organize_intents(repo) == (0, 1)
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == src
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_does_not_delete_row_with_intent(repo: Repository, tmp_path: Path) -> None:
    """库刷新时源路径已不存在但有意图记录的行不删 (整理还没提交路径)."""
    from amane.handlers import RefreshHandler, RefreshPayload
    from amane.handlers.models import ScanMode

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert lib.id is not None and media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    dest.parent.mkdir(parents=True)
    src.rename(dest)
    handler = RefreshHandler(repo, HotSettings().watcher.media_extensions)
    await handler.handle(
        RefreshPayload(library_id=lib.id, path=lib.path, recursive=True, scan={ScanMode.remove}, scrape=set())
    )
    assert await repo.get_media_file(media.id) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_watcher_ignores_delete_of_row_with_intent(repo: Repository, tmp_path: Path) -> None:
    """库监控把「挪出」看成删除: 有意图记录的行不按旧路径删, 记录消失后恢复正常."""
    from unittest.mock import AsyncMock, MagicMock

    from amane.scheduler.service import WatcherService

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    service = WatcherService(repo, MagicMock(emit=AsyncMock()))
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    src.unlink()
    await service._on_file_deleted(src)
    assert await repo.get_media_file(media.id) is not None
    await repo.clear_organize_intent(media.id)
    await service._on_file_deleted(src)
    assert await repo.get_media_file(media.id) is None
