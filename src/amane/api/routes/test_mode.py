"""测试模式: 账本状态、全部撤回、保留改动并清空. 记账与撤回的实现见 ``library/journal.py`` / ``library/undo.py``."""

import asyncio
from contextlib import AsyncExitStack

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import TaskStatus, TaskType
from ...handlers import TestModeUndoPayload
from ...handlers.test_mode import entry_library
from ...library.journal import get_journal
from ...library.undo import commit_journal, undo_roots, undo_storage_bytes
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models import (
    TestModeCommitResponse,
    TestModeLibraryCount,
    TestModeStatusResponse,
    TestModeUndoResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/test-mode", tags=["test-mode"])

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)
_BLOCKS_COMMIT = (TaskType.TEST_MODE_UNDO, TaskType.ORGANIZE, TaskType.DELETE)


@router.get("")
async def get_test_mode(repo: RepoDep, config: ConfigDep) -> TestModeStatusResponse:
    journal = get_journal()
    entries = await asyncio.to_thread(journal.effective_entries)
    libraries = await repo.list_libraries()
    names = {lib.id: lib.name for lib in libraries}
    counts: dict[int | None, int] = {}
    for entry in entries:
        key = entry_library(entry, libraries)
        counts[key] = counts.get(key, 0) + 1
    storage = await asyncio.to_thread(undo_storage_bytes, undo_roots(entries))
    running = await repo.list_tasks(statuses=_ACTIVE, task_types=(TaskType.TEST_MODE_UNDO,), limit=1)
    return TestModeStatusResponse(
        enabled=config.hot.test_mode.enabled,
        entries=len(entries),
        libraries=[
            TestModeLibraryCount(library_id=key, library_name=names.get(key), entries=count)
            for key, count in sorted(counts.items(), key=lambda item: (item[0] is None, item[0] or 0))
        ],
        storage_bytes=storage,
        undo_running=bool(running),
    )


@router.post("/undo", status_code=202)
async def undo_test_mode(repo: RepoDep) -> TestModeUndoResponse:
    """提交撤回任务; 同时只允许一个排队或运行."""
    if await repo.list_tasks(statuses=_ACTIVE, task_types=(TaskType.TEST_MODE_UNDO,), limit=1):
        raise HTTPException(status_code=409, detail="已有撤回任务在排队或运行")
    if not await asyncio.to_thread(get_journal().effective_entries):
        raise HTTPException(status_code=409, detail="没有可撤回的记录")
    task = await repo.create_task(task_type=TaskType.TEST_MODE_UNDO, payload=TestModeUndoPayload())
    assert task.id is not None
    logger.info("test mode undo submitted", task_id=task.id)
    return TestModeUndoResponse(task_id=task.id)


@router.post("/commit")
async def commit_test_mode(repo: RepoDep, runtime: RuntimeDep) -> TestModeCommitResponse:
    """保留改动并清空记录: 永久删除各存放处里的原文件与账本, 不可恢复."""
    if await repo.list_tasks(statuses=_ACTIVE, task_types=_BLOCKS_COMMIT, limit=1):
        raise HTTPException(status_code=409, detail="撤回或整理 / 删除任务在排队或运行, 暂不能清空记录")
    libraries = await repo.list_libraries()
    async with AsyncExitStack() as stack:
        # 持有全部库锁: 清空期间整理与删除不会开始.
        for lib_id in sorted(lib.id for lib in libraries if lib.id is not None):
            await stack.enter_async_context(await runtime.library_locks.get(lib_id))
        try:
            result = await asyncio.to_thread(commit_journal, get_journal())
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"清空失败, 记录已保留: {exc}") from exc
    logger.info("test mode committed", removed_stores=result.removed_stores, orphans=len(result.orphans))
    return TestModeCommitResponse(removed_stores=result.removed_stores, orphans=result.orphans)
