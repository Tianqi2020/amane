"""测试模式: 账本状态、全部撤回、保留改动并清空. 记账与撤回的实现见 ``library/journal.py`` / ``library/undo.py``."""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import TaskStatus, TaskType
from ...handlers import TestModeUndoPayload
from ...handlers.test_mode import entry_library
from ...library.journal import get_journal
from ...library.undo import clear_residues, commit_journal, find_residues, undo_roots, undo_storage_bytes
from ...scheduler.interactive import interactive_priority  # (fork) 交互任务提档
from ...utils.settle import settle_before_cancel
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models import (
    TestModeClearResiduesRequest,
    TestModeClearResiduesResponse,
    TestModeCommitResponse,
    TestModeLibraryCount,
    TestModeResidue,
    TestModeSeenRequest,
    TestModeStatusResponse,
    TestModeUndoResponse,
)
from ..support.queued_held import queued_held  # (fork)
from ..support.seen import STALE

logger = structlog.get_logger()

router = APIRouter(prefix="/test-mode", tags=["test-mode"])

_ACTIVE = (TaskStatus.QUEUED, TaskStatus.RUNNING)
_BLOCKS_COMMIT = (
    TaskType.TEST_MODE_UNDO,
    TaskType.FILE_MARKS,  # (fork)
    TaskType.ORGANIZE,
    TaskType.DELETE,
    TaskType.LEGACY_CLEANUP,
    TaskType.DISCARD_MOVIE_NFO,
    TaskType.DISCARD_DATA_PACK,  # (fork)
    TaskType.TRANSCODE_REPLACE,  # (fork)
)
_BLOCKS_UNDO = (
    TaskType.ORGANIZE,
    TaskType.FILE_MARKS,  # (fork)
    TaskType.SCRAPE,
    TaskType.RESCRAPE,
    TaskType.DELETE,
    TaskType.REFRESH,
    TaskType.LEGACY_CLEANUP,
    TaskType.DISCARD_MOVIE_NFO,
    TaskType.DISCARD_DATA_PACK,  # (fork)
    TaskType.TRANSCODE_REPLACE,  # (fork)
)


@router.get("")
async def get_test_mode(repo: RepoDep, config: ConfigDep, runtime: RuntimeDep) -> TestModeStatusResponse:  # (fork)
    journal = get_journal()
    entries = await asyncio.to_thread(journal.effective_entries)
    libraries = await repo.list_libraries()
    names = {lib.id: lib.name for lib in libraries}
    counts: dict[int | None, int] = {}
    for entry in entries:
        key = entry_library(entry, libraries)
        counts[key] = counts.get(key, 0) + 1
    storage = await asyncio.to_thread(undo_storage_bytes, undo_roots(entries))
    # 残留要对照账本的全部条目 (含明确失败的), 与清除接口用同一个范围.
    all_entries = await asyncio.to_thread(journal.entries)
    residues = await asyncio.to_thread(find_residues, [Path(r) for lib in libraries for r in lib.roots], all_entries)
    running = await repo.list_tasks(statuses=_ACTIVE, task_types=(TaskType.TEST_MODE_UNDO,), limit=1)
    return TestModeStatusResponse(
        enabled=config.hot.test_mode.enabled,
        entries=len(entries),
        through_seq=max((e.seq for e in entries), default=0),  # (fork)
        libraries=[
            TestModeLibraryCount(library_id=key, library_name=names.get(key), entries=count)
            for key, count in sorted(counts.items(), key=lambda item: (item[0] is None, item[0] or 0))
        ],
        storage_bytes=storage,
        undo_running=bool(running),
        undo_held=queued_held(running, runtime, config),  # (fork)
        residues=[TestModeResidue(path=str(r.path), bytes=r.bytes) for r in residues],
    )


@router.post("/undo", status_code=202)
async def undo_test_mode(req: TestModeSeenRequest, repo: RepoDep, config: ConfigDep) -> TestModeUndoResponse:
    """提交撤回任务; 同时只允许一个排队或运行."""
    if await repo.list_tasks(statuses=_ACTIVE, task_types=(TaskType.TEST_MODE_UNDO,), limit=1):
        raise HTTPException(status_code=409, detail="已有撤回任务在排队或运行")
    # 排队中的整理 / 刮削 / 删除 / 刷新会在撤回期间或之后动同一批文件 (例如撤回刚挪回的文件又被整理走), 先暂停或清空队列.
    if await repo.list_tasks(statuses=_ACTIVE, task_types=_BLOCKS_UNDO, limit=1):
        raise HTTPException(
            status_code=409,
            detail="有整理 / 刮削 / 删除 / 刷新 / 更新文件标记任务在排队或运行, 请先暂停或清空任务队列再撤回",
        )
    entries = await asyncio.to_thread(get_journal().effective_entries)
    if not entries:
        raise HTTPException(status_code=409, detail="没有可撤回的记录")
    if max(e.seq for e in entries) > req.through_seq:  # (fork)
        raise HTTPException(status_code=409, detail=STALE)
    task = await repo.create_task(
        task_type=TaskType.TEST_MODE_UNDO,
        payload=TestModeUndoPayload(through_seq=req.through_seq),
        priority=interactive_priority(config.hot, TaskType.TEST_MODE_UNDO),  # (fork) 交互任务提档
    )
    assert task.id is not None
    logger.info("test mode undo submitted", task_id=task.id)
    return TestModeUndoResponse(task_id=task.id)


@router.post("/commit")
async def commit_test_mode(req: TestModeSeenRequest, repo: RepoDep, runtime: RuntimeDep) -> TestModeCommitResponse:
    """保留改动并清空记录: 永久删除各存放处里的原文件与账本, 不可恢复."""
    if await repo.list_tasks(statuses=_ACTIVE, task_types=_BLOCKS_COMMIT, limit=1):
        raise HTTPException(status_code=409, detail="撤回或整理 / 删除 / 更新文件标记任务在排队或运行, 暂不能清空记录")
    libraries = await repo.list_libraries()
    async with AsyncExitStack() as stack:
        # 持有全部库锁: 清空期间整理与删除不会开始.
        for lib_id in sorted(lib.id for lib in libraries if lib.id is not None):
            await stack.enter_async_context(await runtime.library_locks.get(lib_id))
        entries = await asyncio.to_thread(get_journal().effective_entries)  # (fork) 锁内复核
        if max((e.seq for e in entries), default=0) > req.through_seq:
            raise HTTPException(status_code=409, detail=STALE)
        try:
            result = await settle_before_cancel(asyncio.to_thread(commit_journal, get_journal(), req.through_seq))
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"清空失败, 记录已保留: {exc}") from exc
    logger.info("test mode committed", removed_stores=result.removed_stores, orphans=len(result.orphans))
    return TestModeCommitResponse(removed_stores=result.removed_stores, orphans=result.orphans)


@router.post("/clear-residues")
async def clear_test_mode_residues(
    req: TestModeClearResiduesRequest, repo: RepoDep, runtime: RuntimeDep
) -> TestModeClearResiduesResponse:
    """永久删除 ``.amane_undo`` 里账本没记的存放目录 (清空记录时没删净的残留), 不可恢复."""
    if await repo.list_tasks(statuses=_ACTIVE, task_types=_BLOCKS_COMMIT, limit=1):
        raise HTTPException(status_code=409, detail="撤回或整理 / 删除 / 更新文件标记任务在排队或运行, 暂不能清除残留")
    libraries = await repo.list_libraries()
    async with AsyncExitStack() as stack:
        for lib_id in sorted(lib.id for lib in libraries if lib.id is not None):
            await stack.enter_async_context(await runtime.library_locks.get(lib_id))
        entries = await asyncio.to_thread(get_journal().entries)
        residues = await asyncio.to_thread(find_residues, [Path(r) for lib in libraries for r in lib.roots], entries)
        listed = set(req.paths)  # (fork) 只删界面上列出过、现在仍是残留的
        residues = [item for item in residues if str(item.path) in listed]
        result = await settle_before_cancel(asyncio.to_thread(clear_residues, residues))
    logger.info("test mode residues cleared", removed=result.removed, failed=len(result.failed))
    return TestModeClearResiduesResponse(removed=result.removed, failed=result.failed)
