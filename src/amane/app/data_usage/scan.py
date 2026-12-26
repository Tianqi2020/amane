"""数据管理的只读扫描: 数据目录、日志目录与各媒体库的占用."""

from __future__ import annotations

import asyncio
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ...db.models import Library, TaskStatus
from ...handlers.file import collect_live_resource_refs
from ...library.rules import TRASH_DIRNAME, UNDO_DIRNAME
from ...utils.threads import in_thread
from .fs import disk_free, files_usage, walk_usage
from .models import (
    DATA_LOCATION,
    LOG_LOCATION,
    POLICIES,
    DataUsageItem,
    DataUsageLevel,
    DataUsageLocation,
    DataUsageResponse,
    DataUsageType,
    item_key,
    library_location,
)
from .scope import DISPLAY_NAMES, RESOURCES_DIRNAME, data_dir_groups, log_files, scan_resources, task_log_dirs

if TYPE_CHECKING:
    from ...media.resource_store import ResourceRef
    from ..runtime import AppRuntime

logger = structlog.get_logger()

LIBRARY_SCAN_TIMEOUT = 30.0
"""单个媒体库的扫描时限 (秒); 库在 NAS 上且不可达时不拖住整个接口."""

_ACTIVE_STATUSES = (TaskStatus.QUEUED, TaskStatus.RUNNING)
_TASK_LIST_LIMIT = 1_000_000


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
    tasks = await runtime.repo.list_tasks(statuses=_ACTIVE_STATUSES, limit=_TASK_LIST_LIMIT)
    return {task.id for task in tasks if task.id is not None}


@in_thread
def _scan_data_dir_sync(
    data_dir: Path,
    rows: list[ResourceRef],
    live_urls: set[str],
    live_hashes: set[str],
) -> list[DataUsageItem]:
    items: list[DataUsageItem] = []
    label = str(data_dir)

    def display(kind: DataUsageType) -> str:
        return f"{data_dir}{os.sep}{DISPLAY_NAMES[kind]}"

    for kind, paths in data_dir_groups(data_dir).items():
        size, files = files_usage(paths)
        if files == 0 and kind is not DataUsageType.DATABASE:
            continue
        if kind is DataUsageType.OTHER_DATA:
            shown = ", ".join(path.name for path in paths)
            path_text = f"{data_dir}{os.sep}{shown}"
        else:
            path_text = display(kind)
        items.append(make_item(location=DATA_LOCATION, label=label, kind=kind, path=path_text, size=size, files=files))

    resources_dir = data_dir / RESOURCES_DIRNAME
    scanned = scan_resources(resources_dir, rows, live_urls, live_hashes)
    for kind, (size, files) in scanned.usage.items():
        items.append(
            make_item(location=DATA_LOCATION, label=label, kind=kind, path=display(kind), size=size, files=files)
        )
    return items


@in_thread
def _scan_log_dir_sync(log_dir: Path, active: set[int]) -> list[DataUsageItem]:
    label = str(log_dir)
    items: list[DataUsageItem] = []
    size, files = files_usage(log_files(log_dir))
    if files:
        items.append(
            make_item(
                location=LOG_LOCATION,
                label=label,
                kind=DataUsageType.APP_LOGS,
                path=f"{log_dir}{os.sep}app.log*, request.log*",
                size=size,
                files=files,
            )
        )
    task_size, task_files = files_usage(
        [path for task_id, path in task_log_dirs(log_dir).items() if task_id not in active]
    )
    if task_files:
        items.append(
            make_item(
                location=LOG_LOCATION,
                label=label,
                kind=DataUsageType.TASK_LOGS,
                path=f"{log_dir}{os.sep}tasks",
                size=task_size,
                files=task_files,
            )
        )
    return items


@in_thread
def _scan_library_sync(root: Path) -> tuple[list[tuple[DataUsageType, Path, int, int]], int | None]:
    """库根下两个保留目录的占用与所在磁盘剩余空间; 库根读不开时抛 ``OSError``."""
    if not stat.S_ISDIR(root.stat().st_mode):
        raise NotADirectoryError(f"库路径不是目录: {root}")
    found: list[tuple[DataUsageType, Path, int, int]] = []
    for name, kind in ((TRASH_DIRNAME, DataUsageType.LIBRARY_TRASH), (UNDO_DIRNAME, DataUsageType.LIBRARY_UNDO)):
        directory = root / name
        if not directory.is_dir():
            continue
        size, files = walk_usage(directory, strict=True)
        found.append((kind, directory, size, files))
    return found, disk_free(root)


async def _scan_library(lib: Library, timeout: float) -> tuple[list[DataUsageItem], DataUsageLocation]:
    assert lib.id is not None
    location = library_location(lib.id)
    root = Path(lib.path)
    error: str | None = None
    items: list[DataUsageItem] = []
    free: int | None = None
    try:
        found, free = await asyncio.wait_for(_scan_library_sync(root), timeout=timeout)
        items = [
            make_item(location=location, label=lib.name, kind=kind, path=str(path), size=size, files=files)
            for kind, path, size, files in found
        ]
    except TimeoutError:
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


async def shared_data_usage(runtime: AppRuntime, *, include_libraries: bool) -> DataUsageResponse:
    """(fork) 同一时刻、``include_libraries`` 相同的请求共用一次扫描; 结束即丢, 不缓存结果.

    某个请求被取消不影响别的请求; 等它的请求全部取消了才取消扫描本身. 清除之后由 ``forget_scans`` 让新请求重扫.
    """
    scans = runtime.data_usage_scans
    shared = scans.get(include_libraries)
    if shared is None or shared.task.done():
        task = asyncio.create_task(scan_data_usage(runtime, include_libraries=include_libraries))
        shared = scans[include_libraries] = SharedScan(task)
    shared.waiters += 1
    try:
        return await asyncio.shield(shared.task)
    finally:
        shared.waiters -= 1
        if shared.task.done() or not shared.waiters:
            shared.task.cancel()  # 已结束的不受影响
            if scans.get(include_libraries) is shared:
                del scans[include_libraries]


def forget_scans(runtime: AppRuntime) -> None:
    """(fork) 清除动过数据: 之后来的请求不再接清除之前开始的扫描 (在等的请求照常拿到结果)."""
    scans: dict[bool, SharedScan] | None = getattr(runtime, "data_usage_scans", None)
    if scans:
        scans.clear()


async def scan_data_usage(
    runtime: AppRuntime, *, include_libraries: bool, library_timeout: float = LIBRARY_SCAN_TIMEOUT
) -> DataUsageResponse:
    cold = runtime.config.cold
    data_dir = cold.data_dir
    log_dir = cold.log_dir

    async def scan_data() -> list[DataUsageItem]:
        (live_urls, live_hashes), resources = await asyncio.gather(
            collect_live_resource_refs(runtime.repo), runtime.resource_store.list_refs()
        )
        return await _scan_data_dir_sync(data_dir, resources, live_urls, live_hashes)

    async def scan_logs() -> list[DataUsageItem]:
        return await _scan_log_dir_sync(log_dir, await active_task_ids(runtime))

    data_items, log_items = await asyncio.gather(scan_data(), scan_logs())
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
        scanned = await asyncio.gather(*(_scan_library(lib, library_timeout) for lib in libraries))
        for lib_items, where in scanned:
            items.extend(lib_items)
            locations.append(where)
    return DataUsageResponse(
        items=items,
        locations=locations,
        libraries_included=include_libraries,
        running_tasks=runtime.running_task_count,
    )
