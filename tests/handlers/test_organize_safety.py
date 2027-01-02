"""整理的数据安全: 移动之后必提交路径, 取消不打断一个文件的收尾, 启动对账, 监控不误删整理中的行."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import INTENT_SIDECARS_PENDING, MediaFileStatus
from amane.handlers import OrganizeHandler, OrganizePayload
from amane.handlers.file import commit_organized_media_file, reconcile_organize_intents

if TYPE_CHECKING:
    from collections.abc import Callable

    from amane.db.repository import Repository
    from amane.media import ResourceStore


async def _assert_sidecars_pending(repo: Repository, media_id: int) -> None:
    """对账只补了路径: 意图记录保留为 sidecars_pending, 补排的整理成功落盘才清."""
    intents = await repo.list_organize_intents()
    assert [(i.media_file_id, i.phase) for i in intents] == [(media_id, INTENT_SIDECARS_PENDING)]


async def _setup(repo: Repository, tmp_path: Path, *, write_nfo: bool = True, auto_organize: bool = False):
    lib_root = tmp_path / "lib"
    src_dir = lib_root / "incoming"
    src_dir.mkdir(parents=True)
    src = src_dir / "NSFS-039.mp4"
    src.write_bytes(b"video")
    lib = await repo.create_library(name="t", path=str(lib_root), write_nfo=write_nfo, auto_organize=auto_organize)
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
    """视频已挪走后任务被取消, 且后面还有文件: 先把这个文件做完 (路径提交) 再传播取消, 后面的不动."""
    lib, media, _src, dest = await _setup(repo, tmp_path)
    assert lib.id is not None
    later_src = Path(lib.path) / "incoming" / "ZZZ-001.mp4"
    later_src.write_bytes(b"video")
    later_meta = await repo.upsert_metadata(number="ZZZ-001", studio="Studio")
    later = await repo.create_media_file(
        lib.id, path=str(later_src), number="ZZZ-001", status=MediaFileStatus.SCRAPED, metadata_id=later_meta.id
    )
    in_nfo = asyncio.Event()

    async def slow_nfo(*_a: object, **_k: object) -> bool:
        in_nfo.set()
        await asyncio.sleep(0.3)
        return True  # (fork) 返回假 = NFO 没写成

    monkeypatch.setattr("amane.handlers.file.write_nfo_file", slow_nfo)
    task = asyncio.create_task(
        OrganizeHandler(repo, HotSettings(), resource_store).handle(OrganizePayload(library_id=lib.id, path=lib.path))
    )
    later_dest = Path(lib.path) / "Studio" / "ZZZ-001" / "ZZZ-001.mp4"
    await asyncio.wait_for(in_nfo.wait(), timeout=5)
    # 处理顺序不在本测试范围内: 正在收尾的那个已挪走, 另一个原样.
    moved = [(m, s, d) for m, s, d in ((media, _src, dest), (later, later_src, later_dest)) if d.exists()]
    assert len(moved) == 1
    (first,) = moved
    second = (later, later_src, later_dest) if first[0] is media else (media, _src, dest)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for mf, path in ((first[0], first[2]), (second[0], second[1])):
        assert mf.id is not None
        row = await repo.get_media_file(mf.id)
        assert row is not None and Path(row.path) == path
    assert second[1].exists() and not second[2].exists()
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_after_last_file_settled_completes(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消落在最后一个文件已挪走之后 (Q100): 整理其实做完了, 任务按成功记, 不报「已由用户取消」."""
    lib, media, _src, dest = await _setup(repo, tmp_path)
    in_nfo = asyncio.Event()

    async def slow_nfo(*_a: object, **_k: object) -> bool:
        in_nfo.set()
        await asyncio.sleep(0.3)
        return True  # (fork) 返回假 = NFO 没写成

    monkeypatch.setattr("amane.handlers.file.write_nfo_file", slow_nfo)
    assert lib.id is not None
    task = asyncio.create_task(
        OrganizeHandler(repo, HotSettings(), resource_store).handle(OrganizePayload(library_id=lib.id, path=lib.path))
    )
    await asyncio.wait_for(in_nfo.wait(), timeout=5)
    task.cancel()
    result = await asyncio.wait_for(task, timeout=5)
    assert result.success is True and result.result is not None
    assert (result.result.organized, result.result.failed) == (1, 0)
    assert result.result.cancelled_after_finish is True
    assert not task.cancelled()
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
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
    await _assert_sidecars_pending(repo, media.id)


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_clears_intent_when_not_moved(repo: Repository, tmp_path: Path) -> None:
    """源仍在 (没挪成) 或目标不存在: 只清记录, 不动数据库路径."""
    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    assert await reconcile_organize_intents(repo) == (0, 1, 0)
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


# --- 修补轮: 库根不可达 / 带条件删除 / 跨卷挪动 / 磁盘实况对账 ---


def _force_cross_device(monkeypatch: pytest.MonkeyPatch, source: Path) -> None:
    """让指定源的 ``Path.rename`` 报跨设备错误, 触发 staged_move 的复制路径."""
    import errno

    real_rename = Path.rename

    def fake_rename(self: Path, target: Path | str) -> Path:
        if self == source:
            raise OSError(errno.EXDEV, "cross-device", str(self))
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", fake_rename)


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_keeps_intent_when_library_root_unreachable(repo: Repository, tmp_path: Path) -> None:
    """NAS 没连上: 去向库根不可达时原样保留意图记录, 不清, 不动数据库."""
    _lib, media, src, _dest = await _setup(repo, tmp_path)
    assert media.id is not None
    gone_root = tmp_path / "offline-nas"
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(gone_root / "Studio" / "NSFS-039.mp4"),
        library_root=str(gone_root),
        dest_library_id=None,
    )
    assert await reconcile_organize_intents(repo) == (0, 0, 1)
    assert len(await repo.list_organize_intents()) == 1
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == src


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_keeps_intent_when_source_library_unreachable(repo: Repository, tmp_path: Path) -> None:
    """源所在库的根不可达同样保留 (去向库在本地也一样)."""
    import shutil

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=str(tmp_path), dest_library_id=None
    )
    moved = tmp_path / "lib-away"
    shutil.move(str(lib.path), str(moved))
    try:
        assert await reconcile_organize_intents(repo) == (0, 0, 1)
    finally:
        shutil.move(str(moved), str(lib.path))
    assert len(await repo.list_organize_intents()) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_missing_media_file_conditions(repo: Repository, tmp_path: Path) -> None:
    """按缺失删行: 路径变了不删、有意图记录不删、条件满足才删."""
    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    assert not await repo.delete_missing_media_file(media.id, str(dest))  # 路径不是行里的那条
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    assert not await repo.delete_missing_media_file(media.id, media.path)  # 有意图
    assert await repo.get_media_file(media.id) is not None
    await repo.clear_organize_intent(media.id)
    assert await repo.delete_missing_media_file(media.id, media.path)
    assert await repo.get_media_file(media.id) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_prune_does_not_delete_row_with_intent(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """整理的 prune 遇到源已不在、但有意图记录的行: 按磁盘实况就地对账 (补提交), 不删行."""
    lib, media, src, dest = await _setup(repo, tmp_path)
    assert lib.id is not None and media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    dest.parent.mkdir(parents=True)
    src.rename(dest)
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.success is True
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
    await _assert_sidecars_pending(repo, media.id)


@pytest.mark.asyncio(loop_scope="function")
async def test_cleanup_does_not_delete_row_with_intent(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    from amane.handlers import CleanupHandler
    from amane.handlers.models import CleanupPayload

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    src.unlink()
    result = await CleanupHandler(repo, resource_store).handle(
        CleanupPayload(remove_missing_files=True, remove_unreferenced_resources=False)
    )
    assert result.result is not None and result.result.files_removed == 0
    assert await repo.get_media_file(media.id) is not None


def test_part_files_are_ignored_by_scans() -> None:
    from amane.library import LibraryScan
    from amane.library.fsops import part_path

    scan = LibraryScan(media_extensions=frozenset({".mp4", ".amane-part"}))
    part = part_path(Path("/lib/A/NSFS-039.mp4"))
    assert part.name == ".NSFS-039.mp4.amane-part"
    assert scan.classify(part) is None


def test_staged_move_cross_volume_copies_then_replaces(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.library import fsops

    src = tmp_path / "a" / "x.mp4"
    src.parent.mkdir()
    src.write_bytes(b"0123456789")
    dest = tmp_path / "b" / "x.mp4"
    dest.parent.mkdir()
    _force_cross_device(monkeypatch, src)
    fsops.staged_move(src, dest)
    assert dest.read_bytes() == b"0123456789" and not src.exists()
    assert not fsops.part_path(dest).exists()


def test_staged_move_cross_volume_half_copy_leaves_no_dest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """复制中途失败: 目标目录里没有正式文件, 半成品被清掉, 源不动."""
    import shutil

    from amane.library import fsops

    src = tmp_path / "a" / "x.mp4"
    src.parent.mkdir()
    src.write_bytes(b"0123456789")
    dest = tmp_path / "b" / "x.mp4"
    dest.parent.mkdir()
    _force_cross_device(monkeypatch, src)

    def broken_copy(reader: object, writer: object, *_a: object) -> None:
        writer.write(b"0123")  # type: ignore[attr-defined]
        raise OSError("network dropped")

    monkeypatch.setattr(shutil, "copyfileobj", broken_copy)
    with pytest.raises(OSError, match="network dropped"):
        fsops.staged_move(src, dest)
    assert src.read_bytes() == b"0123456789"
    assert not dest.exists() and not fsops.part_path(dest).exists()


def test_staged_move_never_overwrites(tmp_path: Path) -> None:
    from amane.library import fsops

    src = tmp_path / "x.mp4"
    src.write_bytes(b"new")
    dest = tmp_path / "y.mp4"
    dest.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        fsops.staged_move(src, dest)
    assert dest.read_bytes() == b"old" and src.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_finishes_cross_volume_move(repo: Repository, tmp_path: Path) -> None:
    """跨卷挪动只差删源: 两边大小一致 -> 删临时文件、补删源、提交路径, 库开了自动整理时排一个补写 NFO 的整理任务."""
    from amane.enums import MoveMode

    lib, media, src, dest = await _setup(repo, tmp_path, auto_organize=True)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )
    dest.parent.mkdir(parents=True)
    dest.write_bytes(src.read_bytes())
    import shutil

    shutil.copystat(src, dest)
    part = dest.with_name(f".{dest.name}.amane-part")
    part.write_bytes(b"junk")
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    assert dest.exists() and not part.exists() and not src.exists()
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
    tasks = await repo.list_tasks()
    assert any(str(t.type) == "organize" for t in tasks)


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_leaves_sidecars_to_user_without_auto_organize(repo: Repository, tmp_path: Path) -> None:
    """库没开自动整理 (Q130): 对账照样补提交路径, 但不自动排整理; 待补记录保留, 留给用户下次整理时补上."""
    from amane.enums import MoveMode

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )
    dest.parent.mkdir(parents=True)
    src.rename(dest)
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest
    assert not [t for t in await repo.list_tasks() if str(t.type) == "organize"]
    await _assert_sidecars_pending(repo, media.id)


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_conflict_when_both_exist_and_differ(repo: Repository, tmp_path: Path) -> None:
    from amane.enums import MoveMode

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"truncated")
    assert await reconcile_organize_intents(repo) == (0, 0, 1)
    assert src.exists() and dest.exists()
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == src


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_return_after_move_is_settled_by_disk(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """execute_organize 挪完之后才出错并返回 FAILED (无 dest): 按磁盘实况提交路径, 不丢文件."""
    from amane.organize import OrganizeResult, PlaceOutcome
    from amane.organize import execute_organize as real_execute

    lib, media, _src, dest = await _setup(repo, tmp_path, write_nfo=False)

    async def moved_then_failed(*args: object, **kwargs: object) -> OrganizeResult:
        real = await real_execute(*args, **kwargs)  # type: ignore[arg-type]
        assert real.outcome is PlaceOutcome.PLACED
        return OrganizeResult(outcome=PlaceOutcome.FAILED, error="journal write failed")

    monkeypatch.setattr("amane.handlers.file.execute_organize", moved_then_failed)
    assert lib.id is not None and media.id is not None
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.result is not None and result.result.failed == 1
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest and dest.exists()
    await _assert_sidecars_pending(repo, media.id)


@pytest.mark.asyncio(loop_scope="function")
async def test_intent_write_failure_fails_only_that_file(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib, _media, src, dest = await _setup(repo, tmp_path, write_nfo=False)

    async def broken(*_a: object, **_k: object) -> None:
        raise RuntimeError("db locked")

    monkeypatch.setattr(repo, "begin_organize_intent", broken)
    assert lib.id is not None
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.success is True and result.result is not None and result.result.failed == 1
    assert src.exists() and not dest.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_after_move_records_worklog(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消到来前已挪走并提交的文件, 在取消传播之前补记进工作文件."""
    lib, _media, _src, _dest = await _setup(repo, tmp_path)
    target_root = tmp_path / "target"
    target_root.mkdir(exist_ok=True)
    target = await repo.create_library(name="dst", path=str(target_root), write_nfo=False)
    assert lib.id is not None and target.id is not None
    await repo.update_library(lib.id, organize_target_id=target.id)
    in_nfo = asyncio.Event()

    async def slow_nfo(*_a: object, **_k: object) -> bool:
        in_nfo.set()
        await asyncio.sleep(0.3)
        return True  # (fork) 返回假 = NFO 没写成

    monkeypatch.setattr("amane.handlers.file.write_nfo_file", slow_nfo)
    task = asyncio.create_task(
        OrganizeHandler(repo, HotSettings(), resource_store, safe_dirs=None).handle(
            OrganizePayload(library_id=lib.id, path=lib.path, write_nfo=True)
        )
    )
    await asyncio.wait_for(in_nfo.wait(), timeout=5)
    task.cancel()
    # 唯一的文件已挪走: 任务按完成记 (Q100), 工作文件只记一行, 不重复.
    result = await asyncio.wait_for(task, timeout=5)
    assert result.success is True and result.result is not None and result.result.cancelled_after_finish
    csv_files = list(target_root.glob("*.csv"))
    assert csv_files
    rows = csv_files[0].read_text(encoding="utf-8-sig").splitlines()[1:]
    assert len(rows) == 1 and ",NSFS-039," in rows[0]


# --- 第二轮复核 ---


def _case_insensitive_fs(tmp_path: Path) -> bool:
    probe = tmp_path / "CaseProbe"
    probe.write_text("x")
    try:
        return (tmp_path / "caseprobe").exists()
    finally:
        probe.unlink()


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_never_deletes_same_file_differing_only_in_case(repo: Repository, tmp_path: Path) -> None:
    """大小写不敏感的盘上源与目标只差大小写是同一个文件: 对账只提交路径, 文件必须还在."""
    from amane.enums import MoveMode

    if not _case_insensitive_fs(tmp_path):
        pytest.skip("需要大小写不敏感的文件系统")
    lib_root = tmp_path / "lib"
    lib_root.mkdir()
    src = lib_root / "abc-123.mp4"
    src.write_bytes(b"only copy")
    lib = await repo.create_library(name="t", path=str(lib_root), write_nfo=False)
    assert lib.id is not None
    meta = await repo.upsert_metadata(number="ABC-123", studio="S")
    media = await repo.create_media_file(
        lib.id, path=str(src), number="ABC-123", status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    assert media.id is not None
    dest = lib_root / "ABC-123.mp4"
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    names = [p.name for p in lib_root.iterdir() if not p.name.startswith("_amane")]  # 去掉对账写的工作文件
    assert names == ["ABC-123.mp4"] or names == ["abc-123.mp4"]
    assert dest.read_bytes() == b"only copy"
    row = await repo.get_media_file(media.id)
    assert row is not None and row.path.lower() == str(dest).lower()
    await _assert_sidecars_pending(repo, media.id)


def test_staged_move_does_not_touch_existing_part_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """已有同名临时文件 (别的收尾在写或残留): 这个文件失败, 源不动, 别人的临时文件原样保留."""
    from amane.library import fsops

    src = tmp_path / "a" / "x.mp4"
    src.parent.mkdir()
    src.write_bytes(b"0123456789")
    dest = tmp_path / "b" / "x.mp4"
    dest.parent.mkdir()
    part = fsops.part_path(dest)
    part.write_bytes(b"someone else")
    _force_cross_device(monkeypatch, src)
    with pytest.raises(FileExistsError):
        fsops.staged_move(src, dest)
    assert src.read_bytes() == b"0123456789" and not dest.exists()
    assert part.read_bytes() == b"someone else"


def test_staged_copy_leaves_no_half_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    from amane.library import fsops

    src = tmp_path / "x.mp4"
    src.write_bytes(b"0123456789")
    dest = tmp_path / "out" / "x.mp4"
    dest.parent.mkdir()

    def broken_copy(reader: object, writer: object, *_a: object) -> None:
        writer.write(b"01")  # type: ignore[attr-defined]
        raise OSError("dropped")

    monkeypatch.setattr(shutil, "copyfileobj", broken_copy)
    with pytest.raises(OSError, match="dropped"):
        fsops.staged_copy(src, dest)
    assert not dest.exists() and not fsops.part_path(dest).exists() and src.exists()
    monkeypatch.undo()
    fsops.staged_copy(src, dest)
    assert dest.read_bytes() == b"0123456789"


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_copy_mode_compares_size_only_and_keeps_source(repo: Repository, tmp_path: Path) -> None:
    """复制方式两边都在是正常状态: 大小一致就提交路径 (不比修改时间), 不删源."""
    import os

    from amane.enums import MoveMode

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.COPY),
    )
    dest.parent.mkdir(parents=True)
    dest.write_bytes(src.read_bytes())
    os.utime(dest, (1, 1))  # 修改时间对不上
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    assert src.exists() and dest.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_crash_after_replace_then_reconcile_then_undo_restores(
    repo: Repository, tmp_path: Path, test_mode_journal: object
) -> None:
    """测试模式下跨卷挪动在 replace 之后、删源之前崩溃: 对账补删源并提交, 撤回能把文件完整还原到原处."""
    from amane.enums import MoveMode
    from amane.library import fsops
    from amane.library.journal import ChangeJournal, JournalOp
    from amane.library.undo import plan_undo, undo_fs_entry

    journal = test_mode_journal
    assert isinstance(journal, ChangeJournal)
    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    dest.parent.mkdir(parents=True)

    def crash_before_unlink(source: Path, target: Path) -> None:
        fsops.staged_copy(source, target)  # replace 已完成, 源还在
        raise OSError("crash")

    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )
    with pytest.raises(OSError, match="crash"):
        fsops.move(src, dest, library_root=Path(lib.path), mover=crash_before_unlink)
    assert src.exists() and dest.exists()
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    assert not src.exists() and dest.exists()

    entries = journal.effective_entries()
    blocked = plan_undo(entries)
    for entry in reversed(entries):
        if entry.op is not JournalOp.MEDIA_PATH:  # 数据库路径回退由撤回任务处理, 这里只验文件系统
            undo_fs_entry(entry, blocked.get(entry.seq))
    assert src.read_bytes() == b"video"
    assert not dest.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_waits_for_detached_finishers(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """宽限超时后被丢下的收尾任务是模块级的: 新建的 handler 实例开始整理前也要等它."""
    import amane.handlers.file as file_module

    lib, _media, _src, _dest = await _setup(repo, tmp_path, write_nfo=False)
    assert lib.id is not None
    release = asyncio.Event()
    detached = asyncio.create_task(release.wait())
    file_module._DETACHED[12345] = detached
    detached.add_done_callback(lambda _t: file_module._DETACHED.pop(12345, None))
    task = asyncio.create_task(
        OrganizeHandler(repo, HotSettings(), resource_store).handle(OrganizePayload(library_id=lib.id, path=lib.path))
    )
    await asyncio.sleep(0.2)
    assert not task.done()
    release.set()
    result = await asyncio.wait_for(task, timeout=10)
    assert result.success is True


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_intent_with_unconfirmable_state_skips_file(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """文件开头发现残留意图且源与目标都在、内容对不上: 不继续整理这个文件, 源不动."""
    from amane.enums import MoveMode

    lib, media, src, dest = await _setup(repo, tmp_path, write_nfo=False)
    assert lib.id is not None and media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"different")
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.result is not None and result.result.failed == 1
    assert src.read_bytes() == b"video" and dest.read_bytes() == b"different"
    assert len(await repo.list_organize_intents()) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_intent_not_moved_is_cleared_and_file_organized(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    lib, media, src, dest = await _setup(repo, tmp_path, write_nfo=False)
    assert lib.id is not None and media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, path=lib.path)
    )
    assert result.result is not None and result.result.organized == 1
    assert dest.exists() and not src.exists()
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_intent_problem_worklog_only_with_targets_and_deduped(repo: Repository, tmp_path: Path) -> None:
    """对账问题只在源库设了整理去向时写工作文件, 同一条被保留的意图每次启动不重复写."""
    from amane.enums import MoveMode

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert lib.id is not None and media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=str(tmp_path / "target"),
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )
    (tmp_path / "target").mkdir(exist_ok=True)
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"truncated")
    assert await reconcile_organize_intents(repo, None) == (0, 0, 1)
    assert not list((tmp_path / "target").glob("*.csv"))  # 没设整理去向: 不写

    target_root = tmp_path / "target"
    target_root.mkdir(exist_ok=True)
    target = await repo.create_library(name="dst", path=str(target_root), write_nfo=False)
    assert target.id is not None
    await repo.update_library(lib.id, organize_target_id=target.id)
    assert await reconcile_organize_intents(repo, None) == (0, 0, 1)
    assert await reconcile_organize_intents(repo, None) == (0, 0, 1)
    rows = next(iter(target_root.glob("*.csv"))).read_text(encoding="utf-8-sig").strip().splitlines()
    assert len(rows) == 2  # 表头 + 一行


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_keeps_intent_when_samefile_errors(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """判不出源与目标是不是同一个文件 (samefile 出错) 时偏向不删: 保留意图, 源原样在."""
    import os as _os

    from amane.enums import MoveMode

    lib_root = tmp_path / "lib"
    (lib_root / "a").mkdir(parents=True)
    (lib_root / "b").mkdir()
    src = lib_root / "a" / "x.mp4"
    dest = lib_root / "b" / "x.mp4"
    src.write_bytes(b"same bytes")
    dest.write_bytes(b"same bytes")
    st = src.stat()
    _os.utime(dest, (st.st_atime, st.st_mtime))
    lib = await repo.create_library(name="t", path=str(lib_root), write_nfo=False)
    assert lib.id is not None
    media = await repo.create_media_file(lib.id, path=str(src), number="X-1", status=MediaFileStatus.SCRAPED)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.MOVE),
    )

    def _boom(self: Path, other: object) -> bool:
        raise OSError("transient")

    monkeypatch.setattr(Path, "samefile", _boom)
    assert await reconcile_organize_intents(repo) == (0, 0, 1)
    assert src.read_bytes() == b"same bytes"
    assert dest.read_bytes() == b"same bytes"
    assert [i.media_file_id for i in await repo.list_organize_intents()] == [media.id]


@pytest.mark.asyncio(loop_scope="function")
async def test_wait_detached_organize_gives_up_after_limit() -> None:
    """被丢下的收尾一直不结束: 等待到上限就让本任务失败, 不静默挂住."""
    import asyncio

    from amane.handlers import file as file_mod

    blocker = asyncio.Event()
    task = asyncio.create_task(blocker.wait())
    file_mod._DETACHED[987654] = task
    try:
        with pytest.raises(file_mod.DetachedOrganizeBusyError):
            await file_mod.wait_detached_organize(timeout=0.05)
        with pytest.raises(file_mod.DetachedOrganizeBusyError):
            await file_mod.wait_detached_organize(987654, timeout=0.05)
        await file_mod.wait_detached_organize(111, timeout=0.05)  # 别的文件不受影响
    finally:
        file_mod._DETACHED.pop(987654, None)
        blocker.set()
        await task


# --- Opus 修补轮: 待补记录的出口 (不循环), 删行连带意图, 过期意图 ---


async def _setup_pending(repo: Repository, tmp_path: Path):
    """制造「整理被打断、对账已补路径、附属文件待补」的状态, 返回 (lib, media_id, dest)."""
    lib, media, src, dest = await _setup(repo, tmp_path, write_nfo=False)
    assert media.id is not None
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    dest.parent.mkdir(parents=True)
    src.rename(dest)
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    await _assert_sidecars_pending(repo, media.id)
    return lib, media.id, dest


async def _organize_task_count(repo: Repository) -> int:
    from amane.db.models import TaskType

    return len(await repo.list_tasks(task_types=[TaskType.ORGANIZE], limit=1000))


def _worklog_text(root: Path) -> str:
    return "".join(p.read_text(encoding="utf-8-sig") for p in root.glob("_amane*"))


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_intent_with_file_gone_is_cleared_at_reconcile(repo: Repository, tmp_path: Path) -> None:
    """待补的视频在磁盘上没了: 对账清记录 (工作文件留一行), 不再排整理; 行随后可按缺失删."""
    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    queued = await _organize_task_count(repo)
    dest.unlink()
    assert await reconcile_organize_intents(repo) == (0, 1, 0)
    assert await repo.list_organize_intents() == []
    assert await _organize_task_count(repo) == queued
    assert "视频已不在" in _worklog_text(Path(lib.path))
    assert await repo.delete_missing_media_file(media_id, str(dest))


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_intent_with_file_gone_in_organize_scope_does_not_loop(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """复审实测的循环: 按文件范围整理、库记录在而文件不在、意图待补. 清点删行被意图挡住 -> 对账 -> 再排一个整理.

    修好后: 一次整理就清掉记录、删掉行, 不新排任务; 再跑也一样.
    """
    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    await _drop_queued_organize(repo)
    queued = await _organize_task_count(repo)
    dest.unlink()
    for _ in range(2):
        result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
            OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
        )
        assert result.success is True
    assert await repo.get_media_file(media_id) is None
    assert await repo.list_organize_intents() == []
    assert await _organize_task_count(repo) == queued, "整理任务自己处理待补记录时不得再排整理"


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_file_skipped_for_missing_metadata_is_closed_out(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """补排的整理因没有刮削信息跳过这部片: 标记清掉并写工作文件, 下次启动对账不再排."""
    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    await repo.update_media_file(media_id, metadata_id=None)
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    assert result.result is not None and result.result.skipped == 1
    assert await repo.list_organize_intents() == []
    assert "补写 NFO / 链接 / 图片的整理没有完成" in _worklog_text(Path(lib.path))
    queued = await _organize_task_count(repo)
    assert await reconcile_organize_intents(repo) == (0, 0, 0)
    assert await _organize_task_count(repo) == queued
    assert dest.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_file_failing_before_move_is_closed_out(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补排的整理在挪动前失败 (例如源文件不存在): 标记照样有出口, 不留给每次启动再排."""
    from amane.handlers.file import FileOperationsResult
    from amane.organize import PlaceOutcome

    lib, media_id, _dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None

    async def fail_before_move(*_a: object, **_k: object) -> FileOperationsResult:
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, error="源文件不存在")

    monkeypatch.setattr("amane.handlers.file.apply_file_operations", fail_before_move)
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    assert result.result is not None and result.result.failed == 1
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_file_conflict_after_intent_overwrite_restores_then_closes_out(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补排的整理写下新目标后遇到冲突没挪: 记录恢复为待补原样 (不按被占用的新目标当「已挪未提交」挂着), 再按出口收尾."""
    from amane.handlers.file import FileOperationsResult
    from amane.organize import PlaceOutcome

    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    occupied = Path(lib.path) / "Other" / "NSFS-039.mp4"
    occupied.parent.mkdir(parents=True)
    occupied.write_bytes(b"someone else")

    async def conflict_after_intent(
        *_a: object, on_move_start: Callable[[], None], **_k: object
    ) -> FileOperationsResult:
        await repo.begin_organize_intent(
            media_id, source_path=str(dest), dest_path=str(occupied), library_root=lib.path, dest_library_id=None
        )
        on_move_start()
        return FileOperationsResult(outcome=PlaceOutcome.CONFLICT, conflict_target=occupied)

    monkeypatch.setattr("amane.handlers.file.apply_file_operations", conflict_after_intent)
    await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    assert await repo.list_organize_intents() == []
    assert "补写 NFO / 链接 / 图片的整理没有完成" in _worklog_text(Path(lib.path)), "标记不得被悄悄清掉"
    assert dest.exists() and occupied.read_bytes() == b"someone else"
    row = await repo.get_media_file(media_id)
    assert row is not None and Path(row.path) == dest


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_file_organized_clears_marker(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """补排的整理成功: 标记清掉, 不写「没有完成」."""
    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    assert result.result is not None and result.result.organized == 1
    assert await repo.list_organize_intents() == []
    assert "没有完成" not in _worklog_text(Path(lib.path))
    assert dest.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_deleting_media_rows_keeps_their_intents(repo: Repository, tmp_path: Path) -> None:
    """(fork, Q626) 删影片记录 (单删 / 批量删) 不删意图记录."""
    lib, media, src, dest = await _setup(repo, tmp_path)
    assert lib.id is not None and media.id is not None
    other = await repo.create_media_file(lib.id, path=str(src.parent / "ABC-001.mp4"), number="ABC-001")
    assert other.id is not None
    for mid, path in ((media.id, src), (other.id, src.parent / "ABC-001.mp4")):
        await repo.begin_organize_intent(
            mid, source_path=str(path), dest_path=str(dest), library_root=lib.path, dest_library_id=None
        )
    assert await repo.delete_media_file(media.id)
    assert [i.media_file_id for i in await repo.list_organize_intents()] == [media.id, other.id]
    removed, missing = await repo.batch_delete_media_files([other.id])
    assert removed.count == 1 and missing == 0
    assert [i.media_file_id for i in await repo.list_organize_intents()] == [media.id, other.id]


@pytest.mark.asyncio(loop_scope="function")
async def test_stale_intent_not_matching_row_path_is_cleared(repo: Repository, tmp_path: Path) -> None:
    """意图记录的源 / 目标都不是库记录的路径 (行被删后 id 复用给了别的片): 当过期记录清掉, 不改那一行."""
    lib, media, src, _dest = await _setup(repo, tmp_path)
    assert media.id is not None
    elsewhere = tmp_path / "elsewhere"
    old_dest = elsewhere / "OLD-001.mp4"
    old_dest.parent.mkdir()
    old_dest.write_bytes(b"old film")
    await repo.begin_organize_intent(
        media.id,
        source_path=str(elsewhere / "gone.mp4"),
        dest_path=str(old_dest),
        library_root=lib.path,
        dest_library_id=None,
    )
    assert await reconcile_organize_intents(repo) == (0, 1, 0)
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == src
    assert await repo.list_organize_intents() == []
    assert old_dest.exists() and src.exists()


# --- Opus 修补第 2 轮: 提交期间取消、保留条件、enqueue 参数、暂缓不清、删行入口 ---


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_cancelled_during_commit_still_queues_sidecars(
    repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对账补提交时被取消 (提交照样写完, 之后才抛取消): 记录已是待补, 下次对账仍排补写并补落字幕."""
    import amane.handlers.file as handler_file
    from amane.db.models import TaskStatus, TaskType
    from amane.handlers.file import reconcile_organize_intent

    lib, media, src, dest = await _setup(repo, tmp_path, auto_organize=True)
    assert media.id is not None
    (src.parent / "NSFS-039.srt").write_text("subtitle")
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
    )
    dest.parent.mkdir(parents=True)
    src.rename(dest)
    real_commit = handler_file.commit_organized_media_file

    async def commit_then_cancelled(*args: object, **kwargs: object) -> bool:
        await real_commit(*args, **kwargs)  # type: ignore[arg-type]
        raise asyncio.CancelledError

    monkeypatch.setattr(handler_file, "commit_organized_media_file", commit_then_cancelled)
    intent = await repo.get_organize_intent(media.id)
    assert intent is not None
    with pytest.raises(asyncio.CancelledError):
        await reconcile_organize_intent(repo, intent)
    monkeypatch.setattr(handler_file, "commit_organized_media_file", real_commit)
    row = await repo.get_media_file(media.id)
    assert row is not None and Path(row.path) == dest  # 提交已写完
    await _assert_sidecars_pending(repo, media.id)

    await reconcile_organize_intents(repo)  # 下一次启动
    await _assert_sidecars_pending(repo, media.id)
    queued = [
        t
        for t in await repo.list_tasks(task_types=[TaskType.ORGANIZE], statuses=[TaskStatus.QUEUED])
        if media.id in (t.payload or {}).get("media_file_ids", [])
    ]
    assert queued, "提交期间被取消后, 下次对账应排补写附属文件的整理"
    assert (dest.parent / "NSFS-039.srt").exists() and not (src.parent / "NSFS-039.srt").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_kept_when_intent_library_root_unreachable(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """补排的整理没成功, 但记录的库根 (去向库, 如 NAS) 不可达: 无从确认, 标记保留."""
    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    intent = await repo.get_organize_intent(media_id)
    assert intent is not None
    await repo.begin_organize_intent(  # 阶段保留, 库根改成一个不可达的目录
        media_id,
        source_path=intent.source_path,
        dest_path=intent.dest_path,
        library_root=str(tmp_path / "offline"),
        dest_library_id=None,
    )
    await repo.update_media_file(media_id, metadata_id=None)  # 让整理跳过它
    await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    await _assert_sidecars_pending(repo, media_id)
    assert dest.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_kept_when_moved_but_commit_failed(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补排的整理把视频挪到新目标后返回失败、按磁盘对账时提交也失败: 视频在目标而库记录指着源, 标记保留待对账."""
    from amane.handlers.file import FileOperationsResult
    from amane.organize import PlaceOutcome

    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    new_dest = Path(lib.path) / "Renamed" / "NSFS-039.mp4"

    async def move_then_fail(*_a: object, on_move_start: Callable[[], None], **_k: object) -> FileOperationsResult:
        await repo.begin_organize_intent(
            media_id, source_path=str(dest), dest_path=str(new_dest), library_root=lib.path, dest_library_id=None
        )
        on_move_start()
        new_dest.parent.mkdir(parents=True)
        dest.rename(new_dest)
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, error="after move")

    async def commit_fails(*_a: object, **_k: object) -> bool:
        raise OSError("database is locked")

    monkeypatch.setattr("amane.handlers.file.apply_file_operations", move_then_fail)
    monkeypatch.setattr("amane.handlers.file.commit_organized_media_file", commit_fails)
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    assert result.result is not None and result.result.failed == 1
    intents = await repo.list_organize_intents()
    assert [(i.phase, Path(i.dest_path)) for i in intents] == [(INTENT_SIDECARS_PENDING, new_dest)]
    row = await repo.get_media_file(media_id)
    assert row is not None and Path(row.path) == dest and new_dest.exists()


async def _drop_queued_organize(repo: Repository) -> None:
    """对账排出的补写整理从队列拿掉: 模拟它已被 worker 认领在跑 (RUNNING 不算覆盖, 新入队不会被去重吞掉)."""
    from amane.db.models import TaskType

    await repo.delete_tasks(t.id for t in await repo.list_tasks(task_types=[TaskType.ORGANIZE], limit=1000))


@pytest.mark.asyncio(loop_scope="function")
async def test_settle_by_disk_on_pending_not_moved_does_not_enqueue(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """补排的整理写下新目标、挪动没发生就返回失败: 按磁盘对账走待补分支, 不另建 ORGANIZE (否则循环)."""
    from amane.handlers.file import FileOperationsResult
    from amane.organize import PlaceOutcome

    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    await _drop_queued_organize(repo)
    queued = await _organize_task_count(repo)
    new_dest = Path(lib.path) / "Renamed" / "NSFS-039.mp4"

    async def fail_without_move(*_a: object, on_move_start: Callable[[], None], **_k: object) -> FileOperationsResult:
        await repo.begin_organize_intent(
            media_id, source_path=str(dest), dest_path=str(new_dest), library_root=lib.path, dest_library_id=None
        )
        on_move_start()
        return FileOperationsResult(outcome=PlaceOutcome.FAILED, error="before move")

    monkeypatch.setattr("amane.handlers.file.apply_file_operations", fail_without_move)
    await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    assert await _organize_task_count(repo) == queued
    assert dest.exists() and not new_dest.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_prune_on_pending_outside_library_does_not_enqueue(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """清点步骤遇到待补且视频在库根之外 (删行被意图挡住): 对账不另建 ORGANIZE."""
    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    await _drop_queued_organize(repo)
    queued = await _organize_task_count(repo)
    outside = tmp_path / "outside" / "NSFS-039.mp4"
    outside.parent.mkdir()
    dest.rename(outside)
    await repo.update_media_file(media_id, path=str(outside))
    await repo.begin_organize_intent(
        media_id, source_path=str(outside), dest_path=str(outside), library_root=lib.path, dest_library_id=None
    )
    await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id])
    )
    assert await _organize_task_count(repo) == queued
    assert outside.exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_held_back_after_failed_duration_recheck_keeps_marker(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """片长重判出错、这次暂缓的待补文件: 之后还会被整理, 标记不清."""
    lib, media_id, _dest = await _setup_pending(repo, tmp_path)
    assert lib.id is not None
    row = await repo.get_media_file(media_id)
    assert row is not None
    gone = await repo.create_media_file(  # 同一部片的另一份, 磁盘上已不在: 清点删掉它后重判片长
        lib.id,
        path=str(Path(lib.path) / "incoming" / "NSFS-039-B.mp4"),
        number="NSFS-039",
        status=MediaFileStatus.SCRAPED,
        metadata_id=row.metadata_id,
    )
    assert gone.id is not None

    async def recheck_fails(*_a: object, **_k: object) -> bool:
        return False

    monkeypatch.setattr("amane.handlers.file.recheck_after_removal", recheck_fails)
    result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
        OrganizePayload(library_id=lib.id, media_file_ids=[media_id, gone.id])
    )
    assert result.result is not None and result.result.skipped >= 1
    await _assert_sidecars_pending(repo, media_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_undo_of_media_path_drops_intent(repo: Repository, tmp_path: Path) -> None:
    """测试模式撤回把库记录改回原路径: 这部片的整理意图 (含待补) 一并删掉, 免得对账再排整理把撤回做回去."""
    from amane.handlers.test_mode import TestModeUndoHandler
    from amane.library.journal import JournalEntry, JournalOp

    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    intent = await repo.get_organize_intent(media_id)
    assert intent is not None
    src = Path(intent.source_path)
    dest.rename(src)  # 文件系统已撤回
    entry = JournalEntry(
        seq=1, ts="t", op=JournalOp.MEDIA_PATH, path=str(src), dest=str(dest), media_file_id=media_id, library_id=lib.id
    )
    outcome = await TestModeUndoHandler(repo)._undo_media_path(entry)
    assert outcome.status.name == "UNDONE"
    assert await repo.list_organize_intents() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_and_library_delete_keep_intents(repo: Repository, tmp_path: Path) -> None:
    """(fork, Q626) 弃置影片、删库删掉 MediaFile 行时, 意图记录留着."""
    from amane.db.discard import DiscardRecord

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert lib.id is not None and media.id is not None and media.metadata_id is not None
    other = await repo.create_media_file(lib.id, path=str(src.parent / "ABC-001.mp4"), number="ABC-001")
    assert other.id is not None
    for mid in (media.id, other.id):
        await repo.begin_organize_intent(
            mid, source_path=str(src), dest_path=str(dest), library_root=lib.path, dest_library_id=None
        )
    assert await repo.apply_metadata_discard(media.metadata_id, DiscardRecord(reasons=["x"]), [media.id])
    assert [i.media_file_id for i in await repo.list_organize_intents()] == [media.id, other.id]
    await repo.delete_library(lib.id)
    assert [i.media_file_id for i in await repo.list_organize_intents()] == [media.id, other.id]


# --- PR 100 复审遗留 (Q97 Q98 Q99) ---


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_intent_replanned_then_both_gone_is_cleared_with_worklog(
    repo: Repository, tmp_path: Path
) -> None:
    """Q97: 待补记录被补排的整理改写成新目标后, 视频在源 (库记录处) 和新目标都不在: 清记录、工作文件必留一行, 不再排整理."""
    from amane.handlers.file import IntentOutcome, reconcile_organize_intent

    lib, media_id, dest = await _setup_pending(repo, tmp_path)
    replanned = dest.parent.parent / "NSFS-039 (new)" / "NSFS-039.mp4"
    # 补排的整理写下新目标 (源是库记录的位置); 记录仍是待补.
    await repo.begin_organize_intent(
        media_id, source_path=str(dest), dest_path=str(replanned), library_root=lib.path, dest_library_id=None
    )
    await _assert_sidecars_pending(repo, media_id)
    queued = await _organize_task_count(repo)
    dest.unlink()
    intent = await repo.get_organize_intent(media_id)
    assert intent is not None
    assert await reconcile_organize_intent(repo, intent) is IntentOutcome.CLEARED
    assert await repo.list_organize_intents() == []
    assert await _organize_task_count(repo) == queued
    assert "源文件与目标都不在" in _worklog_text(Path(lib.path))


async def _setup_copy_interrupted_after_subtitle(repo: Repository, tmp_path: Path, subtitle_at_target: bytes):
    """复制方式整理在视频与字幕都落好之后、提交之前被打断: 源目录的视频和字幕都还在 (复制不删源)."""
    from amane.enums import MoveMode

    lib, media, src, dest = await _setup(repo, tmp_path)
    assert media.id is not None
    (src.parent / "NSFS-039.srt").write_bytes(b"subtitle")
    await repo.begin_organize_intent(
        media.id,
        source_path=str(src),
        dest_path=str(dest),
        library_root=lib.path,
        dest_library_id=None,
        move_mode=str(MoveMode.COPY),
    )
    dest.parent.mkdir(parents=True)
    dest.write_bytes(src.read_bytes())
    (dest.parent / "NSFS-039.srt").write_bytes(subtitle_at_target)
    return lib, media, src, dest


@pytest.mark.asyncio(loop_scope="function")
async def test_copy_mode_carry_over_skips_subtitle_already_placed(repo: Repository, tmp_path: Path) -> None:
    """Q98: 复制方式下中断前字幕已落好 (内容相同), 对账补字幕不往工作文件写「字幕目标已被占用」."""
    lib, _media, src, dest = await _setup_copy_interrupted_after_subtitle(repo, tmp_path, b"subtitle")
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    assert "字幕目标已被占用" not in _worklog_text(Path(lib.path))
    assert (src.parent / "NSFS-039.srt").exists() and (dest.parent / "NSFS-039.srt").read_bytes() == b"subtitle"


@pytest.mark.asyncio(loop_scope="function")
async def test_copy_mode_carry_over_still_reports_different_subtitle(repo: Repository, tmp_path: Path) -> None:
    """Q98 反例: 目标处是另一份字幕 (内容不同), 照样记冲突, 不覆盖."""
    lib, _media, _src, dest = await _setup_copy_interrupted_after_subtitle(repo, tmp_path, b"other subtitle")
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    assert "字幕目标已被占用" in _worklog_text(Path(lib.path))
    assert (dest.parent / "NSFS-039.srt").read_bytes() == b"other subtitle"


@pytest.mark.asyncio(loop_scope="function")
async def test_cross_library_carry_over_uses_source_library_subtitle_extensions(
    repo: Repository, tmp_path: Path
) -> None:
    """Q99: 跨库整理中断后补字幕, 发现字幕按源库的字幕扩展名, 落盘保留字幕自己的扩展名; 不看去向库的扩展名设置."""
    lib, media, src, _dest = await _setup(repo, tmp_path)
    assert lib.id is not None and media.id is not None
    target_root = tmp_path / "target"
    target_root.mkdir()
    target = await repo.create_library(name="dst", path=str(target_root), write_nfo=False, subtitle_extensions=[".srt"])
    assert target.id is not None
    await repo.update_library(lib.id, organize_target_id=target.id, subtitle_extensions=[".ass"])
    (src.parent / "NSFS-039.ass").write_bytes(b"ass subtitle")
    (src.parent / "NSFS-039.srt").write_bytes(b"srt subtitle")  # 源库不认 .srt: 不该被带走
    dest = target_root / "Studio" / "NSFS-039" / "NSFS-039.mp4"
    await repo.begin_organize_intent(
        media.id, source_path=str(src), dest_path=str(dest), library_root=target.path, dest_library_id=target.id
    )
    dest.parent.mkdir(parents=True)
    src.rename(dest)
    assert await reconcile_organize_intents(repo) == (1, 0, 0)
    assert (dest.parent / "NSFS-039.ass").read_bytes() == b"ass subtitle"
    assert not (dest.parent / "NSFS-039.srt").exists()
    assert (src.parent / "NSFS-039.srt").exists() and not (src.parent / "NSFS-039.ass").exists()


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_source_removal_is_recorded_in_outputs_manifest(repo: Repository, tmp_path: Path) -> None:
    """启动对账补删源文件没经 fsops: 成果清单补记这次挪动 (源 move_out、目标 move_in), 归属是这个文件所属的片."""
    import shutil

    from amane.enums import MoveMode
    from amane.library.outputs import OutputQuery, OutputsStore, set_outputs

    store = OutputsStore(tmp_path / "_data" / "outputs.db")
    store.version_source = lambda: "test-version"
    previous = set_outputs(store)
    try:
        lib, media, src, dest = await _setup(repo, tmp_path)
        assert media.id is not None
        await repo.begin_organize_intent(
            media.id,
            source_path=str(src),
            dest_path=str(dest),
            library_root=lib.path,
            dest_library_id=None,
            move_mode=str(MoveMode.MOVE),
        )
        dest.parent.mkdir(parents=True)
        dest.write_bytes(src.read_bytes())
        shutil.copystat(src, dest)
        assert await reconcile_organize_intents(repo) == (1, 0, 0)
        assert not src.exists()
        rows, _ = store.list_rows(OutputQuery(), limit=10)
        by_action = {r["action"]: r for r in rows}
        assert by_action["move_out"]["path"] == str(src) and by_action["move_out"]["to_path"] == str(dest)
        assert by_action["move_in"]["path"] == str(dest) and by_action["move_in"]["from_path"] == str(src)
        assert (
            by_action["move_in"]["media_file_id"] == media.id
            and by_action["move_in"]["metadata_id"] == media.metadata_id
        )
        assert by_action["move_in"]["kind"] == "video"
    finally:
        set_outputs(previous)
        store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_reconcile_records_strm_kind_by_file_name(repo: Repository, tmp_path: Path) -> None:
    """启动对账补记挪动时不写死 video: 按文件名推断, .strm 记成 strm."""
    import shutil

    from amane.enums import MoveMode
    from amane.library.outputs import OutputQuery, OutputsStore, set_outputs

    store = OutputsStore(tmp_path / "_data" / "outputs.db")
    store.version_source = lambda: "test-version"
    previous = set_outputs(store)
    try:
        lib, media, src, dest = await _setup(repo, tmp_path)
        assert media.id is not None
        dest = dest.with_suffix(".strm")
        await repo.begin_organize_intent(
            media.id,
            source_path=str(src),
            dest_path=str(dest),
            library_root=lib.path,
            dest_library_id=None,
            move_mode=str(MoveMode.MOVE),
        )
        dest.parent.mkdir(parents=True)
        dest.write_bytes(src.read_bytes())
        shutil.copystat(src, dest)
        assert await reconcile_organize_intents(repo) == (1, 0, 0)
        rows, _ = store.list_rows(OutputQuery(), limit=10)
        by_action = {r["action"]: r for r in rows}
        assert by_action["move_in"]["path"] == str(dest) and by_action["move_in"]["kind"] == "strm"
    finally:
        set_outputs(previous)
        store.close()


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_records_outputs_under_the_films_owner(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path
) -> None:
    """整理一部片: 视频挪动与 NFO 都记进成果清单, 归属 (元数据 / 媒体文件 / 番号 / 库) 来自 execute_file_operations 的 @owned_by."""
    from amane.library.outputs import OutputQuery, OutputsStore, set_outputs

    store = OutputsStore(tmp_path / "_data" / "outputs.db")
    store.version_source = lambda: "test-version"
    previous = set_outputs(store)
    try:
        lib, media, src, dest = await _setup(repo, tmp_path)
        assert lib.id is not None
        result = await OrganizeHandler(repo, HotSettings(), resource_store).handle(
            OrganizePayload(library_id=lib.id, path=lib.path)
        )
        assert result.success is True and dest.exists()
        rows, _ = store.list_rows(OutputQuery(), limit=50)
        by_name = {Path(r["path"]).name: r for r in rows if r["action"] != "move_out"}
        for name in ("NSFS-039.mp4", "NSFS-039.nfo"):
            row = by_name[name]
            assert (row["metadata_id"], row["media_file_id"], row["number"], row["library_id"]) == (
                media.metadata_id,
                media.id,
                "NSFS-039",
                lib.id,
            ), name
        assert by_name["NSFS-039.mp4"]["action"] == "move_in"
        assert by_name["NSFS-039.mp4"]["from_path"] == str(src)
    finally:
        set_outputs(previous)
        store.close()
