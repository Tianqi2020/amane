"""数据管理的只读扫描: 数据目录、日志目录与各媒体库的占用."""

from __future__ import annotations

import asyncio
import os
import stat
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...concurrency.detached import Stalled  # (fork)
from ...db.models import Library, TaskStatus
from ...handlers.file import collect_live_resource_refs
from ...library.rules import TRASH_DIRNAME, UNDO_DIRNAME
from ...observability import shared_config  # (fork)
from ...observability.log_retention import RECENT_GUARD_SECONDS, TASKS_DIRNAME
from ...utils.threads import in_thread
from .fs import child_usages, disk_free, files_usage, walk_usage
from .models import (
    DATA_LOCATION,
    LOG_LOCATION,
    POLICIES,
    SEEN_THROUGH_TYPES,
    DataSnapshot,
    DataUsageItem,
    DataUsageLevel,
    DataUsageLocation,
    DataUsagePart,
    DataUsageResponse,
    DataUsageType,
    TrashSeenEntry,
    UndoWatermark,
    item_key,
    library_location,
)
from .scope import DISPLAY_NAMES, RESOURCES_DIRNAME, data_dir_groups, log_files, scan_resources, task_log_dirs

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ...concurrency.detached import SharedReads  # (fork)
    from ...media.resource_store import ResourceRef
    from ..data_usage_last import LastResources
    from ..runtime import AppRuntime
    from ..task_log_usage import TaskLogUsageCache

logger = structlog.get_logger()

LIBRARY_SCAN_TIMEOUT = 30.0
"""单个媒体库的扫描时限 (秒); 库在 NAS 上且不可达时不拖住整个接口."""

_ACTIVE_STATUSES = (TaskStatus.QUEUED, TaskStatus.RUNNING)


def make_item(
    *,
    location: str,
    label: str,
    kind: DataUsageType,
    path: str,
    size: int,
    files: int,
    error: str | None = None,
) -> DataUsageItem:
    policy = POLICIES[kind]
    return DataUsageItem(
        key=item_key(location, kind),
        location=location,
        location_label=label,
        type=kind,
        path=path,
        size_bytes=size,
        file_count=files,
        level=policy.level,
        clearable=policy.level is not DataUsageLevel.PROTECTED and error is None,
        needs_idle_worker=policy.needs_idle_worker,
        error=error,
    )


async def active_task_ids(runtime: AppRuntime) -> set[int]:
    """排队中与执行中的任务 id: 它们的日志目录不动."""
    return await runtime.repo.list_task_ids(_ACTIVE_STATUSES)


@in_thread
def _scan_data_dir_sync(data_dir: Path, *, series_catalog: bool) -> tuple[list[DataUsageItem], list[str]]:
    """数据目录顶层条目 (``resources`` 除外); ``series_catalog`` 为真只数系列目录缓存, 否则数它以外的.

    另返回全部顶层类型的条目 key, 按它们在完整结果里的先后.
    """
    items: list[DataUsageItem] = []
    label = str(data_dir)

    def display(kind: DataUsageType) -> str:
        return f"{data_dir}{os.sep}{DISPLAY_NAMES[kind]}"

    groups = data_dir_groups(data_dir)
    for kind, paths in groups.items():
        if (kind is DataUsageType.SERIES_CATALOG_CACHE) is not series_catalog:
            continue
        size, files = files_usage(paths)
        if files == 0 and kind is not DataUsageType.DATABASE:
            continue
        if kind is DataUsageType.OTHER_DATA:
            shown = ", ".join(path.name for path in paths)
            path_text = f"{data_dir}{os.sep}{shown}"
        else:
            path_text = display(kind)
        items.append(make_item(location=DATA_LOCATION, label=label, kind=kind, path=path_text, size=size, files=files))
    return items, [item_key(DATA_LOCATION, kind) for kind in groups]


@in_thread
def _scan_resources_sync(
    data_dir: Path,
    rows: list[ResourceRef],
    live_urls: set[str],
    live_hashes: set[str],
) -> list[DataUsageItem]:
    scanned = scan_resources(data_dir / RESOURCES_DIRNAME, rows, live_urls, live_hashes)
    return [
        make_item(
            location=DATA_LOCATION,
            label=str(data_dir),
            kind=kind,
            path=f"{data_dir}{os.sep}{DISPLAY_NAMES[kind]}",
            size=size,
            files=files,
        )
        for kind, (size, files) in scanned.usage.items()
    ]


@in_thread
def _scan_app_logs_sync(log_dir: Path) -> list[DataUsageItem]:
    size, files = files_usage(log_files(log_dir))
    if not files:
        return []
    return [
        make_item(
            location=LOG_LOCATION,
            label=str(log_dir),
            kind=DataUsageType.APP_LOGS,
            path=f"{log_dir}{os.sep}app.log*, request.log*",
            size=size,
            files=files,
        )
    ]


def _task_dir_usage(
    path: Path, task_id: int, finished: dict[int, datetime | None], cache: TaskLogUsageCache
) -> tuple[int, int]:
    """(fork) 一个任务日志目录的占用; 结束够久的数一次就记住 (见 ``app/task_log_usage.py``)."""
    generation = cache.generation
    finished_at = finished.get(task_id)
    key = (finished_at, path.stat().st_mtime_ns)  # 数之前取: 数的途中有变化, 下次键对不上
    known = cache.get(task_id, key)
    if known is not None:
        return known
    newest: list[float] = []
    errors: list[OSError] = []
    size, files = walk_usage(path, on_file=lambda st: newest.append(st.st_mtime), on_error=errors.append)
    settled_before = time.time() - RECENT_GUARD_SECONDS
    if task_id not in finished:  # 没有数据库记录: 看目录里最新的文件
        settled = max(newest, default=key[1] / 1e9) < settled_before
    elif finished_at is None:
        settled = False
    else:  # 库里读出来的时间不带时区, 存的是 UTC
        aware = finished_at if finished_at.tzinfo else finished_at.replace(tzinfo=UTC)
        settled = aware.timestamp() < settled_before
    if settled and not errors:  # 有读不到的就不记, 下次再数
        cache.put(task_id, key, size, files, generation=generation)
    return size, files


@in_thread
def _scan_task_logs_sync(
    log_dir: Path, active: set[int], finished: dict[int, datetime | None], cache: TaskLogUsageCache
) -> list[DataUsageItem]:
    listed = task_log_dirs(log_dir)
    cache.retain(listed)
    task_size = 0
    task_files = 0
    for task_id, path in listed.items():
        if task_id in active:
            continue
        try:
            size, files = _task_dir_usage(path, task_id, finished, cache)
        except OSError:
            continue
        task_size += size
        task_files += files
    shared_size, shared_files = shared_config.usage(log_dir / TASKS_DIRNAME)  # (fork) 共用设置副本
    task_size += shared_size
    task_files += shared_files
    if not task_files:
        return []
    return [
        make_item(
            location=LOG_LOCATION,
            label=str(log_dir),
            kind=DataUsageType.TASK_LOGS,
            path=f"{log_dir}{os.sep}tasks",
            size=task_size,
            files=task_files,
        )
    ]


def _scan_library_sync(
    root: Path,
) -> tuple[list[tuple[DataUsageType, Path, int, int, DataSnapshot | None]], int | None]:
    """库根下两个保留目录的占用与所在磁盘剩余空间; 库根读不开时抛 ``OSError``."""
    if not stat.S_ISDIR(root.stat().st_mode):
        raise NotADirectoryError(f"库路径不是目录: {root}")
    found: list[tuple[DataUsageType, Path, int, int, DataSnapshot | None]] = []
    for name, kind in ((TRASH_DIRNAME, DataUsageType.LIBRARY_TRASH), (UNDO_DIRNAME, DataUsageType.LIBRARY_UNDO)):
        directory = root / name
        if not directory.is_dir():
            continue
        if kind is DataUsageType.LIBRARY_TRASH:  # (fork) 逐项记下, 清除只清用户看到过的
            entries = [
                TrashSeenEntry(name=n, size_bytes=s, file_count=f, stamp=stamp)
                for n, s, f, stamp in child_usages(directory)
            ]
            size = sum(entry.size_bytes for entry in entries)
            files = sum(entry.file_count for entry in entries)
            found.append((kind, directory, size, files, DataSnapshot(trash_entries=entries)))
        else:
            size, files = walk_usage(directory, strict=True)
            found.append((kind, directory, size, files, None))
    return found, disk_free(root)


async def _scan_library(
    lib: Library, timeout: float, reads: SharedReads
) -> tuple[list[DataUsageItem], DataUsageLocation]:
    assert lib.id is not None
    location = library_location(lib.id)
    root = Path(lib.path)
    error: str | None = None
    items: list[DataUsageItem] = []
    free: int | None = None
    try:
        # (fork) 网络盘没有响应时线程停不下来: 单独的线程, 超时放下, 同一路径不重复起.
        found, free = await reads.read(str(root), partial(_scan_library_sync, root), timeout=timeout)
        items = [
            make_item(location=location, label=lib.name, kind=kind, path=str(path), size=size, files=files).model_copy(
                update={"snapshot": snapshot}
            )
            for kind, path, size, files, snapshot in found
        ]
    except Stalled:
        error = f"扫描超时 ({timeout:g} 秒), 媒体库可能不可达"
    except OSError as exc:
        error = f"{type(exc).__name__}: {exc}"
    if error is not None:
        logger.warning("data usage library scan failed", library_id=lib.id, path=lib.path, error=error)
        items = [
            make_item(
                location=location,
                label=lib.name,
                kind=kind,
                path=str(root / name),
                size=0,
                files=0,
                error=error,
            )
            for name, kind in ((TRASH_DIRNAME, DataUsageType.LIBRARY_TRASH), (UNDO_DIRNAME, DataUsageType.LIBRARY_UNDO))
        ]
    where = DataUsageLocation(
        location=location,
        label=lib.name,
        path=lib.path,
        total_bytes=sum(item.size_bytes for item in items),
        free_bytes=free,
        error=error,
    )
    return items, where


@dataclass
class SharedScan:
    """(fork) 一次进行中的扫描与在等它的请求数."""

    task: asyncio.Task[DataUsageResponse]
    waiters: int = 0


async def shared_data_usage(
    runtime: AppRuntime, *, include_libraries: bool, part: DataUsagePart | None = None
) -> DataUsageResponse:
    """(fork) 同一时刻、``include_libraries`` 与 ``part`` 相同的请求共用一次扫描; 结束即丢, 不缓存结果.

    某个请求被取消不影响别的请求; 等它的请求全部取消了才取消扫描本身. 清除之后由 ``forget_scans`` 让新请求重扫.
    """
    scans = runtime.data_usage_scans
    wanted = (include_libraries, part)
    shared = scans.get(wanted)
    if shared is None or shared.task.done():
        task = asyncio.create_task(scan_data_usage(runtime, include_libraries=include_libraries, part=part))
        shared = scans[wanted] = SharedScan(task)
    shared.waiters += 1
    try:
        return await asyncio.shield(shared.task)
    finally:
        shared.waiters -= 1
        if shared.task.done() or not shared.waiters:
            shared.task.cancel()  # 已结束的不受影响
            if scans.get(wanted) is shared:
                del scans[wanted]


def previous_resources(runtime: AppRuntime) -> DataUsageResponse | None:
    """(fork) 上一次的资源那一块, 带统计时间; 数是旧的, 条目一律不可清. 还没统计过时为 ``None``."""
    last = runtime.data_usage_last.response
    if last is None:
        return None
    return last.model_copy(
        update={
            "items": [item.model_copy(update={"clearable": False}) for item in last.items],
            "running_tasks": runtime.running_task_count,
        }
    )


def forget_scans(runtime: AppRuntime) -> None:
    """(fork) 清除动过数据: 之后来的请求不再接清除之前开始的扫描 (在等的请求照常拿到结果), 上一次的结果也不再给."""
    last: LastResources | None = getattr(runtime, "data_usage_last", None)
    if last is not None:
        last.forget()
    scans: dict[tuple[bool, DataUsagePart | None], SharedScan] | None = getattr(runtime, "data_usage_scans", None)
    if scans:
        scans.clear()


@dataclass
class _PartScan:
    """(fork) 一块的扫描结果."""

    data: list[DataUsageItem] = field(default_factory=list)
    logs: list[DataUsageItem] = field(default_factory=list)
    order: list[str] = field(default_factory=list)


async def _scan_parts(
    scanners: dict[DataUsagePart, Callable[[], Awaitable[_PartScan]]], part: DataUsagePart | None
) -> dict[DataUsagePart, _PartScan]:
    """(fork) 要的几块同时算; 一块出错时其余取消并等它们收尾, 抛原来的异常 (已在线程里跑的那一段停不下来)."""
    wanted = list(DataUsagePart) if part is None else [part]

    async def run(name: DataUsagePart) -> _PartScan:
        return await scanners[name]()

    failed: Exception | None = None
    tasks: dict[DataUsagePart, asyncio.Task[_PartScan]] = {}
    try:
        async with asyncio.TaskGroup() as group:
            tasks = {name: group.create_task(run(name)) for name in wanted}
    except ExceptionGroup as errors:
        failed = errors.exceptions[0]
    if failed is not None:
        raise failed
    return {name: task.result() for name, task in tasks.items()}


async def scan_data_usage(
    runtime: AppRuntime,
    *,
    include_libraries: bool,
    part: DataUsagePart | None = None,
    library_timeout: float = LIBRARY_SCAN_TIMEOUT,
) -> DataUsageResponse:
    last = runtime.data_usage_last
    generation = last.generation
    started = datetime.now(UTC)  # (fork, Q510) 扫描开始时记: 扫的途中新增的不在能清的范围里
    resources_through = await runtime.resource_store.max_row_id()  # (fork, Q510)
    cold = runtime.config.cold
    data_dir = cold.data_dir
    log_dir = cold.log_dir

    async def scan_small() -> _PartScan:
        # (fork) 先记最新的撤销记录再数文件: 数的途中新增的不在这次能清的范围里.
        through_id, through_at = await runtime.repo.undo_watermark()
        watermark = DataSnapshot(undo=UndoWatermark(through_id=through_id, through_at=through_at))
        (items, order), logs = await asyncio.gather(
            _scan_data_dir_sync(data_dir, series_catalog=False), _scan_app_logs_sync(log_dir)
        )
        for item in items:
            if item.type is DataUsageType.UNDO_RECORDS:  # (fork)
                item.snapshot = watermark
        return _PartScan(data=items, logs=logs, order=order)

    async def scan_series_catalog() -> _PartScan:
        items, _ = await _scan_data_dir_sync(data_dir, series_catalog=True)
        return _PartScan(data=items)

    async def scan_resource_dir() -> _PartScan:
        (live_urls, live_hashes), rows = await asyncio.gather(
            collect_live_resource_refs(runtime.repo), runtime.resource_store.list_refs()
        )
        return _PartScan(data=await _scan_resources_sync(data_dir, rows, live_urls, live_hashes))

    async def scan_task_logs() -> _PartScan:
        active = await active_task_ids(runtime)
        finished = await runtime.repo.list_task_finish_times()
        return _PartScan(logs=await _scan_task_logs_sync(log_dir, active, finished, runtime.task_log_usage))

    scanned_parts = await _scan_parts(
        {
            DataUsagePart.SMALL: scan_small,
            DataUsagePart.SERIES_CATALOG: scan_series_catalog,
            DataUsagePart.RESOURCES: scan_resource_dir,
            DataUsagePart.TASK_LOGS: scan_task_logs,
        },
        part,
    )
    empty = _PartScan()
    small, series, resources, task_logs = (scanned_parts.get(name, empty) for name in DataUsagePart)
    rank = {key: index for index, key in enumerate(small.order)}
    top_level = sorted([*small.data, *series.data], key=lambda item: rank.get(item.key, len(rank)))
    data_items = [*top_level, *resources.data]
    log_items = [*small.logs, *task_logs.logs]
    items = [*data_items, *log_items]
    if not runtime.config.hot.backup.auto_cleanup:  # (fork) 暂不清理备份: 不给点
        for item in items:
            if item.type is DataUsageType.DATABASE_BACKUP:
                item.clearable = False
                item.level = DataUsageLevel.PROTECTED
    locations = [
        DataUsageLocation(
            location=DATA_LOCATION,
            label=str(data_dir),
            path=str(data_dir),
            total_bytes=sum(item.size_bytes for item in data_items),
            free_bytes=await asyncio.to_thread(disk_free, data_dir),
        ),
        DataUsageLocation(
            location=LOG_LOCATION,
            label=str(log_dir),
            path=str(log_dir),
            total_bytes=sum(item.size_bytes for item in log_items),
            free_bytes=await asyncio.to_thread(disk_free, log_dir),
        ),
    ]
    if include_libraries:
        libraries = [lib for lib in await runtime.repo.list_libraries() if lib.id is not None]
        scanned = await asyncio.gather(
            *(_scan_library(lib, library_timeout, runtime.library_reads) for lib in libraries)
        )
        for lib_items, where in scanned:
            items.extend(lib_items)
            locations.append(where)
    for item in items:  # (fork, Q510)
        if item.type in SEEN_THROUGH_TYPES:
            item.snapshot = DataSnapshot(through=started, resources_through_id=resources_through)
    response = DataUsageResponse(
        items=items,
        locations=locations,
        libraries_included=include_libraries,
        running_tasks=runtime.running_task_count,
        item_order=small.order if part is DataUsagePart.SMALL else None,
    )
    if part is DataUsagePart.RESOURCES and last.generation == generation:
        last.response = response.model_copy(update={"measured_at": datetime.now(UTC)})
    return response
