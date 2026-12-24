"""(fork) 轮询监控: 读不到的内容不当成已删除, 库根恢复后自动继续.

watchdog 的 ``PollingEmitter`` 遍历时略过查询失败的条目, 并把列不出来的目录当成空目录, 网络盘在遍历中途断开就得到残缺快照,
与上次比较后发出大量删除事件; 库根读不开时它发出库根删除事件并停止, 恢复后不再监控.

本模块只发 ``watcher._Handler`` 消费的事件: 文件的创建 / 删除 / 移动与最外层目录的删除.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from functools import partial
from stat import S_ISDIR
from typing import TYPE_CHECKING

import structlog
from watchdog.events import DirDeletedEvent, FileCreatedEvent, FileDeletedEvent, FileMovedEvent
from watchdog.observers.api import DEFAULT_EMITTER_TIMEOUT, DEFAULT_OBSERVER_TIMEOUT, BaseObserver
from watchdog.observers.polling import PollingEmitter, PollingObserver

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from watchdog.events import FileSystemEvent
    from watchdog.observers.api import EventQueue, ObservedWatch

logger = structlog.get_logger()

_ROOT_PROBE_SECONDS = 1.0
"""遍历中有条目读不到时核对库根的最短间隔: 断网后每次查询都可能等到超时, 须尽早放弃这一趟; 大量失效链接又不能逐个核对."""
_MTIME_TOLERANCE_SECONDS = 2.0
_DISTINCTIVE_SIZE = 1024 * 1024
"""不小于这么大的两个不同文件不会恰好一样大; ``.strm`` 之类几十字节的会."""


class _WalkStoppedError(Exception):
    """遍历期间 emitter 被要求停止."""


class TreeSnapshot:
    """一趟遍历的结果. 读不到的路径沿用 ``previous`` 里的内容 (连同子树), 记入 ``kept``.

    库根本身读不到时抛 ``OSError``: 这一趟作废, 不产生快照.
    """

    def __init__(
        self,
        root: str,
        *,
        recursive: bool,
        previous: TreeSnapshot | None = None,
        stopped: Callable[[], bool] = lambda: False,
    ) -> None:
        self.root = root
        self.kept: list[str] = []
        self._recursive = recursive
        self._previous = previous
        self._previous_children: dict[str, list[str]] | None = None
        self._stopped = stopped
        self._root_probed_at = time.monotonic()
        self.entries: dict[str, os.stat_result] = {root: os.stat(root)}  # noqa: PTH116
        self.entries.update(self._walk(root))
        if self.kept:
            # 最后几次失败可能就是断线: 库根此刻不可读则整趟作废.
            _list_dir(root)
        self._previous = None
        self._previous_children = None

    def identity(self, path: str) -> tuple[int, int]:
        st = self.entries[path]
        return st.st_ino, st.st_dev

    def is_dir(self, path: str) -> bool:
        return S_ISDIR(self.entries[path].st_mode)

    def _walk(self, directory: str) -> Iterator[tuple[str, os.stat_result]]:
        try:
            paths = _list_dir(directory)
        except OSError:
            if directory == self.root:
                raise
            self._keep(directory)
            yield from self._previous_below(directory)
            return
        subdirs: list[str] = []
        for path in paths:
            # 平铺目录可以有上万个文件, 只在进目录时检查会让停止等上几十秒.
            if self._stopped():
                raise _WalkStoppedError
            try:
                st = os.stat(path)  # noqa: PTH116
            except OSError:
                self._keep(path)
                if self._previous is not None and path in self._previous.entries:
                    yield path, self._previous.entries[path]
                    yield from self._previous_below(path)
                continue
            yield path, st
            if S_ISDIR(st.st_mode):
                subdirs.append(path)
        if self._recursive:
            for subdir in subdirs:
                yield from self._walk(subdir)

    def _keep(self, path: str) -> None:
        self.kept.append(path)
        now = time.monotonic()
        if now - self._root_probed_at >= _ROOT_PROBE_SECONDS:
            _list_dir(self.root)
            self._root_probed_at = time.monotonic()

    def _previous_below(self, directory: str) -> Iterator[tuple[str, os.stat_result]]:
        if self._previous is None:
            return
        if self._previous_children is None:
            self._previous_children = defaultdict(list)
            for path in self._previous.entries:
                if path != self.root:
                    self._previous_children[os.path.dirname(path)].append(path)  # noqa: PTH120
        pending = list(self._previous_children.get(directory, ()))
        while pending:
            path = pending.pop()
            yield path, self._previous.entries[path]
            pending.extend(self._previous_children.get(path, ()))


def _list_dir(directory: str) -> list[str]:
    with os.scandir(directory) as entries:
        return [os.path.join(directory, entry.name) for entry in entries]  # noqa: PTH118


@dataclass(frozen=True, slots=True)
class TreeChanges:
    files_deleted: list[str] = field(default_factory=list)
    dirs_deleted: list[str] = field(default_factory=list)
    files_created: list[str] = field(default_factory=list)
    files_moved: list[tuple[str, str]] = field(default_factory=list)


def compare(old: TreeSnapshot, new: TreeSnapshot) -> TreeChanges:
    """两次快照的差异.

    同一路径的文件编号变了但大小与修改时间没变, 不算变化: NAS 重启后共享的设备号与文件编号可能整体改变.
    目录整个消失只报最外层, 子孙由消费方按前缀处理. 有文件移到别处的目录 (改名、移走) 不能这样报: 移动逐个生效,
    比前缀删除慢, 还没改好路径的行会被当成删除. 对它只逐个报没有配上移动的内容.
    """
    common = old.entries.keys() & new.entries.keys()
    # 同一名字由文件变成目录 (或反过来): 原来的没了, 现在的是新出现的.
    turned = {path for path in common if old.is_dir(path) != new.is_dir(path)}
    vanished = (old.entries.keys() - new.entries.keys()) | turned
    appeared = {path for path in (new.entries.keys() - old.entries.keys()) | turned if not new.is_dir(path)}
    replaced = {path for path in common - turned if _replaced(path, old, new)}

    vanished_dirs = {path for path in vanished if old.is_dir(path)}
    arrived = {new.identity(path): path for path in appeared | replaced}
    moved: dict[str, str] = {}
    for path in [*(vanished - vanished_dirs), *replaced]:
        # 部分网络文件系统不提供文件编号 (恒为 0), 不能据此配对. 一个目标只配一个来源 (同时消失的几个硬链接编号相同).
        dest = arrived.pop(old.identity(path), None) if old.entries[path].st_ino else None
        if dest is not None and _same_file(old.entries[path], new.entries[dest]):
            moved[path] = dest
    moved = _vacated_first(moved)

    gone_whole = vanished_dirs - _dirs_above(moved, vanished_dirs)
    created = (appeared | replaced) - set(moved.values())
    return TreeChanges(
        files_deleted=[
            path
            for path in (vanished - vanished_dirs) | replaced
            if path not in moved and os.path.dirname(path) not in gone_whole  # noqa: PTH120
        ],
        dirs_deleted=[path for path in gone_whole if os.path.dirname(path) not in gone_whole],  # noqa: PTH120
        files_created=list(created),
        files_moved=list(moved.items()),
    )


def _vacated_first(moved: dict[str, str]) -> dict[str, str]:
    """排好移动的先后: B 移到 C、A 又移到 B 时先报 B, 否则 A 会顶掉 B 的登记. 互换 (成环) 排不出先后, 不算移动."""
    source_of = {dest: src for src, dest in moved.items()}
    ordered: dict[str, str] = {}
    for last in [src for src, dest in moved.items() if dest not in moved]:
        src: str | None = last
        while src is not None:
            ordered[src] = moved[src]
            src = source_of.get(src)
    return ordered


def _dirs_above(paths: Iterable[str], dirs: set[str]) -> set[str]:
    """``dirs`` 里含有 ``paths`` 任一项的目录."""
    found: set[str] = set()
    for path in paths:
        parent = os.path.dirname(path)  # noqa: PTH120
        while parent in dirs and parent not in found:
            found.add(parent)
            parent = os.path.dirname(parent)  # noqa: PTH120
    return found


def _same_file(before: os.stat_result, after: os.stat_result) -> bool:
    """编号相同的两份是不是同一个文件: 删掉的文件的编号会马上给新文件用. 大文件的大小已足够区分, 不看修改时间 (改名的工具可能顺手改它)."""
    if before.st_size != after.st_size:
        return False
    return before.st_size >= _DISTINCTIVE_SIZE or not _mtime_differs(before, after)


def _mtime_differs(before: os.stat_result, after: os.stat_result) -> bool:
    return abs(before.st_mtime - after.st_mtime) > _MTIME_TOLERANCE_SECONDS


def _replaced(path: str, old: TreeSnapshot, new: TreeSnapshot) -> bool:
    before, after = old.entries[path], new.entries[path]
    if old.identity(path) == new.identity(path) or S_ISDIR(before.st_mode):
        return False
    return before.st_size != after.st_size or _mtime_differs(before, after)


class GuardedPollingEmitter(PollingEmitter):
    def __init__(
        self,
        event_queue: EventQueue,
        watch: ObservedWatch,
        *,
        timeout: float = DEFAULT_EMITTER_TIMEOUT,
        event_filter: list[type[FileSystemEvent]] | None = None,
        on_snapshot: Callable[[str, TreeSnapshot], None] | None = None,
    ) -> None:
        super().__init__(event_queue, watch, timeout=timeout, event_filter=event_filter)
        self._on_snapshot = on_snapshot  # 启动补登记与监视共用这一趟遍历 (catch_up.py)
        self._baseline: TreeSnapshot | None = None
        self._offline_since: float | None = None
        self._kept: frozenset[str] = frozenset()

    def on_thread_start(self) -> None:
        # 首次遍历只建立基线. 库根此时不可达也照常启动, 之后每轮重试.
        self._poll()

    def queue_events(self, timeout: float) -> None:
        if self.stopped_event.wait(timeout):
            return
        self._poll()

    def _poll(self) -> None:
        root = os.fspath(self.watch.path)
        try:
            snapshot = TreeSnapshot(
                root,
                recursive=self.watch.is_recursive,
                previous=self._baseline,
                stopped=self.stopped_event.is_set,
            )
        except _WalkStoppedError:
            return
        except OSError as exc:
            self._pause(root, str(exc))
            return
        if self._mount_lost(snapshot):
            self._pause(root, "replaced by an empty directory")
            return
        self._resume(root)
        self._note_kept(root, snapshot)
        if self._on_snapshot is not None:
            self._on_snapshot(root, snapshot)
        old, self._baseline = self._baseline, snapshot
        if old is None or self._mounted(old, snapshot):
            return
        changes = compare(old, snapshot)
        # 删除先于创建与移动: 消费方按前缀丢弃待处理事件, 反过来会把同一批里刚报的一并丢掉.
        for path in changes.files_deleted:
            self.queue_event(FileDeletedEvent(path))
        for path in changes.dirs_deleted:
            self.queue_event(DirDeletedEvent(path))
        for path in changes.files_created:
            self.queue_event(FileCreatedEvent(path))
        for src, dest in changes.files_moved:
            self.queue_event(FileMovedEvent(src, dest))

    def _mount_lost(self, snapshot: TreeSnapshot) -> bool:
        """有内容的库根变成另一个空目录: 挂载掉了, 露出的是挂载点."""
        old = self._baseline
        return (
            old is not None
            and len(old.entries) > 1
            and len(snapshot.entries) == 1
            and old.identity(old.root) != snapshot.identity(snapshot.root)
        )

    @staticmethod
    def _mounted(old: TreeSnapshot, snapshot: TreeSnapshot) -> bool:
        """监控从空挂载点开始, 之后才挂载: 与首次遍历同样只建立基线, 不把整库报成新文件."""
        return len(old.entries) == 1 and old.identity(old.root) != snapshot.identity(snapshot.root)

    def _pause(self, root: str, error: str) -> None:
        if self._offline_since is None:
            self._offline_since = time.monotonic()
            logger.warning("library root unreadable, watch paused", path=root, error=error)

    def _resume(self, root: str) -> None:
        if self._offline_since is not None:
            offline = round(time.monotonic() - self._offline_since, 1)
            self._offline_since = None
            logger.info(
                "library root readable again, watch resumed",
                path=root,
                offline_seconds=offline,
                had_baseline=self._baseline is not None,
            )

    def _note_kept(self, root: str, snapshot: TreeSnapshot) -> None:
        kept = frozenset(snapshot.kept)
        if kept and kept != self._kept:
            logger.warning(
                "watch could not read some paths, previous state kept",
                path=root,
                count=len(kept),
                sample=sorted(kept)[:3],
            )
        self._kept = kept


class GuardedPollingObserver(PollingObserver):
    def __init__(
        self,
        *,
        timeout: float = DEFAULT_OBSERVER_TIMEOUT,
        on_snapshot: Callable[[str, TreeSnapshot], None] | None = None,
    ) -> None:
        emitter = partial(GuardedPollingEmitter, on_snapshot=on_snapshot)
        BaseObserver.__init__(self, emitter, timeout=timeout)  # pyright: ignore[reportArgumentType]  # ty: ignore[invalid-argument-type]
