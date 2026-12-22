"""按「磁盘上没有」删库内记录的各条路径: 网络盘断开时一行不删, 真的不在时照删."""

import errno
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from amane.config import HotSettings
from amane.db.models import Library
from amane.db.repository import Repository
from amane.handlers import (
    CleanupHandler,
    CleanupPayload,
    OrganizeHandler,
    OrganizePayload,
    RefreshHandler,
    RefreshPayload,
)
from amane.handlers.missing_files import HoldReason, judge_missing, removal_limit
from amane.handlers.models import CleanupResult, RefreshResult, ScanMode
from amane.library.delete import delete_target
from amane.library.presence import Presence, RootState, confirm_missing, probe_path, probe_root
from tests.flaky_share import DISCONNECT_ERRORS, FlakyShare

KINDS = sorted(DISCONNECT_ERRORS)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "share"
    root.mkdir()
    return root


async def _library(repo: Repository, root: Path, count: int = 12) -> tuple[Library, list[Path]]:
    lib = await repo.create_library(name="lib", path=str(root))
    assert lib.id is not None
    paths = [root / f"d{i:02}" / f"ABC-{i:03}.mp4" for i in range(count)]
    for path in paths:
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x" * 16)
        await repo.create_media_file(library_id=lib.id, path=str(path), size=16)
    return lib, paths


async def _left(repo: Repository) -> set[str]:
    return {Path(media.path).name for media in await repo.list_media_files(limit=None)}


# --- 单条路径与库根的查询 ---


@pytest.mark.parametrize("kind", KINDS)
def test_probe_distinguishes_missing_from_unreadable(root: Path, monkeypatch, kind: str):
    present = root / "a.mp4"
    present.write_bytes(b"x")
    assert probe_path(present) is Presence.PRESENT
    assert probe_path(root / "gone" / "b.mp4") is Presence.ABSENT
    assert probe_path(present / "child.mp4") is Presence.ABSENT  # 上级成了文件
    share = FlakyShare(root, monkeypatch, kind)
    share.disconnect()
    # 映射盘断开时单条查询与「不存在」无法区分, 靠库根核对.
    expected = Presence.ABSENT if kind == "drive_gone" else Presence.UNKNOWN
    assert probe_path(present) is expected
    assert probe_root(root) is RootState.UNREACHABLE


def test_probe_permission_error_is_unknown(root: Path, monkeypatch):
    def denied(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "denied", str(path))

    monkeypatch.setattr(os, "lstat", denied)
    assert probe_path(root / "a.mp4") is Presence.UNKNOWN


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("drop_after", range(12))
def test_confirm_missing_never_reports_absent_when_share_drops(root: Path, monkeypatch, kind: str, drop_after: int):
    """在核对过程的任何一步断开, 磁盘上有的文件都不会被报成不在."""
    names = {i: str(root / f"{i}.mp4") for i in range(4)}
    for path in names.values():
        Path(path).write_bytes(b"x")
    share = FlakyShare(root, monkeypatch, kind)
    share.drop_after(drop_after)
    report = confirm_missing.sync(names, str(root))
    assert report.absent == []
    assert sorted([*report.present, *report.unknown]) == list(names)


def test_confirm_missing_stops_querying_after_disconnect(root: Path, monkeypatch):
    """断网时每次查询都可能等到超时: 库根确认不可达后不再逐条查."""
    share = FlakyShare(root, monkeypatch, "name_deleted")
    share.drop_after(1)
    report = confirm_missing.sync({i: str(root / f"{i}.mp4") for i in range(500)}, str(root))
    assert report.root is RootState.UNREACHABLE and len(report.unknown) == 500
    assert share.queries < 10


# --- 数量判定 ---


@pytest.mark.parametrize(("total", "limit"), [(0, 5), (1, 5), (50, 5), (51, 6), (200, 20), (500, 50), (9000, 50)])
def test_removal_limit(total: int, limit: int):
    assert removal_limit(total) == limit


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("gone", "recent", "by_user", "removable", "reason"),
    [
        (5, 0, False, 5, None),
        (6, 0, False, 0, HoldReason.MASS),
        (3, 2, False, 3, None),
        (3, 3, False, 0, HoldReason.MASS),
        (11, 0, True, 11, None),
    ],
)
async def test_judge_missing_by_count(repo, root, gone, recent, by_user, removable, reason):
    lib, paths = await _library(repo, root)
    for path in paths[:gone]:
        path.unlink()
    rows = await repo.list_media_files(limit=None)
    verdict = await judge_missing(lib, rows, total=len(rows), recently_removed=recent, requested_by_user=by_user)
    assert len(verdict.removable) == removable
    assert verdict.reason is reason
    assert len(verdict.held) == (0 if reason is None else gone)
    assert len(verdict.present) == len(paths) - gone


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("count", "held"), [(5, 0), (6, 6)])
@pytest.mark.parametrize("by_user", [True, False])
async def test_empty_root_is_not_trusted(repo, root, count: int, held: int, by_user: bool):
    """库根变空与挂载掉了无法区分: 用户点名移除也保留 (少量除外)."""
    lib, paths = await _library(repo, root, count)
    for path in paths:
        shutil.rmtree(path.parent)
    rows = await repo.list_media_files(limit=None)
    verdict = await judge_missing(lib, rows, total=len(rows), requested_by_user=by_user)
    assert len(verdict.held) == held
    assert verdict.reason is (HoldReason.EMPTY_ROOT if held else None)


@pytest.mark.asyncio(loop_scope="function")
async def test_judge_missing_per_root(repo, tmp_path):
    """多个文件夹的库: 掉线的那个文件夹不影响另一个, 也不被它带着删."""
    main, extra = tmp_path / "main", tmp_path / "extra"
    main.mkdir()
    lib = await repo.create_library(name="lib", path=str(main), extra_paths=[str(extra)])
    assert lib.id is not None
    (main / "keep.txt").write_bytes(b"x")
    await repo.create_media_file(library_id=lib.id, path=str(main / "A-001.mp4"))
    await repo.create_media_file(library_id=lib.id, path=str(extra / "B-001.mp4"))
    rows = await repo.list_media_files(limit=None)
    verdict = await judge_missing(lib, rows, total=len(rows))
    assert [Path(m.path).name for m in verdict.removable] == ["A-001.mp4"]
    assert [Path(m.path).name for m in verdict.held] == ["B-001.mp4"]
    assert verdict.reason is HoldReason.UNREACHABLE


# --- 扫描的移除模式 ---


def _refresh(lib: Library, *modes: ScanMode) -> RefreshPayload:
    assert lib.id is not None
    return RefreshPayload(library_id=lib.id, path=lib.path, recursive=True, scan=set(modes), scrape=set())


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("modes", [(ScanMode.remove,), (ScanMode.add, ScanMode.remove)])
@pytest.mark.parametrize("drop_after", [2, 9, 13])
async def test_refresh_remove_during_disconnect(repo, root, monkeypatch, kind, modes, drop_after):
    lib, paths = await _library(repo, root)
    share = FlakyShare(root, monkeypatch, kind)
    share.drop_after(drop_after)
    result = await RefreshHandler(repo).handle(_refresh(lib, *modes))
    assert share.down
    assert await _left(repo) == {path.name for path in paths}
    if result.success:
        assert isinstance(result.result, RefreshResult)
        assert result.result.removed == 0 and result.result.kept_missing > 0


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_keeps_rows_whose_directory_was_unreadable_during_walk(repo, root, monkeypatch):
    """遍历时读不到、核对时又能读到: 遍历结果缺项, 不能据此移除."""
    lib, paths = await _library(repo, root)
    share = FlakyShare(root, monkeypatch)
    blocked = str(paths[0].parent)
    share.unreadable.add(blocked)
    real_judge = judge_missing

    async def judge(*args, **kwargs):
        share.unreadable.clear()
        return await real_judge(*args, **kwargs)

    monkeypatch.setattr("amane.handlers.refresh.judge_missing", judge)
    paths[1].unlink()
    result = await RefreshHandler(repo).handle(_refresh(lib, ScanMode.add, ScanMode.remove))
    assert result.result is not None and result.result.removed == 1
    assert await _left(repo) == {path.name for path in paths} - {paths[1].name}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("modes", [(ScanMode.remove,), (ScanMode.add, ScanMode.remove)])
async def test_refresh_remove_deletes_real_missing(repo, root, modes):
    """用户点名移除: 确认不在的全部移除, 不受数量上限限制."""
    lib, paths = await _library(repo, root)
    for path in paths[:10]:
        shutil.rmtree(path.parent)
    result = await RefreshHandler(repo).handle(_refresh(lib, *modes))
    assert result.result is not None
    assert (result.result.removed, result.result.kept_missing) == (10, 0)
    assert await _left(repo) == {path.name for path in paths[10:]}


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_remove_still_drops_files_excluded_by_rules(repo, root):
    """文件还在、但库规则已把它排除: 完整遍历后照旧移除."""
    lib, paths = await _library(repo, root, 3)
    assert lib.id is not None
    await repo.update_library(lib.id, blacklist_patterns=["ABC-001"])
    result = await RefreshHandler(repo).handle(_refresh(lib, ScanMode.add, ScanMode.remove))
    assert result.result is not None and result.result.removed == 1
    assert await _left(repo) == {paths[0].name, paths[2].name}


# --- 清理任务 ---

_CLEANUP = CleanupPayload(remove_missing_files=True, remove_unreferenced_resources=False)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("drop_after", [0, 5])
async def test_cleanup_during_disconnect(repo, root, tmp_path, monkeypatch, kind, drop_after):
    """一个库掉线不删它的行, 也不妨碍清理另一个库."""
    _, paths = await _library(repo, root)
    other = tmp_path / "local"
    other.mkdir()
    (other / "keep.txt").write_bytes(b"x")
    local = await repo.create_library(name="local", path=str(other))
    assert local.id is not None
    await repo.create_media_file(library_id=local.id, path=str(other / "GONE-001.mp4"))
    share = FlakyShare(root, monkeypatch, kind)
    share.drop_after(drop_after)
    result = await CleanupHandler(repo, MagicMock()).handle(_CLEANUP)
    assert isinstance(result.result, CleanupResult)
    assert result.result.files_removed == 1
    assert result.result.files_kept > 0
    assert await _left(repo) == {path.name for path in paths}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("gone", "removed", "kept"), [(5, 5, 0), (6, 0, 6)])
async def test_cleanup_limits_count(repo, root, gone, removed, kept):
    """清理可由定时任务触发, 没有用户点名, 受数量上限限制."""
    _, paths = await _library(repo, root)
    for path in paths[:gone]:
        path.unlink()
    result = await CleanupHandler(repo, MagicMock()).handle(_CLEANUP)
    assert isinstance(result.result, CleanupResult)
    assert (result.result.files_removed, result.result.files_kept) == (removed, kept)
    assert len(await _left(repo)) == len(paths) - removed


# --- 整理前清行 ---


def _organizer(repo: Repository) -> OrganizeHandler:
    return OrganizeHandler(repo, HotSettings(), MagicMock())


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_aborts_when_share_drops_during_prune(repo, root, monkeypatch):
    lib, paths = await _library(repo, root)
    assert lib.id is not None
    share = FlakyShare(root, monkeypatch)
    share.drop_after(6)
    result = await _organizer(repo).handle(OrganizePayload(library_id=lib.id, path=lib.path))
    assert share.down
    assert not result.success and result.error is not None and "读不到" in result.error
    assert await _left(repo) == {path.name for path in paths}


# --- 清单删除 ---


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("kind", KINDS)
async def test_delete_target_reports_failure_when_unreadable(root, monkeypatch, kind):
    """「已不在」的目标会连带删库内记录, 断开时不能报成已不在."""
    target = root / "junk.mp4"
    target.write_bytes(b"x")
    (root / "keep.txt").write_bytes(b"x")
    share = FlakyShare(root, monkeypatch, kind)
    share.disconnect()
    assert (await delete_target(target, library_root=root)).status == "failed"
    share.reconnect()
    target.unlink()
    assert (await delete_target(target, library_root=root)).status == "changed"
