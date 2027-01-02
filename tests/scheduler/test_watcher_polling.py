"""轮询监控在网络盘断开、部分读不到与恢复时的行为."""

import itertools
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from watchdog.events import DirDeletedEvent, FileCreatedEvent, FileMovedEvent
from watchdog.observers.api import EventEmitter

from amane.scheduler.watcher import FileWatcher, _Handler
from amane.scheduler.watcher_polling import TreeSnapshot, _WalkStoppedError, compare
from tests.flaky_share import DISCONNECT_ERRORS, FlakyShare
from tests.helpers import wait_for

_ROUNDS = 0.6
"""观察「没有发生」时等待的秒数: 轮询间隔 0.05 秒, 足够走完多轮."""


_sizes = itertools.count(100)
"""每个文件大小不同: 文件系统会把删掉的文件的编号马上给新文件用, 大小与时间都相同时无法与改名区分."""


def _touch(path: Path, size: int | None = None) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * (next(_sizes) if size is None else size))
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
    wait_for(lambda: share.down)  # 启动那一趟遍历确实撞上了断线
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
        # 同名换成别的内容. 原文件移到监视范围外, 不删: 删掉的文件编号可能马上给新文件用, 就成了同一个文件改了内容.
        (
            lambda r: ((r / "d0" / "ABC-000.mp4").rename(r.parent / "old.tmp"), _touch(r / "d0/ABC-000.mp4")),
            {"files_deleted": ["d0/ABC-000.mp4"], "files_created": ["d0/ABC-000.mp4"]},
        ),
        # 文件变成同名目录: 原文件移了进去, 或没了.
        (
            lambda r: (
                (r / "d0/ABC-000.mp4").rename(r / "t"),
                (r / "d0/ABC-000.mp4").mkdir(),
                (r / "t").rename(r / "d0/ABC-000.mp4/M.mp4"),
            ),
            {"files_moved": [("d0/ABC-000.mp4", "d0/ABC-000.mp4/M.mp4")]},
        ),
        (
            lambda r: ((r / "d0/ABC-000.mp4").unlink(), (r / "d0/ABC-000.mp4").mkdir()),
            {"files_deleted": ["d0/ABC-000.mp4"]},
        ),
        # 目录变成同名文件.
        (
            lambda r: (shutil.rmtree(r / "deep"), _touch(r / "deep")),
            {"dirs_deleted": ["deep"], "files_created": ["deep"]},
        ),
        (lambda r: None, {}),
    ],
)
def test_compare(root: Path, change, expected):
    for name in ("deep/a/b.mp4", "deep/c/d.mp4", "deep/x.mp4"):
        _touch(root / name)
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


@pytest.mark.parametrize(("size", "moved"), [(40, False), (2 * 1024 * 1024, True)])
def test_compare_same_id_and_size_with_other_time(root: Path, size: int, moved: bool):
    """编号相同、大小相同、时间不同: 小文件 (.strm) 是编号被新文件用了, 大文件是改名时顺手改了时间."""
    source, dest = root / "d0" / "ABC-000.mp4", root / "d1" / "N.mp4"
    _touch(source, size)
    old = TreeSnapshot(str(root), recursive=True)
    source.rename(dest)
    os.utime(dest, (1_000_000_000, 1_000_000_000))
    changes = compare(old, TreeSnapshot(str(root), recursive=True, previous=old))
    assert changes.files_moved == ([(str(source), str(dest))] if moved else [])
    assert changes.files_deleted == ([] if moved else [str(source)])
    assert changes.files_created == ([] if moved else [str(dest)])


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


def test_move_survives_removal_of_source_directory():
    """文件移走后原目录被删: 移动仍要生效."""
    handler = _Handler(library_id=1, root="/lib")
    handler.on_moved(FileMovedEvent("/lib/old/a.mp4", "/lib/new/a.mp4"))
    handler.on_deleted(DirDeletedEvent("/lib/old"))
    assert [src for src, _ in handler._pending_moves.values()] == ["/lib/old/a.mp4"]
    assert list(handler._pending_dir_deletes) == ["/lib/old"]


def test_relay_through_removed_directory_keeps_both_moves():
    """在一个目录里中转后移走, 中转目录随后被删: 两步移动都要生效, 不能把源路径记成删除."""
    handler = _Handler(library_id=1, root="/lib")
    handler.on_moved(FileMovedEvent("/lib/in/a.mp4", "/lib/tmp/a.mp4"))
    handler.on_moved(FileMovedEvent("/lib/tmp/a.mp4", "/lib/out/a.mp4"))
    handler.on_deleted(DirDeletedEvent("/lib/tmp"))
    assert [(src, dest) for dest, (src, _) in handler._pending_moves.items()] == [
        ("/lib/in/a.mp4", "/lib/tmp/a.mp4"),
        ("/lib/tmp/a.mp4", "/lib/out/a.mp4"),
    ]
    assert handler._pending_deletes == {}


def test_move_into_directory_removed_afterwards_reports_source():
    """移进去的目录随后被删: 源路径上的文件也没了."""
    handler = _Handler(library_id=1, root="/lib")
    handler.on_moved(FileMovedEvent("/lib/old/a.mp4", "/lib/new/a.mp4"))
    handler.on_deleted(DirDeletedEvent("/lib/new"))
    assert handler._pending_moves == {}
    assert list(handler._pending_deletes) == ["/lib/old/a.mp4"]


@pytest.mark.parametrize(
    "record",
    [
        lambda h: h.on_created(FileCreatedEvent("/lib/a.mp4")),
        lambda h: h.on_deleted(DirDeletedEvent("/lib/a.mp4")),
        lambda h: h.on_moved(FileMovedEvent("/lib/b.mp4", "/lib/a.mp4")),
        lambda h: h.on_moved(FileMovedEvent("/lib/a.mp4", "/lib/b.txt")),
    ],
)
def test_events_are_not_recorded_while_flushing(record):
    """事件在 observer 线程里记录, 到期的在另一个线程里取走: 取走期间记录的事件会丢, 须等取完."""
    handler = _Handler(library_id=1, root="/lib")

    def recorded() -> bool:
        return bool(
            handler._pending or handler._pending_moves or handler._pending_deletes or handler._pending_dir_deletes
        )

    with handler.lock:
        recorder = threading.Thread(target=record, args=(handler,))
        recorder.start()
        recorder.join(timeout=0.2)
        assert recorder.is_alive() and not recorded()
    recorder.join(timeout=10)
    assert recorded()


def test_flush_holds_handler_lock(monkeypatch):
    watcher = FileWatcher(on_file_found=lambda _path, _lib: None)
    handler = _Handler(library_id=1, root="/lib")
    watcher._handlers = [handler]
    held: list[bool] = []
    monkeypatch.setattr(handler, "get_ready_files", lambda *_: held.append(handler.lock.locked()) or [])
    watcher.check_debounced()
    assert held == [True]


@pytest.mark.skipif(sys.platform != "win32", reason="原生观察器在库根不可达时抛错, 只在 Windows 上有这条路径")
class TestNativeRevive:
    def _watcher(self, root: Path) -> FileWatcher:
        watcher = FileWatcher(on_file_found=lambda _p, _lib: None, observer_timeout=0.05)
        watcher.watch(str(root), library_id=1)
        return watcher

    def _assert_detects(self, watcher: FileWatcher, root: Path, index: int = 0) -> None:
        # 线程刚启动、还没开始读事件时写的文件不会上报, 因此反复写新文件 (只记新建, 重写同一个文件不算).
        def detected() -> bool:
            _touch(root / f"NEW-{time.monotonic_ns()}.mp4")
            return any(Path(path).is_relative_to(root) for path in watcher._handlers[index]._pending)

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
            # 重新挂上其中一个库 (保存了它的设置), 另一个照常收到事件.
            watcher.unwatch(1)
            watcher.watch(str(root), library_id=1)
            assert not watcher.has_dead_watches()
            for handler in watcher._handlers:
                handler._pending.clear()
            wait_for(both)
            watcher.unwatch(1)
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
        assert watcher._observer is not None
        emitter_class = type(next(iter(watcher._observer.emitters)))
        left = iter(range(fails))
        original = emitter_class.start

        def flaky(emitter: EventEmitter) -> None:
            if emitter.watch.path == str(root) and next(left, None) is not None:
                raise OSError(22, "share disconnected", str(root), 64)
            original(emitter)

        monkeypatch.setattr(emitter_class, "start", flaky)
        watcher.start()
        try:
            assert watcher.is_running
            assert watcher.has_dead_watches() is (fails == 2)
            watcher.revive()
            assert not watcher.has_dead_watches()
            self._assert_detects(watcher, other, index=1)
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
            self._assert_detects(watcher, other, index=1)
            (tmp_path / "aside").rename(root)
            watcher.revive()
            assert not watcher.has_dead_watches()
            self._assert_detects(watcher, root)
        finally:
            watcher.stop()
