from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
from collections.abc import Callable, Coroutine, Sequence
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures  # (fork)
from ..db.models import Library, MediaFileStatus, TaskType, system_cancel_error
from ..db.raw_archive import ArchiveWriteError, record_field_change  # (fork)
from ..enums import LibraryAutomation, LibraryIngest
from ..events import EventBus, EventType
from ..handlers._common import (
    find_moved_row,
    inherit_scrape,
    path_number,  # (fork)
    refresh_external_subtitle,
    register_media_file,
    scan_library,
)
from ..handlers.duration_review import recheck_after_removal
from ..handlers.models import RefreshPayload, ScanMode, ScrapePayload
from ..handlers.scan_duplicates import request_scan_alert_rebuild_soon  # (fork)
from ..handlers.scrape import alert_sink  # (fork)
from ..library import LibraryFileKind, LibraryScan
from ..library.presence import Presence, RootState, confirm_missing, probe_path, probe_root
from ..library.rules import POINTER_EXTENSIONS, media_file_size
from ..library.watch_suspension import get_watch_suspension, grace_for_debounce
from ..parsing import parse_file_info
from ..utils.path import is_descendant
from .catch_up import CatchUp, Listing
from .clouddrive import CloudDriveChange, CloudDriveRoute, local_for, match_route
from .removals import RemovalQueue
from .watcher import FileWatcher
from .watcher_polling import TreeSnapshot

if TYPE_CHECKING:
    from ..config import VideoInfoConfig
    from ..db.models import MediaFile
    from ..db.repository import Repository

from . import root_watch  # (fork)

_WATCH_ALERT = "native_watch"  # (fork) 告警键; 单个库的后面加 ":库 id"
_WATCH_HINT = "排除原因后重启程序; inotify 配额不够时调大, 或在设置里改用轮询监视"
_REMEMBER_SECONDS = 60.0
_UNRECOGNISED_RENAME = "rename_unrecognised"  # (fork) 告警组
_NOT_RENUMBERED = "rename_not_renumbered"  # (fork) 告警组

logger = structlog.get_logger()

_CHECK_INTERVAL = 1.0
# native 监控建立 (watch / observer.start) 超过该秒数记 warning; NAS 上的 UNC 递归目录可达分钟级.
_SLOW_SECONDS = 10.0
# (fork) 检查有没有失效的 native 监控 (网络盘断开时系统句柄作废) 的间隔.
_REVIVE_SECONDS = 30.0


def _log_elapsed(event: str, elapsed: float, **fields: Any) -> None:
    log = logger.warning if elapsed > _SLOW_SECONDS else logger.info
    log(event, elapsed_seconds=round(elapsed, 3), **fields)


def _run_in_daemon_thread[T](fn: Callable[[], T]) -> asyncio.Future[T]:
    """在 daemon 线程里跑阻塞调用, 结果回到当前事件循环.

    不用 ``asyncio.to_thread``: 它占默认线程池, 关停时 ``asyncio.run`` 会等池里的线程跑完,
    而 UNC 目录的 ``watch`` 可能阻塞数分钟. daemon 线程不拖慢进程退出; 等待方被取消时线程自行跑完 (靠取消标志尽早收手).
    """
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[T] = loop.create_future()

    def _deliver(setter: Callable[[Any], None], value: Any) -> None:
        if not fut.cancelled():
            setter(value)

    def _runner() -> None:
        try:
            result = fn()
        except BaseException as exc:
            with contextlib.suppress(RuntimeError):  # 事件循环已关闭
                loop.call_soon_threadsafe(_deliver, fut.set_exception, exc)
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_deliver, fut.set_result, result)

    threading.Thread(target=_runner, name="amane-watcher-init", daemon=True).start()
    return fut


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def _file_in_scope(path: Path, route: CloudDriveRoute) -> bool:
    root = Path(route.local_path)
    if not is_descendant(path, root):
        return False
    if route.recursive:
        return True
    return _same_path(path.parent, root)


def _dir_in_scope(path: Path, route: CloudDriveRoute) -> bool:
    root = Path(route.local_path)
    if not is_descendant(path, root):
        return False
    if route.recursive:
        return True
    return _same_path(path, root)


class WatcherService:
    """新文件注册 MediaFile; automation=scrape 时解析番号并提交 SCRAPE.
    删除移除 MediaFile; 移动更新路径.

    ingest=native 的库挂 FileWatcher; ingest=clouddrive 的库只进入 webhook 路由表.
    """

    def __init__(
        self,
        repo: Repository,
        event_bus: EventBus,
        use_polling: bool = False,
        media_extensions: list[str] | None = None,
        debounce_seconds: float = 3.0,
        check_interval: float = _CHECK_INTERVAL,
        revive_seconds: float = _REVIVE_SECONDS,
        observer_timeout: float = 1.0,
        video_info: Callable[[], VideoInfoConfig | None] | None = None,
        manifest_dir: Path | None = None,
    ):
        self._repo = repo
        self._event_bus = event_bus
        # (fork) 启动后补登记停机期间新出现的文件 (监视不会补报), 见 catch_up.py; 定时看库目录还打不打得开.
        self._catch_up = None if manifest_dir is None else CatchUp(repo, manifest_dir, self._on_file_found)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._side_tasks: set[asyncio.Task[None]] = set()
        # 删行后重判片长用的当前容差 (热配置, 每次取); 未注入时不重判.
        self._video_info = video_info
        self._use_polling = use_polling
        self._media_extensions = media_extensions
        self._debounce_seconds = debounce_seconds
        get_watch_suspension().grace = grace_for_debounce(debounce_seconds)
        self._check_interval = check_interval
        self._revive_seconds = revive_seconds
        self._observer_timeout = observer_timeout
        self._watcher: FileWatcher | None = None
        self._debounce_task: asyncio.Task | None = None
        self._cloud_routes: dict[int, CloudDriveRoute] = {}
        self._running = False
        # native 监控的建立 / 热增删都在后台线程里做 (UNC 目录可能阻塞数分钟), 靠锁串行, FIFO 保证提交顺序.
        self._native_lock = asyncio.Lock()
        self._native_tasks: set[asyncio.Task[None]] = set()
        self._cancel = threading.Event()
        # (fork) native 通道的删除先核对磁盘, 见 removals.py.
        self._removals = RemovalQueue(repo, self._delete_row, self._sync_replaced, self._moves_applied)
        # (fork) 移动按事件先后逐个改路径: B→C 与 A→B 同时进行时, A 会撞上还没改走的 B.
        self._move_lock = asyncio.Lock()
        # (fork) 覆盖上传会分两次通知「删 B」与「A 改名为 B」, 同时处理时删除会落到刚改过来的行上.
        self._cloud_lock = asyncio.Lock()
        self._reviving = False

    @property
    def is_running(self) -> bool:
        return self._running

    def _new_watcher(self) -> FileWatcher:
        return FileWatcher(
            on_file_found=self._on_file_found_sync,
            on_file_deleted=self._on_file_deleted_sync,
            on_dir_deleted=self._on_dir_deleted_sync,
            on_file_moved=self._on_file_moved_sync,
            use_polling=self._use_polling,
            media_extensions=self._media_extensions,
            debounce_seconds=self._debounce_seconds,
            observer_timeout=self._observer_timeout,
            on_listing=self._on_listing,
        )

    def _scan_for(self, lib: Library) -> LibraryScan:
        return LibraryScan(
            patterns=lib.patterns,
            trailer_pattern=lib.trailer_pattern,
            blacklist_patterns=lib.blacklist_patterns,
            min_file_size=lib.min_file_size,
            media_extensions=frozenset(self._media_extensions) if self._media_extensions else None,
        )

    def _register_cloud(self, lib: Library) -> None:
        assert lib.id is not None
        if lib.cloud_path is None:
            logger.warning("clouddrive library missing cloud_path", library_id=lib.id)
            return
        self._cloud_routes[lib.id] = CloudDriveRoute(
            library_id=lib.id,
            cloud_path=lib.cloud_path,
            local_path=lib.path,
            recursive=lib.recursive,
            scan=self._scan_for(lib),
        )
        self._running = True
        logger.info(
            "clouddrive watch registered",
            library_id=lib.id,
            path=lib.path,
            cloud_path=lib.cloud_path,
            recursive=lib.recursive,
        )

    def _log_observer_start_error(self, exc: OSError) -> None:
        if "inotify" in str(exc).lower() or "watch" in str(exc).lower():
            logger.error(
                "Failed to start file watcher (inotify watch limit may be exceeded). "
                "Try increasing /proc/sys/fs/inotify/max_user_watches or set "
                "watcher.use_polling = true in config."
            )
        else:
            logger.error("Failed to start file watcher", exc_info=True)

    def _abandon_watcher(self) -> None:
        if self._watcher is not None:
            with contextlib.suppress(Exception):
                self._watcher.stop()
        self._watcher = None

    def _watch_failed(self, key: str, exc: OSError) -> None:
        """(fork) 监视没起来: 记日志、进告警栏 (这一次运行不会再自己试)."""
        self._log_observer_start_error(exc)
        failures.note(key, "库监视没有启动, 新文件不会被发现", exc, threshold=1, hint=_WATCH_HINT)

    async def _start_observer(self, alert_key: str) -> bool:
        """在后台线程启动已 schedule 的 FileWatcher. 失败则清掉实例, 返回 False."""
        watcher = self._watcher
        if watcher is None:
            return False
        started = time.perf_counter()
        try:
            await _run_in_daemon_thread(watcher.start)
        except OSError as exc:
            self._watch_failed(alert_key, exc)  # (fork)
            self._abandon_watcher()
            return False
        _log_elapsed("native observer started", time.perf_counter() - started)
        if self._debounce_task is None:
            self._debounce_task = asyncio.create_task(self._debounce_loop())
        return True

    def _submit_native(self, coro: Coroutine[Any, Any, None]) -> None:
        """排进 native 队列 (后台任务, 由 ``_native_lock`` 串行); 无事件循环时丢弃."""
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            logger.warning("no event loop available, native watch change dropped")
            return
        self._native_tasks.add(task)
        task.add_done_callback(self._native_task_done)

    def _native_task_done(self, task: asyncio.Task[None]) -> None:
        self._native_tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error("native watch task failed", exc_info=exc)

    async def wait_native_ready(self) -> None:
        """等当前已排队的 native 建立 / 热增删全部完成 (测试与需要确定状态的调用方用)."""
        while self._native_tasks:
            await asyncio.gather(*self._native_tasks, return_exceptions=True)

    @staticmethod
    def _watch_kwargs(lib: Library) -> dict[str, Any]:
        return {
            "library_id": lib.id,
            "recursive": lib.recursive,
            "patterns": lib.patterns,
            "skip_patterns": [lib.trailer_pattern, *(lib.blacklist_patterns or [])],
            "min_file_size": lib.min_file_size,
        }

    async def _init_native(self, native: list[Library], cancel: threading.Event) -> None:
        """启动期建立 native 监控; 在后台任务里跑, 不阻塞应用启动."""
        async with self._native_lock:
            if cancel.is_set():
                return
            watcher = self._new_watcher()
            self._watcher = watcher
            started = time.perf_counter()

            def _watch_all() -> None:
                for lib in native:
                    if cancel.is_set():
                        return
                    for root in lib.roots:
                        logger.info("watching library", library_id=lib.id, path=root, recursive=lib.recursive)
                        t0 = time.perf_counter()
                        watcher.watch(root, **self._watch_kwargs(lib))
                        _log_elapsed("library watch registered", time.perf_counter() - t0, library_id=lib.id, path=root)

            try:
                await _run_in_daemon_thread(_watch_all)
            except OSError as exc:
                if not cancel.is_set():
                    self._watch_failed(_WATCH_ALERT, exc)  # (fork)
                self._abandon_watcher()
            else:
                if cancel.is_set():
                    return
                if await self._start_observer(_WATCH_ALERT):  # (fork) 起来了就撤掉以前的告警
                    failures.ok(_WATCH_ALERT)
                    for lib in native:
                        failures.ok(f"{_WATCH_ALERT}:{lib.id}")
            _log_elapsed(
                "native watcher ready",
                time.perf_counter() - started,
                native_count=len(native),
                native_observer=self._watcher is not None,
            )

    async def start(self) -> None:
        """登记 cloud 路由并排上 native 监控的后台建立, 立即返回 (不等 watch / observer 完成)."""
        if self._running:
            return

        if not self._side_tasks:  # (fork)
            self._spawn(root_watch.run(self._repo))
            self._loop = asyncio.get_running_loop()
            if self._catch_up is not None:
                self._spawn(self._remember_loop())

        libraries = await self._repo.list_libraries(watch_only=True)
        if not libraries:
            logger.info("no watch-enabled libraries configured, watcher not started")
            return

        native = [lib for lib in libraries if lib.ingest is LibraryIngest.NATIVE]
        cloud = [lib for lib in libraries if lib.ingest is LibraryIngest.CLOUDDRIVE]

        for lib in cloud:
            self._register_cloud(lib)

        self._running = True
        if native:
            self._submit_native(self._init_native(native, self._cancel))
        if self._catch_up is not None and native and not self._use_polling:  # (fork) 轮询模式用监视自己的那趟
            self._spawn(self.catch_up(native))
        logger.info(
            "watcher service started",
            native_count=len(native),
            clouddrive_count=len(cloud),
            native_pending=bool(native),
        )

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:  # (fork)
        task = asyncio.create_task(coro)
        self._side_tasks.add(task)

    def _on_listing(self, library_id: int, root: str, listing: Listing, scan: LibraryScan) -> None:
        """(fork) 轮询模式的一趟遍历完了 (观察器线程)."""
        if self._catch_up is not None and self._loop is not None and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._catch_up.observe(library_id, root, listing, scan), self._loop)

    async def catch_up(self, libraries: Sequence[Library]) -> None:
        """(fork) 原生监视没有定时遍历: 启动时在后台线程走一遍, 与上次清单比. 打不开的目录跳过 (另有告警)."""
        if self._catch_up is None:
            return
        cancel = self._cancel
        for lib in libraries:
            assert lib.id is not None
            for root in lib.roots:
                try:
                    walk = partial(TreeSnapshot, root, recursive=lib.recursive, stopped=cancel.is_set)
                    listing = Listing.of(await _run_in_daemon_thread(walk))
                    await self._catch_up.observe(lib.id, root, listing, self._scan_for(lib))
                except OSError:
                    logger.warning(
                        "startup catch-up skipped, root unreadable", library_id=lib.id, path=root, exc_info=True
                    )
                except Exception as exc:
                    if cancel.is_set():
                        return
                    logger.warning("startup catch-up failed", library_id=lib.id, path=root, exc_info=True)
                    failures.note(
                        f"catch_up:{lib.id}",
                        f"启动后补扫媒体库「{lib.name}」没做成",
                        exc,
                        threshold=1,
                        hint="到媒体库页手动扫描一次",
                    )

    async def _remember_loop(self) -> None:
        while self._catch_up is not None:
            await asyncio.sleep(_REMEMBER_SECONDS)
            try:
                for lib in await self._repo.list_libraries(watch_only=True):
                    assert lib.id is not None
                    await self._catch_up.remember(lib.id)
                failures.ok("catch_up_remember")  # (fork)
            except Exception as exc:
                failures.note("catch_up_remember", "启动补登记的文件清单更新一直失败", exc)
                logger.warning("file listing update failed", exc_info=True)

    async def stop(self) -> None:
        self._running = False
        for task in self._side_tasks:  # (fork)
            task.cancel()
        if self._side_tasks:
            await asyncio.gather(*self._side_tasks, return_exceptions=True)
        self._side_tasks.clear()
        self._cloud_routes.clear()
        # 让还在后台线程里的 watch 尽早收手, 再取消排队 / 进行中的任务 (线程本身无法打断, 是 daemon).
        self._cancel.set()
        self._cancel = threading.Event()
        pending = list(self._native_tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self._debounce_task:
            self._debounce_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._debounce_task
            self._debounce_task = None
        await self._removals.stop()

        if self._watcher:
            self._watcher.stop()
            self._watcher = None

        logger.info("watcher service stopped")

    def sync_library(self, lib: Library) -> None:
        """按库当前 automation / ingest 热更新监控 (native 部分在后台排队执行)."""
        assert lib.id is not None
        if lib.automation is LibraryAutomation.NONE:
            self.remove_library(lib.id)
            return
        # (fork) 仍在监控的库不丢弃待核对的删除: 新的监控重新建立基线, 不会再报告它们.
        self._detach_library(lib.id)
        if lib.ingest is LibraryIngest.CLOUDDRIVE:
            self._register_cloud(lib)
            return
        self.add_library(
            lib.roots,
            lib.id,
            recursive=lib.recursive,
            patterns=lib.patterns,
            skip_patterns=[lib.trailer_pattern, *(lib.blacklist_patterns or [])],
            min_file_size=lib.min_file_size,
        )

    def add_library(
        self,
        path: str | Sequence[str],
        library_id: int,
        recursive: bool = True,
        patterns: list[str] | None = None,
        skip_patterns: Sequence[str | None] | None = None,
        min_file_size: int = 0,
    ) -> None:
        """运行时热添加 native 监控库 (后台排队, 不阻塞调用方). clouddrive 库经 ``sync_library``."""
        self._cloud_routes.pop(library_id, None)
        self._submit_native(
            self._add_native(
                [path] if isinstance(path, str) else list(path),
                library_id,
                recursive,
                patterns,
                skip_patterns,
                min_file_size,
                self._cancel,
            )
        )

    async def _add_native(
        self,
        paths: list[str],
        library_id: int,
        recursive: bool,
        patterns: list[str] | None,
        skip_patterns: Sequence[str | None] | None,
        min_file_size: int,
        cancel: threading.Event,
    ) -> None:
        async with self._native_lock:
            if cancel.is_set():
                return
            created = self._watcher is None
            if created:
                self._watcher = self._new_watcher()
            watcher = self._watcher
            assert watcher is not None
            started = time.perf_counter()

            def _swap() -> None:
                if not created:
                    watcher.unwatch(library_id)
                for path in paths:
                    watcher.watch(
                        path,
                        library_id=library_id,
                        recursive=recursive,
                        patterns=patterns,
                        skip_patterns=skip_patterns,
                        min_file_size=min_file_size,
                    )

            try:
                await _run_in_daemon_thread(_swap)
            except OSError as exc:
                if not cancel.is_set():
                    self._watch_failed(f"{_WATCH_ALERT}:{library_id}", exc)  # (fork)
                if created:
                    self._abandon_watcher()
                    self._running = True
                    logger.error(
                        "native observer not started; library saved without filesystem watch",
                        library_id=library_id,
                        exc_info=True,
                    )
                return
            _log_elapsed("library watch registered", time.perf_counter() - started, library_id=library_id, path=paths)
            if created:
                if not await self._start_observer(f"{_WATCH_ALERT}:{library_id}"):
                    self._running = True
                    logger.error(
                        "native observer not started; library saved without filesystem watch", library_id=library_id
                    )
                    return
                self._running = True
                failures.ok(f"{_WATCH_ALERT}:{library_id}")  # (fork)
                logger.info("watcher service started for new library", library_id=library_id, path=paths)
                return
            failures.ok(f"{_WATCH_ALERT}:{library_id}")  # (fork)
            logger.info("library watch added", library_id=library_id, path=paths, recursive=recursive)

    def remove_library(self, library_id: int) -> None:
        """运行时热移除监控库; watcher 未启动或该库未监控则为无操作 (后台排队, 保持与 add 的提交顺序)."""
        self._removals.forget(library_id)
        self._detach_library(library_id)

    def _detach_library(self, library_id: int) -> None:
        self._cloud_routes.pop(library_id, None)
        failures.ok(f"{_WATCH_ALERT}:{library_id}")  # (fork) 不再监视它了
        if self._watcher is None and not self._native_tasks:
            return
        self._submit_native(self._remove_native(library_id, self._cancel))

    async def _remove_native(self, library_id: int, cancel: threading.Event) -> None:
        async with self._native_lock:
            watcher = self._watcher
            if watcher is None or cancel.is_set():
                return
            await _run_in_daemon_thread(lambda: watcher.unwatch(library_id))
            logger.info("library watch removed", library_id=library_id)

    def submit_clouddrive(self, changes: Sequence[CloudDriveChange]) -> None:
        """HTTP 线程已在事件循环上; 后台处理以免 FUSE 扫描堵住 webhook."""
        self._schedule_async(self.ingest_clouddrive(changes))

    async def ingest_clouddrive(self, changes: Sequence[CloudDriveChange]) -> None:
        routes = list(self._cloud_routes.values())
        if not routes:
            return
        dir_creates: list[tuple[int, str]] = []
        async with self._cloud_lock:
            for change in changes:
                await self._apply_cloud_change(change, routes, dir_creates)
        await self._scan_collected_dirs(dir_creates)

    async def _scan_collected_dirs(self, dir_creates: list[tuple[int, str]]) -> None:
        if not dir_creates:
            return
        await asyncio.sleep(self._debounce_seconds)
        seen: set[tuple[int, str]] = set()
        for library_id, cloud_dir in dir_creates:
            route = self._cloud_routes.get(library_id)
            if route is None:
                continue
            try:
                local = local_for(route, cloud_dir)
            except ValueError:
                continue
            if not _dir_in_scope(local, route):
                continue
            key = (route.library_id, os.path.normcase(os.path.normpath(local)))
            if key in seen:
                continue
            seen.add(key)
            await self._scan_cloud_dir(route, local)

    async def _apply_cloud_change(
        self,
        change: CloudDriveChange,
        routes: list[CloudDriveRoute],
        dir_creates: list[tuple[int, str]],
    ) -> None:
        src_route = match_route(change.source_file, routes)
        dest_route = match_route(change.destination_file, routes) if change.destination_file else None

        if change.action == "create":
            if src_route is None:
                return
            local = local_for(src_route, change.source_file)
            if change.is_dir:
                if _dir_in_scope(local, src_route):
                    dir_creates.append((src_route.library_id, change.source_file))
                return
            if self._accept_cloud_file(src_route, local):
                await self._on_file_found(local, src_route.library_id)
            return

        if change.action == "delete":
            if src_route is None:
                return
            await self._apply_cloud_delete(change, src_route)
            return

        if change.action == "rename":
            await self._apply_cloud_rename(change, src_route, dest_route, dir_creates)

    async def _apply_cloud_delete(self, change: CloudDriveChange, route: CloudDriveRoute) -> None:
        """``change.source_file`` 被删除, 或移到了各库以外.

        (fork) webhook 的删除是明确事件, 不靠「磁盘上没有」推断, 照常立即执行; 两种情形除外: 库根自身的删除与 native 通道一样忽略;
        本地挂载此刻读不到时事件无法印证, 转入核对队列, 恢复后确认不在才删.
        """
        local = local_for(route, change.source_file)
        if self._is_cloud_root(route, local, change):
            return
        if await asyncio.to_thread(probe_root, route.local_path) is RootState.UNREACHABLE:
            self._removals.submit(route.library_id, local)
        elif change.is_dir:
            await self._delete_under(route.library_id, local)
        else:
            await self._on_file_deleted(local)

    @staticmethod
    def _is_cloud_root(route: CloudDriveRoute, local: Path, change: CloudDriveChange) -> bool:
        """(fork) 事件针对库根自身: 库根被删或改名后, 库设置里的路径也失效了, 不能当成库内文件逐个没了."""
        if not _same_path(local, Path(route.local_path)):
            return False
        logger.warning(
            "clouddrive library root change ignored",
            library_id=route.library_id,
            path=str(local),
            action=change.action,
            destination=change.destination_file,
        )
        return True

    async def _apply_cloud_rename(
        self,
        change: CloudDriveChange,
        src_route: CloudDriveRoute | None,
        dest_route: CloudDriveRoute | None,
        dir_creates: list[tuple[int, str]],
    ) -> None:
        if change.is_dir:
            if src_route is not None and dest_route is None:
                await self._apply_cloud_delete(change, src_route)
                return
            if src_route is None and dest_route is not None:
                local = local_for(dest_route, change.destination_file)
                if _dir_in_scope(local, dest_route):
                    dir_creates.append((dest_route.library_id, change.destination_file))
                return
            if src_route is not None and dest_route is not None:
                if self._is_cloud_root(src_route, local_for(src_route, change.source_file), change):
                    return
                await self._rewrite_prefix(src_route, dest_route, change.source_file, change.destination_file)
            return

        if dest_route is not None:
            dest = local_for(dest_route, change.destination_file)
            if not self._accept_cloud_file(dest_route, dest):
                if src_route is not None:
                    await self._on_file_deleted(local_for(src_route, change.source_file))
                return
            if src_route is None:
                await self._on_file_found(dest, dest_route.library_id)
                return
            if src_route.library_id != dest_route.library_id:
                await self._on_file_deleted(local_for(src_route, change.source_file))
                await self._on_file_found(dest, dest_route.library_id)
                return
            src = local_for(src_route, change.source_file)
            await self._on_file_moved(src, dest, dest_route.library_id, lagging=True)
            return
        if src_route is not None:
            await self._apply_cloud_delete(change, src_route)

    async def _scan_cloud_dir(self, route: CloudDriveRoute, local: Path) -> None:
        nested = not _same_path(local, Path(route.local_path))
        hits = await scan_library(local, recursive=route.recursive or nested, scan=route.scan)
        for hit in hits:
            if hit.kind is LibraryFileKind.MEDIA:
                await self._on_file_found(hit.path, route.library_id)

    async def _delete_under(self, library_id: int, root: Path) -> None:
        files = await self._repo.list_media_files_under(library_id, str(root))
        for media in files:
            await self._delete_row(media)

    def _accept_cloud_file(self, route: CloudDriveRoute, path: Path) -> bool:
        return _file_in_scope(path, route) and route.scan.classify(path) is LibraryFileKind.MEDIA

    async def _rewrite_prefix(
        self,
        src_route: CloudDriveRoute,
        dest_route: CloudDriveRoute,
        source_file: str,
        destination_file: str,
    ) -> None:
        src_root = local_for(src_route, source_file)
        dest_root = local_for(dest_route, destination_file)
        files = await self._repo.list_media_files_under(src_route.library_id, str(src_root))
        for media in files:
            if media.id is None:
                continue
            rel = Path(media.path).relative_to(src_root)
            dest = dest_root / rel
            if src_route.library_id == dest_route.library_id:
                if self._accept_cloud_file(dest_route, dest):
                    await self._move_row(Path(media.path), dest, dest_route.library_id, lagging=True)
                else:
                    await self._delete_row(media)
                continue
            await self._delete_row(media)
            if self._accept_cloud_file(dest_route, dest):
                await self._on_file_found(dest, dest_route.library_id)

    def _on_file_found_sync(self, path: Path, library_id: int) -> None:
        self._schedule_async(self._on_file_found(path, library_id))

    def _on_file_deleted_sync(self, path: Path, library_id: int) -> None:
        self._submit_removal(path, library_id)

    def _on_dir_deleted_sync(self, path: Path, library_id: int) -> None:
        self._submit_removal(path, library_id)

    def _submit_removal(self, path: Path, library_id: int) -> None:
        """(fork) native 通道的删除事件只说明「看不到了」, 不能直接删行 (见 ``removals.RemovalQueue``)."""
        if get_watch_suspension().is_suspended(str(path)):
            logger.debug("file event ignored while watch suspended", path=str(path))
            return
        self._removals.submit(library_id, path)

    async def _sync_replaced(self, library: Library, files: list[MediaFile]) -> None:
        """(fork) 报了删除但路径上仍有文件: 大小变了说明被换成了别的内容, 排一次该目录的扫描更新大小与视频信息.

        不删行重新登记: 那会丢掉刮削关联.
        """
        assert library.id is not None
        changed = {
            str(Path(media.path).parent)
            for media in files
            if media.size is not None and await media_file_size(Path(media.path)) not in (None, media.size)
        }
        for directory in sorted(changed):
            await self._repo.create_task(
                TaskType.REFRESH,
                RefreshPayload(
                    library_id=library.id,
                    path=directory,
                    recursive=False,
                    patterns=list(library.patterns or []),
                    scan={ScanMode.add},
                    scrape=set(),
                ),
            )

    def _on_file_moved_sync(self, src: Path, dest: Path, library_id: int) -> None:
        self._schedule_async(self._on_file_moved(src, dest, library_id))

    def _schedule_async(self, coro: Coroutine[Any, Any, Any]) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.call_soon_threadsafe(asyncio.ensure_future, coro)
        except RuntimeError as exc:
            coro.close()  # (fork)
            logger.warning("no event loop available")
            failures.lost("watch_event", "有文件变动没处理, 请扫描一次对应的库", exc, count=1)

    async def _on_file_found(self, path: Path, library_id: int) -> None:
        path_str = str(path)
        if get_watch_suspension().is_suspended(path_str):
            logger.debug("file event ignored while watch suspended", path=path_str)
            return

        library = await self._repo.get_library(library_id)
        moved: MediaFile | None = None
        async with self._move_lock:  # 等先到的移动改完: 原来占着这个路径的行可能正要移走
            existing = await self._repo.get_media_file_by_path(path_str)
            if existing is None and library is not None:  # (fork, Q506) 换目录的移动报成「删 + 建」
                moved = await find_moved_row(self._repo, library, path, await media_file_size(path))
                if moved is not None:
                    await self._follow_move(moved, path, library)
        if existing is not None:
            logger.debug("file already tracked", path=path_str)
            return
        if moved is not None:
            await recheck_after_removal(
                self._repo, self._video_info() if self._video_info is not None else None, [moved.metadata_id]
            )
            return

        media = await register_media_file(self._repo, library_id, path, library=library)
        assert media.id is not None
        logger.info("file discovered", path=path_str, media_file_id=media.id, library_id=library_id)

        try:
            parsed = parse_file_info(path_str)
        except Exception:
            logger.debug("cannot parse number", path=path_str)
            parsed = None

        if parsed is not None and parsed.number is not None:
            await self._repo.update_media_file(media.id, number=parsed.number)
            if library is not None and library.automation == LibraryAutomation.SCRAPE:
                await self._submit_scrape(media.id, path, parsed.number)  # (fork)
            request_scan_alert_rebuild_soon(self._repo, alert_sink())  # (fork) 只扫描库的同番号提醒

        await self._event_bus.emit(EventType.FILE_DISCOVERED, {"path": path_str, "media_file_id": media.id})

    async def _follow_move(self, media: MediaFile, dest: Path, library: Library) -> None:
        """(fork, Q506) 认出是移动: 原来那一行改到新路径, 别的不动 (番号不重认, 见 ``find_moved_row``)."""
        assert media.id is not None
        write = await self._repo.update_media_file_path(media.id, str(dest))
        if write.updated is not None:
            await refresh_external_subtitle(self._repo, write.updated, library)
            logger.info("moved file followed", src=media.path, dest=str(dest), media_file_id=media.id)

    async def _on_file_deleted(self, path: Path) -> bool:
        """删除该路径的行, 返回是否删了. 不核对磁盘: 调用方须已确认文件不在, 或收到了明确的删除事件."""
        media = await self._repo.get_media_file_by_path(str(path))
        return media is not None and await self._delete_row(media)

    async def _delete_row(self, media: MediaFile) -> bool:
        assert media.id is not None
        path_str = media.path
        if get_watch_suspension().is_suspended(path_str):
            logger.debug("file event ignored while watch suspended", path=path_str)
            return False
        # 带路径 / 无意图条件的删除: 挪出库的文件会被监控看成「删除」, 整理还没提交路径时不能按旧路径删行.
        removed = await self._repo.delete_missing_media_file(media.id, media.path)
        if not removed:
            logger.info("file removal ignored, organize in progress or path changed", path=path_str)
            return False
        logger.info("file removed from db", path=path_str, media_file_id=media.id)
        # 删行连带删了挂在上面的片长审核: 同一份副本剩下的分段重判, 否则门卡会放行.
        await recheck_after_removal(self._repo, self._video_info() if self._video_info is not None else None, removed)

        await self._event_bus.emit(EventType.FILE_REMOVED, {"path": path_str, "media_file_id": media.id})
        return True

    async def _on_file_moved(self, src: Path, dest: Path, library_id: int, *, lagging: bool = False) -> None:
        src_str = str(src)
        dest_str = str(dest)
        if get_watch_suspension().is_suspended(src_str) or get_watch_suspension().is_suspended(dest_str):
            logger.debug("file event ignored while watch suspended", src=src_str, dest=dest_str)
            return

        if not await self._move_row(src, dest, library_id, lagging=lagging):
            await self._on_file_found(dest, library_id)

    async def _moves_applied(self) -> None:
        async with self._move_lock:  # 先进先出: 拿到锁时, 先到的移动都已改完
            pass

    @staticmethod
    async def _still_in_place(media: MediaFile, src: Path, dest: Path) -> bool:
        """(fork) ``src`` 的行说的就是现在 ``src`` 上的文件, 不是移走的那份.

        整理把 A 挪到 B、又把 Z 挪到 A 并各自改好了路径, 监控随后才报告 A→B: 此时 A 上登记的是 Z.
        """
        if media.size is None or await asyncio.to_thread(probe_path, src) is not Presence.PRESENT:
            return False
        if await media_file_size(src) != media.size:
            return False
        return await media_file_size(dest) != media.size

    async def _keep_occupant(
        self, media: MediaFile, occupant: MediaFile, library_id: int, *, renumbered: bool = False
    ) -> None:
        """(fork) 移动的目标路径已登记着另一行: 不凭移动事件删任何一行.

        那一行可能就是这份文件 (整理或扫描先登记了), 也可能是用新文件原位替换, 它的刮削关联要留着.
        目标上确实是移来的这份、源路径确认不在时, 目标行缺少的刮削字段从源行补上, 源行并入目标行; 否则源路径交给核对队列.
        """
        logger.info("move target already tracked, kept", path=occupant.path, media_file_id=occupant.id, src=media.path)
        library = await self._repo.get_library(library_id)
        root = library.root_for(media.path) if library is not None else Path(media.path).anchor
        if (
            # ``.strm`` 与还没读到大小的行没有大小可比, 目标在、源不在即可: 只补缺少的字段, 不覆盖已有关联.
            (media.size is None or await media_file_size(Path(occupant.path)) == media.size)
            and await asyncio.to_thread(probe_path, occupant.path) is Presence.PRESENT
            and (await confirm_missing({0: media.path}, root)).absent
        ):
            # (fork) 目标名上是另一个番号时, 原行挂的影片不跟过去, 只带指纹与版本标记.
            await inherit_scrape(self._repo, occupant, media, identity=not renumbered)
            if await self._delete_row(media) and renumbered:
                logger.info(
                    "renumbered row merged into the row already at the new path",
                    media_file_id=media.id,
                    metadata_id=media.metadata_id,
                    src=media.path,
                    dest=occupant.path,
                )
        else:
            self._removals.submit(library_id, media.path)
        # 目标路径一并核对: 文件在, 大小变了就排扫描更新 (见 ``_sync_replaced``).
        self._removals.submit(library_id, occupant.path)

    async def _move_row(self, src: Path, dest: Path, library_id: int, *, lagging: bool = False) -> bool:
        """把 ``src`` 的行改到 ``dest``. 没有可改的行时返回假, 调用方把 ``dest`` 当新文件登记.

        ``lagging``: 本地挂载的目录缓存可能滞后, 两个路径都还是移动之前的样子, 不能据磁盘判断事件是不是迟到的.
        """
        src_str, dest_str = str(src), str(dest)
        async with self._move_lock:
            media = await self._repo.get_media_file_by_path(src_str)
            if media is None:
                return False
            if not lagging and await self._still_in_place(media, src, dest):
                logger.info("late move ignored, row matches current file", path=src_str, media_file_id=media.id)
                return await asyncio.to_thread(probe_path, dest) is not Presence.PRESENT
            assert media.id is not None
            # (fork) 改名换没换番号: 比的是行现在挂着的影片, 行上没记番号时也一样.
            film = await self._repo.get_metadata(media.metadata_id) if media.metadata_id is not None else None
            current = film.number if film is not None else media.number
            number = self._new_number(media, src, dest)
            if number is not None and current is not None and number.casefold() == current.casefold():
                number = None
            # (fork) 文件名没命中任何番号规则时解析器拿清理后的文件名顶数: 不能据此解绑.
            unrecognised = number is not None and not self._names_a_number(dest)
            if unrecognised:
                number = None
            # (fork) 整理没收尾或转码换到一半时文件名是程序在改, 只改路径, 不重认番号 (与删行的条件一致).
            blocked = False  # 番号换了但这次没按新番号重认 (已留告警)
            if number is not None and await self._repo.has_unfinished_move(media.id):
                # 意图残留到下次对账 / 整理之前, 这期间的改名事后不会补认: 留一条告警让用户知道.
                number, blocked = None, True
            write = await self._repo.update_media_file_path(media.id, dest_str)
            if blocked:
                self._report_not_renumbered(media.id, dest, current, "整理或转码还没收尾")
            renumbered = number is not None
            if write.updated is not None and number is not None and media.metadata_id is not None:
                try:  # (fork) 解绑前挂的影片留一条记录, 找得回来
                    record_field_change(
                        kind="media_file",
                        subject_id=media.id,
                        subject=current,
                        field="metadata_id",
                        before=media.metadata_id,
                        after=None,
                        source="watch_rename",
                    )
                except ArchiveWriteError as exc:
                    # (fork) 记录写不进就不解绑; 路径已经改了, 事后不会补认, 留告警让用户知道.
                    logger.warning("rename record not archived, not renumbered", media_file_id=media.id, error=str(exc))
                    self._report_not_renumbered(media.id, dest, current, "修改记录写不进归档")
                    number, blocked = None, True
            if write.updated is not None and number is not None:
                # (fork) 用户手动跳过的文件仍是跳过.
                skipped = media.status is MediaFileStatus.SKIP
                await self._repo.update_media_file(
                    media.id,
                    number=number,
                    metadata_id=None,
                    status=MediaFileStatus.SKIP if skipped else MediaFileStatus.PENDING,
                )
        if write.occupant is not None:
            await self._keep_occupant(media, write.occupant, library_id, renumbered=renumbered)
            return True
        updated = write.updated
        if updated is not None and dest.suffix.lower() in POINTER_EXTENSIONS:
            updated = await self._repo.update_media_file(media.id, size=None)
        library = await self._repo.get_library(library_id)
        if updated is not None and library is not None:
            await refresh_external_subtitle(self._repo, updated, library)
        logger.info("file path updated", src=src_str, dest=dest_str, media_file_id=media.id)
        if updated is not None and number is not None:  # (fork)
            await self._scrape_renumbered(media, dest, number, library)
        if unrecognised:  # (fork)
            logger.warning("renamed file has no recognisable number, kept", path=dest_str, number=current)
            failures.item(
                _UNRECOGNISED_RENAME,
                media.id,
                "{n} 个文件改名后认不出番号, 没动",
                f"{dest.name} (仍按 {current})" if current is not None else dest.name,
                hint="要换番号, 请把文件名改成带番号的写法",
            )
        elif updated is not None and self._names_a_number(dest):
            failures.item_ok(_UNRECOGNISED_RENAME, media.id)
            if not blocked:
                failures.item_ok(_NOT_RENUMBERED, media.id)
        return True

    @staticmethod
    def _report_not_renumbered(media_id: int, dest: Path, current: str | None, why: str) -> None:
        """(fork) 文件名换了番号但这次没按新番号重认."""
        logger.warning("renamed to another number but not renumbered", media_file_id=media_id, path=str(dest), why=why)
        failures.item(
            _NOT_RENUMBERED,
            media_id,
            "{n} 个文件改名换了番号, 没按新番号重认",
            f"{dest.name} (仍按 {current}; {why})",
            hint="事情处理完后把文件名改回原样再改一次, 或在文件页按新番号重新刮削",
        )

    @staticmethod
    def _names_a_number(path: Path) -> bool:
        """(fork) 文件名本身命中番号规则 (不算父目录和拿文件名顶数的回退)."""
        return parse_file_info(text=path.stem.strip()).number is not None

    @staticmethod
    def _new_number(media: MediaFile, src: Path, dest: Path) -> str | None:
        """(fork) 改名让文件名上的番号变了时返回新番号, 按新番号重新认片 (与「删除 + 新建」报出的跨目录移动同一口径).

        只看文件名解析结果改没改: 改名前后解析一样的 (加后缀、换目录) 不动, 行上人工确认的番号也就保住了.
        """
        number = path_number(dest)
        if number is None or number == path_number(src) or number == media.number:
            return None
        return number

    async def _scrape_renumbered(self, media: MediaFile, dest: Path, number: str, library: Library | None) -> None:
        """(fork) 换了番号的行: 撤掉旧番号还没开始的刮削和指着旧影片的待审, 原影片剩下的分段重判片长, 按库设置排新番号的刮削.

        行本身与文件属性 (字幕、手选排布) 保留. ``media`` 是改之前的行.
        """
        assert media.id is not None
        logger.info(
            "file renamed to another number",
            media_file_id=media.id,
            metadata_id=media.metadata_id,
            old=media.number,
            new=number,
            src=media.path,
            dest=str(dest),
        )
        queued = await self._repo.queued_scrape_tasks_for_files([media.id])
        await self._repo.fail_queued_tasks(
            error=system_cancel_error("文件改了番号"), task_ids=[task.id for task in queued if task.id is not None]
        )
        identity, series_folder, duplicate = await self._repo.drop_pending_reviews_of_file(media.id)
        logger.info(
            "pending reviews of renumbered file dropped",
            media_file_id=media.id,
            identity=identity,
            series_folder=series_folder,
            duplicate=duplicate,
        )
        config = self._video_info() if self._video_info is not None else None
        await recheck_after_removal(self._repo, config, [media.metadata_id])
        scrape = library is not None and library.automation == LibraryAutomation.SCRAPE
        if scrape and media.status is not MediaFileStatus.SKIP:
            await self._submit_scrape(media.id, dest, number)
        request_scan_alert_rebuild_soon(self._repo, alert_sink())

    async def _submit_scrape(self, media_id: int, path: Path, number: str) -> None:
        content_type = parse_file_info(str(path)).content_type
        task = await self._repo.create_task(
            task_type=TaskType.SCRAPE,
            payload=ScrapePayload(media_file_id=media_id, number=number, content_type=content_type),
        )
        logger.info("scrape task submitted", task_id=task.id, number=number, path=str(path))

    async def _debounce_loop(self) -> None:
        next_revive = time.monotonic() + self._revive_seconds
        while self._running:
            await asyncio.sleep(self._check_interval)
            try:
                with failures.watch("watcher_check", "库监控检查一直出错, 文件变化可能没被处理"):
                    if self._watcher:
                        self._watcher.check_debounced()
                        if time.monotonic() >= next_revive:
                            next_revive = time.monotonic() + self._revive_seconds
                            if not self._reviving and self._watcher.has_dead_watches():
                                self._reviving = True
                                self._submit_native(self._revive_native(self._cancel))
            except Exception:
                # (fork) 循环一旦退出, 之后的文件事件全部没人处理.
                logger.exception("watcher check failed, will retry")

    async def _revive_native(self, cancel: threading.Event) -> None:
        """(fork) 重新挂上失效的监控; 库根仍不可达的下次再试. 打开目录可能阻塞, 在后台线程做."""
        try:
            async with self._native_lock:
                watcher = self._watcher
                if watcher is not None and not cancel.is_set():
                    await _run_in_daemon_thread(watcher.revive)
        finally:
            self._reviving = False
