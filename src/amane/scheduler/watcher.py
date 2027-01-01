import contextlib
import errno
import os
import sys
import threading
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import TYPE_CHECKING

import structlog
from watchdog.events import FileSystemEventHandler

from .. import failures  # (fork)
from ..library import MEDIA_EXTENSIONS, LibraryFileKind, LibraryScan
from ..library.presence import RootState, probe_root
from ..library.rules import is_in_reserved_dir
from ..utils.path import path_is_under, path_key
from .catch_up import Listing
from .watcher_polling import GuardedPollingObserver

if sys.platform == "win32":
    from .watcher_win import WindowsObserver as _NativeObserver
else:
    from watchdog.observers import Observer as _NativeObserver

if TYPE_CHECKING:
    from collections.abc import Callable

    from watchdog.observers.api import BaseObserver, ObservedWatch

    from ..config.manager import WatcherConfig
    from .watcher_polling import TreeSnapshot

logger = structlog.get_logger()

_DEFAULT_DEBOUNCE_SECONDS = 3.0
_DEFAULT_OBSERVER_TIMEOUT = 1.0  # 与 watchdog Observer/PollingObserver 构造默认一致

# 测试中引用此名称, 保留常量别名.
DEBOUNCE_SECONDS = _DEFAULT_DEBOUNCE_SECONDS


class _Handler(FileSystemEventHandler):
    """每个 handler 对应一个 library_id, 事件自带归属, 无需按路径前缀反推."""

    def __init__(
        self,
        library_id: int,
        root: str,
        scan: LibraryScan | None = None,
        debounce_seconds: float = _DEFAULT_DEBOUNCE_SECONDS,
    ):
        super().__init__()
        self.library_id = library_id
        # (fork) 事件在 observer 线程里记录, 到期的在事件循环里取走; 判断文件类型要读盘, 不得在锁内做.
        self.lock = threading.Lock()
        self._root_key = path_key(root)
        self._scan = scan if scan is not None else LibraryScan()
        self._debounce_seconds = debounce_seconds
        self._pending: dict[str, float] = {}
        self._pending_deletes: dict[str, float] = {}
        self._pending_dir_deletes: dict[str, float] = {}
        # (fork) _pending_dir_deletes 各路径的比较键 → 原路径. 一次可能有上千个目录消失, 逐条两两比较要数分钟.
        self._dir_delete_keys: dict[str, str] = {}
        self._pending_moves: dict[str, tuple[str, float]] = {}  # dest -> (src, timestamp)

    @property
    def scan(self) -> LibraryScan:
        return self._scan

    def on_created(self, event):
        if not event.is_directory:
            self._handle(str(event.src_path))

    def on_deleted(self, event):
        # 库根自身的删除事件不代表库内文件被移除: watchdog 在读取目录失败或停止过程中会合成一条
        # 路径为监控根的删除事件, 按前缀会删除整库索引; 整库清理走 REFRESH 的 remove 模式.
        if path_key(str(event.src_path)) == self._root_key:
            return
        # 前缀含路径自身: 文件删除只命中这一条; 目录删除命中子树.
        # Windows 删除通知不区分文件与目录, 一律按前缀处理.
        self._record_prefix_delete(str(event.src_path))

    def on_moved(self, event):
        if not event.is_directory:
            src_str = str(event.src_path)
            dest_str = str(event.dest_path)
            dest = Path(dest_str)

            to_media = self._matches(dest)
            from_media = to_media or self._matches(Path(src_str))
            with self.lock:
                # 源路径上的创建/删除待处理一律丢弃
                self._pending.pop(src_str, None)
                self._pending_deletes.pop(src_str, None)
                if to_media:
                    # 目标匹配: 记录为移动. 先移除再写入: 处理按先后顺序进行, 覆盖原键会留在旧位置.
                    self._pending_moves.pop(dest_str, None)
                    self._pending_moves[dest_str] = (src_str, time.time())
                elif from_media:
                    # 目标不匹配: 源若为媒体则记录为删除
                    self._pending_deletes[src_str] = time.time()

    def _record_prefix_delete(self, dir_str: str) -> None:
        """按路径前缀清未提交事件; 防抖后由服务端按索引前缀删除."""
        if is_in_reserved_dir(Path(dir_str)):
            return
        # 已有更外层路径待删除时不必再记; 同一路径则刷新时间戳.
        key = path_key(dir_str)
        with self.lock:
            covered = any(str(parent) in self._dir_delete_keys for parent in PurePath(key).parents)
            self._drop_pending_under(dir_str)
            if covered:
                return
            self._pending_dir_deletes[dir_str] = time.time()
            self._dir_delete_keys[key] = dir_str

    def _drop_pending_under(self, root: str) -> None:
        self._pending = {path: ts for path, ts in self._pending.items() if not path_is_under(path, root)}
        self._pending_deletes = {
            path: ts for path, ts in self._pending_deletes.items() if not path_is_under(path, root)
        }
        # (fork) 移到别处之后原目录被删: 移动仍要生效, 在其中中转过的也是. 移进来之后目标被删: 源路径上的文件也没了, 改记为删除.
        moves, self._pending_moves = self._pending_moves, {}
        relayed = {src for src, _ in moves.values()}
        for dest, (src, ts) in moves.items():
            if dest in relayed or not path_is_under(dest, root):
                self._pending_moves[dest] = (src, ts)
            elif not path_is_under(src, root):
                self._pending_deletes[src] = ts
        root_key = path_key(root)
        prefix = root_key.rstrip(os.sep) + os.sep
        for key in [k for k in self._dir_delete_keys if k == root_key or k.startswith(prefix)]:
            self._pending_dir_deletes.pop(self._dir_delete_keys.pop(key), None)

    def _handle(self, path_str: str) -> None:
        path = Path(path_str)
        if self._matches(path):
            with self.lock:
                self._pending[path_str] = time.time()

    def _matches(self, path: Path) -> bool:
        return self._scan.classify(path) is LibraryFileKind.MEDIA

    def get_ready_files(self, also_names: Collection[str] = ()) -> list[Path]:
        """``also_names`` (fork, Q506): 这一轮有同名文件报了删除, 没过防抖窗口的同名新文件也一起交出 —— 移动的「删」与「建」
        要在同一轮处理, 否则核对删除可能赶在认出移动之前删掉原来的行."""
        now = time.time()
        ready = []
        remaining = {}
        for path_str, timestamp in self._pending.items():
            if now - timestamp >= self._debounce_seconds or (
                also_names and Path(path_str).name.casefold() in also_names
            ):
                ready.append(Path(path_str))
            else:
                remaining[path_str] = timestamp
        self._pending = remaining
        return ready

    def get_ready_deletes(self) -> list[Path]:
        now = time.time()
        ready = []
        remaining = {}
        for path_str, timestamp in self._pending_deletes.items():
            if now - timestamp >= self._debounce_seconds:
                ready.append(Path(path_str))
            else:
                remaining[path_str] = timestamp
        self._pending_deletes = remaining
        return ready

    def get_ready_dir_deletes(self) -> list[Path]:
        now = time.time()
        ready = []
        remaining = {}
        for path_str, timestamp in self._pending_dir_deletes.items():
            if now - timestamp >= self._debounce_seconds:
                ready.append(Path(path_str))
            else:
                remaining[path_str] = timestamp
        self._pending_dir_deletes = remaining
        self._dir_delete_keys = {key: raw for key, raw in self._dir_delete_keys.items() if raw in remaining}
        return ready

    def get_ready_moves(self) -> list[tuple[Path, Path]]:
        now = time.time()
        ready = []
        remaining = {}
        for dest_str, (src_str, timestamp) in self._pending_moves.items():
            if now - timestamp >= self._debounce_seconds:
                ready.append((Path(src_str), Path(dest_str)))
            else:
                remaining[dest_str] = (src_str, timestamp)
        self._pending_moves = remaining
        return ready


def watcher_observer_timeout(cfg: WatcherConfig) -> float:
    """(fork) 观察器的 timeout: 轮询模式下就是轮询间隔 (``poll_interval_seconds``); 原生观察器的 timeout 是事件队列等待, 保持默认."""
    return cfg.poll_interval_seconds if cfg.use_polling else _DEFAULT_OBSERVER_TIMEOUT


@dataclass(slots=True)
class _WatchSpec:
    """(fork) 一条监控的登记参数, 失效后据此重新挂上."""

    handler: _Handler
    path: str
    recursive: bool
    watch: ObservedWatch | None = None
    """None 表示当前没有挂上 (库根不可达)."""
    deferred: bool = False
    """上次没挂上, 已写过日志."""


def _is_watch_limit(exc: OSError) -> bool:
    """inotify 的 watch / 实例数耗尽: 配置问题, 重试没有用, 须报给用户."""
    return exc.errno in (errno.ENOSPC, errno.EMFILE) or "inotify" in str(exc).lower()


class FileWatcher:
    """媒体目录监控, 带防抖. 回调额外接收 library_id.

    use_polling=False 使用原生 OS 事件: Linux inotify 不支持 NFS/CIFS 等网络挂载.
    use_polling=True 适用于 NAS/NFS、Docker Desktop for macOS (VirtioFS inotify
    不可靠)、WSL2, 以及 inotify watch 数量超限.
    """

    def __init__(
        self,
        on_file_found: Callable[[Path, int], None],
        on_file_deleted: Callable[[Path, int], None] | None = None,
        on_dir_deleted: Callable[[Path, int], None] | None = None,
        on_file_moved: Callable[[Path, Path, int], None] | None = None,
        use_polling: bool = False,
        media_extensions: list[str] | None = None,
        debounce_seconds: float = _DEFAULT_DEBOUNCE_SECONDS,
        observer_timeout: float = _DEFAULT_OBSERVER_TIMEOUT,
        on_listing: Callable[[int, str, Listing, LibraryScan], None] | None = None,
    ):
        self._on_listing = on_listing  # (fork) 轮询模式每趟遍历完回报, 见 catch_up.py
        self._on_file_found = on_file_found
        self._on_file_deleted = on_file_deleted
        self._on_dir_deleted = on_dir_deleted
        self._on_file_moved = on_file_moved
        self._use_polling = use_polling
        self._media_extensions = frozenset(media_extensions) if media_extensions else MEDIA_EXTENSIONS
        self._debounce_seconds = debounce_seconds
        self._observer_timeout = observer_timeout
        self._observer: BaseObserver | None = None
        self._handlers: list[_Handler] = []
        self._watching: list[tuple[str, bool, list[str] | None]] = []
        # (fork) 一个库可有多个文件夹, 每个文件夹一条监控.
        self._watches: dict[int, list[_WatchSpec]] = {}

    @property
    def is_running(self) -> bool:
        return self._observer is not None and self._observer.is_alive()

    def watch(
        self,
        path: str,
        library_id: int,
        recursive: bool = True,
        patterns: list[str] | None = None,
        skip_patterns: Sequence[str | None] | None = None,
        min_file_size: int = 0,
    ) -> None:
        """登记监控目录.

        skip_patterns 命中则不登记; `.amane_trash` 内路径恒忽略.
        min_file_size 只对 media_extensions 判定, `.strm` 指针不参与.
        """
        handler = _Handler(
            library_id,
            path,
            scan=LibraryScan(
                patterns=patterns,
                blacklist_patterns=[p for p in skip_patterns if p] if skip_patterns else None,
                min_file_size=min_file_size,
                media_extensions=self._media_extensions,
            ),
            debounce_seconds=self._debounce_seconds,
        )
        self._handlers.append(handler)
        self._watching.append((path, recursive, patterns))
        if self._observer is None:
            self._observer = self._new_observer()
        spec = _WatchSpec(handler, path, recursive)
        self._watches.setdefault(library_id, []).append(spec)
        self._schedule(spec)

    def _new_observer(self) -> BaseObserver:
        if self._use_polling:
            return GuardedPollingObserver(timeout=self._observer_timeout, on_snapshot=self._report_listing)
        return _NativeObserver(timeout=self._observer_timeout)

    def _report_listing(self, root: str, snapshot: TreeSnapshot) -> None:
        """(fork) 在观察器线程里调用."""
        if self._on_listing is None:
            return
        listing = Listing.of(snapshot)
        for spec in self._specs():
            if spec.path == root:
                self._on_listing(spec.handler.library_id, root, listing, spec.handler.scan)

    def _schedule(self, spec: _WatchSpec) -> bool:
        """挂上一条监控, 返回是否挂上. 库根不可达或挂的瞬间断开时留待 ``revive``, 不影响其它库; 轮询观察器自己处理不可达的库根."""
        assert self._observer is not None
        error = "library root unreadable"
        if self._use_polling or probe_root(spec.path) is not RootState.UNREACHABLE:
            try:
                spec.watch = self._observer.schedule(spec.handler, spec.path, recursive=spec.recursive)
            except OSError as exc:
                if _is_watch_limit(exc):
                    raise
                error = str(exc)
            else:
                spec.deferred = False
                return True
        if not spec.deferred:
            spec.deferred = True
            logger.warning(
                "library watch deferred, will retry",
                library_id=spec.handler.library_id,
                path=spec.path,
                error=error,
            )
        return False

    def _specs(self) -> list[_WatchSpec]:
        # 热增删在后台线程里改这个字典: 先整个复制, 直接遍历会撞上「迭代中大小改变」.
        return [spec for specs in list(self._watches.values()) for spec in list(specs)]

    def _dead_specs(self) -> list[_WatchSpec]:
        if self._observer is None:
            return []
        alive = {emitter.watch for emitter in list(self._observer.emitters) if emitter.is_alive()}
        return [spec for spec in self._specs() if spec.watch is None or spec.watch not in alive]

    def has_dead_watches(self) -> bool:
        """(fork) 有监控没有挂上, 或它的线程已结束 (原生观察器在目录句柄作废后自行停止)."""
        return self.is_running and bool(self._dead_specs())

    def revive(self) -> None:
        """(fork) 重新挂上失效的监控. 会阻塞, 在后台线程调用.

        原生观察器失效期间的变化没有事件, 须由库扫描补上; 不在这里扫描登记, 否则从未扫描过的库会被整批登记并刮削.
        """
        if self._observer is None:
            return
        dead = self._dead_specs()
        # 先全部摘下再逐条挂: 两个库指向同一文件夹时共用一条 watch, 边摘边挂会把刚挂上的另一个库摘掉.
        for spec in dead:
            if spec.watch is not None:
                with contextlib.suppress(KeyError):  # 共用的 watch 已随另一个库摘下
                    self._observer.unschedule(spec.watch)
                spec.watch = None
        for spec in dead:
            try:
                restored = self._schedule(spec)
            except OSError as exc:
                logger.error(
                    "library watch not restored, system watch limit reached",
                    library_id=spec.handler.library_id,
                    path=spec.path,
                    error=str(exc),
                )
                failures.note(  # (fork)
                    f"watch_restore:{spec.handler.library_id}",
                    f"库监控没能恢复 (库 {spec.handler.library_id}), 期间的文件变动不会被发现",
                    exc,
                    threshold=1,
                )
                continue
            if restored:
                failures.ok(f"watch_restore:{spec.handler.library_id}")  # (fork)
                logger.warning(
                    "library watch restored, changes made meanwhile need a library scan",
                    library_id=spec.handler.library_id,
                    path=spec.path,
                )

    def unwatch(self, library_id: int) -> None:
        """取消该 library_id 的监控; 未在监控中则为无操作."""
        for spec in self._watches.pop(library_id, []):
            if self._observer is None or spec.watch is None:
                continue
            with contextlib.suppress(KeyError):  # 已随另一条共用的登记摘下
                # (fork) 两个库指向同一文件夹时共用一条 watch, 只摘自己的 handler.
                if any(other.watch == spec.watch for other in self._specs()):
                    self._observer.remove_handler_for_watch(spec.handler, spec.watch)
                else:
                    self._observer.unschedule(spec.watch)
        self._handlers = [h for h in self._handlers if h.library_id != library_id]

    def start(self) -> None:
        if self._observer is None:
            return
        try:
            self._observer.start()
        except OSError as exc:
            if _is_watch_limit(exc):
                raise
            # (fork) 有库根在登记之后断开 (此刻可能又通了): 观察器线程只能启动一次, 换一个新的, 逐条挂上, 挂不上的留待 revive.
            logger.warning("native observer start failed, retrying per library", error=str(exc))
            self._observer.unschedule_all()
            observer = self._observer = self._new_observer()
            observer.start()
            for spec in self._specs():
                spec.watch = None
                self._schedule(spec)

    def stop(self) -> None:
        if self._observer:
            self._observer.stop()
            if self._observer.is_alive():
                self._observer.join(timeout=5.0)
            self._observer = None

    def check_debounced(self) -> list[Path]:
        """刷新已过防抖窗口的事件并调用对应回调."""
        ready_files = []
        for handler in self._handlers:
            with handler.lock:
                dir_deletes = handler.get_ready_dir_deletes() if self._on_dir_deleted else []
                deletes = handler.get_ready_deletes() if self._on_file_deleted else []
                moves = handler.get_ready_moves() if self._on_file_moved else []
                files = handler.get_ready_files({path.name.casefold() for path in deletes})
            # 目录前缀删除须先于创建: 同窗口内重建的文件应在清索引之后重新登记.
            if self._on_dir_deleted:
                for path in dir_deletes:
                    self._on_dir_deleted(path, handler.library_id)
            if self._on_file_deleted:
                for path in deletes:
                    self._on_file_deleted(path, handler.library_id)
            if self._on_file_moved:
                for src, dest in moves:
                    self._on_file_moved(src, dest, handler.library_id)
            for path in files:
                self._on_file_found(path, handler.library_id)
                ready_files.append(path)
        return ready_files
