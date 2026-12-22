"""轮询监控在网络盘断开、部分读不到与恢复时的行为."""

import os
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from amane.scheduler.watcher import FileWatcher
from amane.scheduler.watcher_polling import TreeSnapshot, _WalkStoppedError, compare
from tests.flaky_share import DISCONNECT_ERRORS, FlakyShare
from tests.helpers import wait_for

if sys.platform == "win32":
    from amane.scheduler.watcher_win import _HandleOwnerEmitter

_ROUNDS = 0.6
"""观察「没有发生」时等待的秒数: 轮询间隔 0.05 秒, 足够走完多轮."""


def _touch(path: Path, size: int = 8) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return str(path)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "share"
    for i in range(6):
        _touch(root / f"d{i}" / f"ABC-00{i}.mp4")
    return root


@pytest.fixture
def share(root: Path, monkeypatch: pytest.MonkeyPatch) -> FlakyShare:
    return FlakyShare(root, monkeypatch)


type Watch = Callable[[], FileWatcher]


@pytest.fixture
def watch(root: Path) -> Iterator[Watch]:
    watchers: list[FileWatcher] = []

    def start() -> FileWatcher:
        watcher = FileWatcher(on_file_found=lambda _p, _lib: None, use_polling=True, observer_timeout=0.05)
        watcher.watch(str(root), library_id=1)
        watcher.start()
        watchers.append(watcher)
        return watcher

    yield start
    for watcher in watchers:
        watcher.stop()


def _deleted(watcher: FileWatcher) -> set[str]:
    return set(watcher._handlers[0]._pending_dir_deletes)


def _created(watcher: FileWatcher) -> set[str]:
    return set(watcher._handlers[0]._pending)


@pytest.mark.parametrize("kind", sorted(DISCONNECT_ERRORS))
@pytest.mark.parametrize("drop_after", [0, 1, 7, 15])
def test_disconnect_reports_no_delete_and_resumes(root, share, watch, kind: str, drop_after: int):
    """遍历开始前或中途断线都不报删除; 恢复后新建与真正的删除照常发现."""
    share.kind = kind
    watcher = watch()
    share.drop_after(drop_after)
    wait_for(lambda: share.down)
    time.sleep(_ROUNDS)
    assert _deleted(watcher) == set()
    assert not watcher.has_dead_watches()

    # 断开期间的变化在恢复后补上.
    gone = str(root / "d1" / "ABC-001.mp4")
    share.reconnect()
    Path(gone).unlink()
    new = _touch(root / "d0" / "NEW-001.mp4")
    wait_for(lambda: _created(watcher) == {new} and _deleted(watcher) == {gone})


def test_start_while_disconnected_then_resumes(root, share, watch):
    """启动时库根不可达: 恢复后先建立基线, 已有文件不报成新文件."""
    share.disconnect()
    watcher = watch()
    time.sleep(0.2)
    share.reconnect()
    emitter = next(iter(watcher._observer.emitters))
    wait_for(lambda: emitter._baseline is not None)
    new = _touch(root / "NEW-001.mp4")
    wait_for(lambda: new in _created(watcher))
    assert _created(watcher) == {new}
    assert _deleted(watcher) == set()


def test_unreadable_subdirectory_keeps_previous_state(root, share, watch):
    """库根可达、只有一个子目录读不到: 该子树沿用上次的内容, 别处的删除照报."""
    watcher = watch()
    share.unreadable.add(str(root / "d0"))
    gone = root / "d1"
    shutil.rmtree(gone)
    wait_for(lambda: _deleted(watcher) == {str(gone)})
    time.sleep(_ROUNDS)
    assert _deleted(watcher) == {str(gone)}

    share.unreadable.clear()
    (root / "d0" / "ABC-000.mp4").unlink()
    wait_for(lambda: str(root / "d0" / "ABC-000.mp4") in _deleted(watcher))


def test_root_replaced_by_empty_directory_is_offline(root, tmp_path, watch):
    """挂载掉了只剩空挂载点: 不报删除; 挂回来后继续."""
    watcher = watch()
    aside = tmp_path / "aside"
    # Windows 上遍历持有目录句柄的瞬间不能改名, 重试到成功.
    wait_for(lambda: root.rename(aside), ignore=(PermissionError,))
    root.mkdir()
    time.sleep(_ROUNDS)
    assert _deleted(watcher) == set()
    root.rmdir()
    wait_for(lambda: aside.rename(root), ignore=(PermissionError,))
    new = _touch(root / "NEW-001.mp4")
    wait_for(lambda: _created(watcher) == {new})
    assert _deleted(watcher) == set()


def test_mount_appearing_over_empty_root_only_sets_baseline(tmp_path, watch, root):
    """从空挂载点开始监控, 之后才挂载: 已有内容不报成新文件."""
    aside = tmp_path / "aside"
    root.rename(aside)
    root.mkdir()
    watcher = watch()
    wait_for(lambda: root.rmdir() is None, ignore=(OSError,))
    wait_for(lambda: aside.rename(root), ignore=(OSError,))
    emitter = next(iter(watcher._observer.emitters))
    wait_for(lambda: len(emitter._baseline.entries) > 1)
    time.sleep(_ROUNDS)
    assert _created(watcher) == set()


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda r: (r / "d0" / "ABC-000.mp4").unlink(), {"files_deleted": ["d0/ABC-000.mp4"]}),
        # 只报最外层目录, 子孙不逐个报.
        (lambda r: shutil.rmtree(r / "deep"), {"dirs_deleted": ["deep"]}),
        (lambda r: _touch(r / "d0" / "N.mp4"), {"files_created": ["d0/N.mp4"]}),
        (
            lambda r: (r / "d0" / "ABC-000.mp4").rename(r / "d1" / "M.mp4"),
            {"files_moved": [("d0/ABC-000.mp4", "d1/M.mp4")]},
        ),
        # 移出后删掉原目录: 不报目录删除, 否则比移动先生效, 按前缀删掉移出文件的行.
        (
            lambda r: ((r / "d0" / "ABC-000.mp4").rename(r / "d1" / "M.mp4"), (r / "d0").rmdir()),
            {"files_moved": [("d0/ABC-000.mp4", "d1/M.mp4")]},
        ),
        # 目录改名, 改名后又删了其中一部分: 删掉的逐个报, 整个没了的子目录仍按目录报.
        (
            lambda r: (
                (r / "deep").rename(r / "moved"),
                shutil.rmtree(r / "moved" / "c"),
                (r / "moved/x.mp4").unlink(),
            ),
            {
                "files_deleted": ["deep/x.mp4"],
                "dirs_deleted": ["deep/c"],
                "files_moved": [("deep/a/b.mp4", "moved/a/b.mp4")],
            },
        ),
        # 移过去盖掉已有文件.
        (
            lambda r: (r / "d0" / "ABC-000.mp4").replace(r / "d1" / "ABC-001.mp4"),
            {"files_deleted": ["d1/ABC-001.mp4"], "files_moved": [("d0/ABC-000.mp4", "d1/ABC-001.mp4")]},
        ),
        # 接力改名: 腾出位置的先报.
        (
            lambda r: (
                (r / "d1" / "ABC-001.mp4").rename(r / "d1" / "N.mp4"),
                (r / "d0" / "ABC-000.mp4").rename(r / "d1" / "ABC-001.mp4"),
            ),
            {"files_moved": [("d1/ABC-001.mp4", "d1/N.mp4"), ("d0/ABC-000.mp4", "d1/ABC-001.mp4")]},
        ),
        # 同名换成别的内容.
        (
            lambda r: ((r / "d0" / "ABC-000.mp4").unlink(), _touch(r / "keep.tmp"), _touch(r / "d0/ABC-000.mp4", 99)),
            {"files_deleted": ["d0/ABC-000.mp4"], "files_created": ["d0/ABC-000.mp4", "keep.tmp"]},
        ),
        (lambda r: None, {}),
    ],
)
def test_compare(root: Path, change, expected):
    # 大小各不相同: 只有编号与大小都对得上才算移动.
    for i, name in enumerate(("deep/a/b.mp4", "deep/c/d.mp4", "deep/x.mp4", "d1/ABC-001.mp4"), start=20):
        _touch(root / name, i)
    old = TreeSnapshot(str(root), recursive=True)
    change(root)
    changes = compare(old, TreeSnapshot(str(root), recursive=True, previous=old))

    def rel(value: str | tuple[str, str]) -> str | tuple[str, ...]:
        if isinstance(value, tuple):
            return tuple(Path(v).relative_to(root).as_posix() for v in value)
        return Path(value).relative_to(root).as_posix()

    actual = {
        name: sorted(rel(item) for item in getattr(changes, name))
        for name in ("files_deleted", "dirs_deleted", "files_created")
    }
    actual["files_moved"] = [rel(item) for item in changes.files_moved]
    assert {name: items for name, items in actual.items() if items} == expected


def test_compare_ignores_changed_file_ids(root: Path):
    """NAS 重启后共享的设备号 / 文件编号整体改变: 路径、大小、时间都没变, 不算变化."""
    old = TreeSnapshot(str(root), recursive=True)
    new = TreeSnapshot(str(root), recursive=True)
    new.entries = {
        path: os.stat_result((st.st_mode, st.st_ino + 7, st.st_dev + 1, *st[3:])) for path, st in new.entries.items()
    }
    assert compare(old, new) == compare(old, old)


def test_compare_treats_swapped_files_as_replaced(root: Path):
    """两个文件互换名字排不出先后, 不报移动."""
    a, b, aside = root / "d0" / "ABC-000.mp4", root / "d1" / "ABC-001.mp4", root / "t"
    b.write_bytes(b"y" * 30)
    old = TreeSnapshot(str(root), recursive=True)
    a.rename(aside)
    b.rename(a)
    aside.rename(b)
    changes = compare(old, TreeSnapshot(str(root), recursive=True, previous=old))
    assert changes.files_moved == []
    assert sorted(changes.files_deleted) == sorted(changes.files_created) == sorted([str(a), str(b)])


def test_compare_pairs_one_source_per_destination(root: Path):
    """两个硬链接一起消失、留下一个新名字: 只有一个算移动, 另一个报删除."""
    first, second = root / "d0" / "ABC-000.mp4", root / "d1" / "LINK.mp4"
    os.link(first, second)
    old = TreeSnapshot(str(root), recursive=True)
    first.rename(root / "d2" / "N.mp4")
    second.unlink()
    changes = compare(old, TreeSnapshot(str(root), recursive=True, previous=old))
    [(src, dest)] = changes.files_moved
    assert dest == str(root / "d2" / "N.mp4")
    assert {src, *changes.files_deleted} == {str(first), str(second)}


def test_stop_interrupts_walk_inside_flat_directory(tmp_path: Path):
    """平铺目录里有很多文件时, 停止不必等这一层走完."""
    for i in range(50):
        _touch(tmp_path / f"{i}.mp4")
    checks = iter([False] * 5)
    with pytest.raises(_WalkStoppedError):
        TreeSnapshot(str(tmp_path), recursive=True, stopped=lambda: next(checks, True))


def test_non_recursive_snapshot(root: Path):
    _touch(root / "top.mp4")
    snapshot = TreeSnapshot(str(root), recursive=False)
    assert str(root / "top.mp4") in snapshot.entries
    assert str(root / "d0" / "ABC-000.mp4") not in snapshot.entries


@pytest.mark.skipif(sys.platform != "win32", reason="原生观察器在库根不可达时抛错, 只在 Windows 上有这条路径")
class TestNativeRevive:
    def _watcher(self, root: Path) -> FileWatcher:
        watcher = FileWatcher(on_file_found=lambda _p, _lib: None, observer_timeout=0.05)
        watcher.watch(str(root), library_id=1)
        return watcher

    def _assert_detects(self, watcher: FileWatcher, root: Path) -> None:
        # 线程刚启动、还没开始读事件时写的文件不会上报, 因此反复写.
        def detected() -> bool:
            _touch(root / f"NEW-{time.monotonic_ns()}.mp4")
            return bool(_created(watcher))

        wait_for(detected)

    def test_root_unreachable_at_watch(self, root, share):
        share.disconnect()
        watcher = self._watcher(root)
        watcher.start()
        try:
            assert watcher.has_dead_watches()
            watcher.revive()
            assert watcher.has_dead_watches()
            share.reconnect()
            watcher.revive()
            assert not watcher.has_dead_watches()
            self._assert_detects(watcher, root)
        finally:
            watcher.stop()

    def test_emitter_died(self, root):
        watcher = self._watcher(root)
        watcher.start()
        try:
            assert watcher._observer is not None
            emitter = next(iter(watcher._observer.emitters))
            emitter.stop()
            emitter.join(timeout=5)
            assert watcher.has_dead_watches()
            watcher.revive()
            assert not watcher.has_dead_watches()
            self._assert_detects(watcher, root)
        finally:
            watcher.stop()

    def test_two_libraries_on_same_folder_are_both_restored(self, root):
        watcher = self._watcher(root)
        watcher.watch(str(root), library_id=2)
        watcher.start()
        try:
            assert watcher._observer is not None
            emitter = next(iter(watcher._observer.emitters))
            emitter.stop()
            emitter.join(timeout=5)
            watcher.revive()
            assert not watcher.has_dead_watches()

            def both() -> bool:
                _touch(root / f"NEW-{time.monotonic_ns()}.mp4")
                return all(handler._pending for handler in watcher._handlers)

            wait_for(both)
            # 其中一个库取消监控时共用的 watch 一起没了, 另一个随后恢复.
            watcher.unwatch(1)
            assert watcher.has_dead_watches()
            watcher.revive()
            assert not watcher.has_dead_watches()
            self._assert_detects(watcher, root)
        finally:
            watcher.stop()

    @pytest.mark.parametrize("fails", [1, 2])
    def test_blip_while_starting_does_not_abandon_other_libraries(self, root, tmp_path, monkeypatch, fails: int):
        """启动的瞬间断开、随即恢复: 不放弃监控, 没挂上的稍后补上."""
        other = tmp_path / "other"
        other.mkdir()
        watcher = self._watcher(root)
        watcher.watch(str(other), library_id=2)
        left = iter(range(fails))
        original = _HandleOwnerEmitter.start

        def flaky(emitter: _HandleOwnerEmitter) -> None:
            if emitter.watch.path == str(root) and next(left, None) is not None:
                raise OSError(22, "share disconnected", str(root), 64)
            original(emitter)

        monkeypatch.setattr(_HandleOwnerEmitter, "start", flaky)
        watcher.start()
        try:
            assert watcher.is_running
            assert watcher.has_dead_watches() is (fails == 2)
            watcher.revive()
            assert not watcher.has_dead_watches()
            new = _touch(other / "NEW-002.mp4")
            wait_for(lambda: new in watcher._handlers[1]._pending)
            self._assert_detects(watcher, root)
        finally:
            watcher.stop()

    def test_root_vanishes_between_watch_and_start(self, root, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        watcher = self._watcher(root)
        watcher.watch(str(other), library_id=2)
        root.rename(tmp_path / "aside")
        watcher.start()
        try:
            assert watcher.has_dead_watches()
            new = _touch(other / "NEW-002.mp4")
            wait_for(lambda: new in watcher._handlers[1]._pending)
            (tmp_path / "aside").rename(root)
            watcher.revive()
            assert not watcher.has_dead_watches()
            self._assert_detects(watcher, root)
        finally:
            watcher.stop()
