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
    from amane.db.repository import Repository
    from amane.media import ResourceStore


async def _assert_sidecars_pending(repo: Repository, media_id: int) -> None:
    """对账只补了路径: 意图记录保留为 sidecars_pending, 补排的整理成功落盘才清."""
    intents = await repo.list_organize_intents()
    assert [(i.media_file_id, i.phase) for i in intents] == [(media_id, INTENT_SIDECARS_PENDING)]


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
    """跨卷挪动只差删源: 两边大小一致 -> 删临时文件、补删源、提交路径, 并排一个补写 NFO 的整理任务."""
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

    async def slow_nfo(*_a: object, **_k: object) -> None:
        in_nfo.set()
        await asyncio.sleep(0.3)

    monkeypatch.setattr("amane.handlers.file.write_nfo_file", slow_nfo)
    task = asyncio.create_task(
        OrganizeHandler(repo, HotSettings(), resource_store, safe_dirs=None).handle(
            OrganizePayload(library_id=lib.id, path=lib.path, write_nfo=True)
        )
    )
    await asyncio.wait_for(in_nfo.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    csv_files = list(target_root.glob("*.csv"))
    assert csv_files and "NSFS-039" in csv_files[0].read_text(encoding="utf-8-sig")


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
