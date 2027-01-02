"""按「磁盘上没有」删库内记录的各条路径: 网络盘断开时一行不删, 真的不在时照删."""

import errno
import os
import shutil
import sys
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
    missing_files,
)
from amane.handlers.file import IntentOutcome, commit_organized_media_file, reconcile_organize_intent
from amane.handlers.missing_files import HoldReason, RemovalBasis, judge_missing, removal_limit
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
    (root / "dir.mp4").mkdir()
    assert probe_path(root / "dir.mp4") is Presence.ABSENT  # 文件成了同名目录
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


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("down_at", [{2}, {2, 3}, {4}, {5}, {4, 5}, {2, 4, 5}])
def test_confirm_missing_with_flapping_share(root: Path, monkeypatch, kind: str, down_at: set[int]):
    """时断时续: 两遍查询与每遍前后的库根核对缺一不可. 一个文件时查询依次为 根、文件、根、文件、根."""
    path = root / "a.mp4"
    path.write_bytes(b"x")
    FlakyShare(root, monkeypatch, kind).down_at = down_at
    assert confirm_missing.sync({0: str(path)}, str(root)).absent == []


def test_confirm_missing_needs_second_look(root: Path, monkeypatch):
    """确实不在的文件, 第二遍时读不到或断开: 不算确认."""
    (root / "keep.txt").write_bytes(b"x")
    share = FlakyShare(root, monkeypatch, "name_deleted")
    gone = {0: str(root / "gone.mp4")}
    assert confirm_missing.sync(gone, str(root)).absent == [0]
    for offset, state in ((4, RootState.READABLE), (5, RootState.UNREACHABLE)):
        share.down_at = {share.queries + offset}
        report = confirm_missing.sync(gone, str(root))
        assert (report.root, report.absent, report.unknown) == (state, [], [0])


# --- 数量判定 ---


@pytest.mark.parametrize(("total", "limit"), [(0, 5), (1, 5), (50, 5), (51, 6), (200, 20), (500, 50), (9000, 50)])
def test_removal_limit(total: int, limit: int):
    assert removal_limit(total) == limit


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("gone", "recent", "basis", "held"),
    [
        (5, 0, RemovalBasis.REPORTED, False),
        (6, 0, RemovalBasis.REPORTED, True),
        (3, 2, RemovalBasis.REPORTED, False),
        (3, 3, RemovalBasis.REPORTED, True),
        (5, 0, RemovalBasis.SIGHT, False),
        (6, 0, RemovalBasis.SIGHT, True),
        (11, 0, RemovalBasis.REQUESTED, False),
    ],
)
async def test_judge_missing_by_count(repo, root, monkeypatch, gone, recent, basis, held):
    monkeypatch.setattr(missing_files, "_CHUNK", 4)
    lib, paths = await _library(repo, root)
    for path in paths[:gone]:
        path.unlink()
    rows = await repo.list_media_files(limit=None)
    verdict = await judge_missing(lib, rows, total=len(rows), recently_removed=recent, basis=basis)
    assert len(verdict.removable) == (0 if held else gone)
    assert {reason: len(rows) for reason, rows in verdict.held_by.items()} == ({HoldReason.MASS: gone} if held else {})
    assert len(verdict.present) == len(paths) - gone


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("basis", list(RemovalBasis))
@pytest.mark.parametrize("drop_after", range(0, 20, 3))
async def test_judge_missing_across_chunks(repo, root, monkeypatch, basis, drop_after):
    """分块核对的任何一步断开: 之前几块确认不在的也不删."""
    monkeypatch.setattr(missing_files, "_CHUNK", 4)
    lib, paths = await _library(repo, root)
    paths[0].unlink()
    paths[-1].unlink()  # 首尾两块各一个
    rows = await repo.list_media_files(limit=None)
    share = FlakyShare(root, monkeypatch, "drive_gone")
    share.drop_after(drop_after)
    verdict = await judge_missing(lib, rows, total=len(rows), basis=basis)
    assert share.down
    assert verdict.removable == []
    assert len(verdict.present) + len(verdict.held) == len(paths)
    assert verdict.reasons == ["unreachable"]


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("basis", "count", "held"),
    [
        (RemovalBasis.REQUESTED, 5, 0),
        (RemovalBasis.REQUESTED, 6, 6),
        (RemovalBasis.REPORTED, 5, 5),
        (RemovalBasis.REPORTED, 6, 6),
        (RemovalBasis.SIGHT, 1, 1),
    ],
)
async def test_empty_root_is_not_trusted(repo, root, basis: RemovalBasis, count: int, held: int):
    """库根变空与挂载掉了无法区分: 用户点名移除也保留 (少量除外); 有报告或只凭看不到的一行不删."""
    lib, paths = await _library(repo, root, count)
    for path in paths:
        shutil.rmtree(path.parent)
    rows = await repo.list_media_files(limit=None)
    verdict = await judge_missing(lib, rows, total=len(rows), basis=basis)
    assert len(verdict.held) == held
    assert verdict.reasons == (["empty_root"] if held else [])
    # 告警里给用户的出路: 确认是自己清空的, 就在库文件夹里放一个文件再点名移除.
    (root / "keep.txt").write_bytes(b"x")
    verdict = await judge_missing(lib, rows, total=len(rows), basis=RemovalBasis.REQUESTED)
    assert len(verdict.removable) == count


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
    verdict = await judge_missing(lib, rows, total=len(rows), basis=RemovalBasis.REPORTED)
    assert [Path(m.path).name for m in verdict.removable] == ["A-001.mp4"]
    assert [Path(m.path).name for m in verdict.held_by[HoldReason.UNREACHABLE]] == ["B-001.mp4"]


@pytest.mark.asyncio(loop_scope="function")
async def test_judge_missing_with_one_unreadable_directory(repo, root, monkeypatch):
    """库根可读、个别路径读不到: 只留那几行, 别的照删."""
    lib, paths = await _library(repo, root)
    paths[1].unlink()
    FlakyShare(root, monkeypatch).unreadable.add(str(paths[0].parent))
    rows = await repo.list_media_files(limit=None)
    verdict = await judge_missing(lib, rows, total=len(rows), basis=RemovalBasis.SIGHT)
    assert [Path(m.path) for m in verdict.removable] == [paths[1]]
    assert [Path(m.path) for m in verdict.held_by[HoldReason.UNREADABLE]] == [paths[0]]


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
async def test_refresh_keeps_rows_when_walk_saw_empty_mount_point(repo, root, tmp_path, monkeypatch):
    """遍历时露出空挂载点 (没有任何读取失败)、核对前又挂回: 文件都在, 一行不删."""
    lib, paths = await _library(repo, root)
    aside = tmp_path / "aside"
    root.rename(aside)
    root.mkdir()
    real_judge = judge_missing

    async def judge(*args, **kwargs):
        root.rmdir()
        aside.rename(root)
        return await real_judge(*args, **kwargs)

    monkeypatch.setattr("amane.handlers.refresh.judge_missing", judge)
    result = await RefreshHandler(repo).handle(_refresh(lib, ScanMode.add, ScanMode.remove))
    assert result.result is not None and result.result.removed == 0
    assert await _left(repo) == {path.name for path in paths}


@pytest.mark.skipif(sys.platform != "win32", reason="须在不分大小写的盘上")
@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("already_doubled", [False, True])
async def test_refresh_follows_case_only_rename(repo, root, already_doubled: bool):
    """只改大小写: 改原来那一行, 不另建; 以前已经建成两行的, 留下现在的大小写."""
    lib, paths = await _library(repo, root, 3)
    assert lib.id is not None
    [first] = [media for media in await repo.list_media_files(limit=None) if media.path == str(paths[0])]
    renamed = paths[0].parent.with_name("D00") / "abc-000.mp4"
    paths[0].rename(paths[0].with_name(renamed.name))
    paths[0].parent.rename(renamed.parent)
    expected = first.id
    if already_doubled:
        expected = (await repo.create_media_file(library_id=lib.id, path=str(renamed), size=16)).id
    for modes in ((ScanMode.add,), (ScanMode.add, ScanMode.remove), (ScanMode.remove,)):
        result = await RefreshHandler(repo).handle(_refresh(lib, *modes))
        assert result.result is not None and result.result.added == 0
    rows = {media.path: media.id for media in await repo.list_media_files(limit=None)}
    assert len(rows) == 3
    assert rows[str(renamed)] == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_refresh_remove_drops_files_in_skipped_directories(repo, root):
    """遍历不进入的系统目录里的行: 文件在也照旧移除."""
    lib, paths = await _library(repo, root, 2)
    assert lib.id is not None
    hidden = root / "#recycle" / "OLD-001.mp4"
    hidden.parent.mkdir()
    hidden.write_bytes(b"x")
    await repo.create_media_file(library_id=lib.id, path=str(hidden))
    await RefreshHandler(repo).handle(_refresh(lib, ScanMode.add, ScanMode.remove))
    assert await _left(repo) == {path.name for path in paths}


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


@pytest.mark.asyncio(loop_scope="function")
async def test_organize_skips_only_unreadable_rows(repo, root, monkeypatch):
    """一个子目录读不到不妨碍整理其余文件."""
    lib, paths = await _library(repo, root)
    assert lib.id is not None
    paths[1].unlink()
    FlakyShare(root, monkeypatch).unreadable.add(str(paths[0].parent))
    result = await _organizer(repo).handle(OrganizePayload(library_id=lib.id, path=lib.path))
    assert result.success
    assert await _left(repo) == {path.name for path in paths} - {paths[1].name}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("kind", KINDS)
async def test_commit_outside_library_keeps_row_when_unreadable(repo, root, tmp_path, monkeypatch, kind):
    """文件被整理到库外时按「源不在」删行: 断开时看不到不算."""
    _, paths = await _library(repo, root, 2)
    rows = {Path(media.path): media for media in await repo.list_media_files(limit=None)}
    placed = tmp_path / "elsewhere" / "ABC-000.mp4"
    share = FlakyShare(root, monkeypatch, kind)
    share.disconnect()
    assert await commit_organized_media_file(repo, rows[paths[0]], placed, root)
    assert len(await _left(repo)) == 2
    share.reconnect()
    paths[0].unlink()
    assert await commit_organized_media_file(repo, rows[paths[0]], placed, root)
    assert await _left(repo) == {paths[1].name}


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("pending", [True, False])
async def test_reconcile_keeps_intent_when_file_unreadable(repo, root, monkeypatch, pending: bool):
    """意图对账: 库根可读但文件读不到时保留意图; 清掉后这一行会被当成缺失删掉."""
    lib, paths = await _library(repo, root, 1)
    [media] = await repo.list_media_files(limit=None)
    assert media.id is not None
    dest = str(paths[0]) if pending else str(root / "new" / "ABC-000.mp4")
    await repo.begin_organize_intent(
        media.id, source_path=media.path, dest_path=dest, library_root=lib.path, dest_library_id=None, move_mode="move"
    )
    if pending:
        await repo.mark_organize_intent_pending(media.id)
    intent = await repo.get_organize_intent(media.id)
    assert intent is not None
    share = FlakyShare(root, monkeypatch)
    share.unreadable.add(str(paths[0].parent))
    assert await reconcile_organize_intent(repo, intent, enqueue=False) is IntentOutcome.KEPT
    assert await repo.get_organize_intent(media.id) is not None


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("mounted", [True, False])
async def test_reconcile_keeps_intent_on_empty_mount_point(repo, root, pending: bool, mounted: bool):
    """重启对账时盘还没挂上, 库根是空的挂载点: 源与目标都看不到也保留意图. 库里有别的内容时照旧清掉."""
    lib, paths = await _library(repo, root, 1)
    [media] = await repo.list_media_files(limit=None)
    assert media.id is not None
    dest = str(paths[0]) if pending else str(root / "new" / "ABC-000.mp4")
    await repo.begin_organize_intent(
        media.id, source_path=media.path, dest_path=dest, library_root=lib.path, dest_library_id=None, move_mode="move"
    )
    if pending:
        await repo.mark_organize_intent_pending(media.id)
    intent = await repo.get_organize_intent(media.id)
    assert intent is not None
    shutil.rmtree(paths[0].parent)
    if mounted:
        (root / "keep.txt").write_bytes(b"x")
    outcome = await reconcile_organize_intent(repo, intent, enqueue=False)
    assert outcome is (IntentOutcome.CLEARED if mounted else IntentOutcome.KEPT)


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


@pytest.mark.asyncio(loop_scope="function")
async def test_empty_root_keeps_even_a_few_reported_rows(repo, root):
    """(fork, Q370) 库根为空时, 监控报告过的少量行也一行不删; 只有用户点名移除的照删."""
    lib, paths = await _library(repo, root, 2)
    for path in paths:
        shutil.rmtree(path.parent)
    rows = await repo.list_media_files(limit=None)
    verdict = await judge_missing(lib, rows, total=len(rows), basis=RemovalBasis.REPORTED)
    assert verdict.removable == [] and len(verdict.held_by[HoldReason.EMPTY_ROOT]) == 2
    verdict = await judge_missing(lib, rows, total=len(rows), basis=RemovalBasis.REQUESTED)
    assert len(verdict.removable) == 2
