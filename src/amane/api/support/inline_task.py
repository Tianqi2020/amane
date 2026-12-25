"""(fork) 先在请求里算, 超过时限转成后台任务 (Q222).

``asyncio.wait`` 等计算任务: 时限内算完直接返回值; 超时就建一条 RUNNING 任务行返回任务号, 同一个计算接着跑, 算完写回这行 —
已算的部分不丢, 不占 worker 工作位, 也不受任务类型互斥影响. 相同 ``key`` 的请求在算完并写回前并入同一个计算.

行的终态只从 RUNNING 改 (``complete_task`` / ``fail_task``): 用户取消后不会被改回. 关闭时 ``cancel_inline_tasks`` 取消计算,
残留的 RUNNING 行由中断清扫标失败.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog

from ...db.models import TaskStatus
from ...events import EventType
from ...secret_scrub import scrub_text

if TYPE_CHECKING:
    from pydantic import BaseModel

    from ...db.models import Task, TaskType
    from ...db.repository import Repository
    from ...events import EventBus

__all__ = ["cancel_inline_tasks", "run_inline"]

logger = structlog.get_logger()


@dataclass(eq=False)
class _Run[T]:
    compute: asyncio.Task[T]
    row: asyncio.Task[Task] | None = None
    """超时后建任务行; ``None`` = 还没超时."""


_runs: dict[tuple[Repository, Hashable], _Run[Any]] = {}
_live: dict[asyncio.Task[Any], Repository] = {}
"""强引用: 请求返回后这些协程还要接着跑."""


def _spawn[T](repo: Repository, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    task = asyncio.create_task(coro)
    _live[task] = repo

    def _done(finished: asyncio.Task[T]) -> None:
        _live.pop(finished, None)
        if not finished.cancelled():
            finished.exception()  # 没人等的计算出错时不报「异常没取走」; 该记的在 _write_back / 请求里记

    task.add_done_callback(_done)
    return task


def _forget(slot: tuple[Repository, Hashable], run: _Run[Any]) -> None:
    if _runs.get(slot) is run:
        del _runs[slot]


async def run_inline[T](
    repo: Repository,
    event_bus: EventBus,
    *,
    key: Hashable,
    seconds: float,
    compute: Callable[[], Coroutine[Any, Any, T]],
    task_type: TaskType,
    payload: BaseModel,
    priority: int,
    result: Callable[[T, int], BaseModel],
) -> tuple[T, None] | tuple[None, int]:
    """返回 ``(值, None)`` (时限内算完, 计算的异常原样抛出) 或 ``(None, 任务号)`` (已转后台, 结果由 ``result`` 写进任务行)."""
    slot = (repo, key)
    run: _Run[T] | None = _runs.get(slot)
    if run is not None and run.row is not None and run.row.done() and not run.row.cancelled():
        row = await repo.get_task(_task_id(run.row.result()))
        if row is None or row.status != TaskStatus.RUNNING:
            run = None  # 那条任务被取消 / 已结束: 不并入, 重新算
    if run is None:
        run = _Run(_spawn(repo, compute()))
        _runs[slot] = run
        first = run
        run.compute.add_done_callback(lambda _: _forget(slot, first) if first.row is None else None)
    done, _ = await asyncio.wait({run.compute}, timeout=seconds)
    if done:
        return run.compute.result(), None
    if run.row is None:
        run.row = _spawn(repo, repo.create_running_task(task_type, payload, priority))
        _spawn(repo, _write_back(repo, event_bus, slot, run, run.row, result))
    return None, _task_id(await asyncio.shield(run.row))


def _task_id(task: Task) -> int:
    assert task.id is not None
    return task.id


async def _write_back[T](
    repo: Repository,
    event_bus: EventBus,
    slot: tuple[Repository, Hashable],
    run: _Run[T],
    row: asyncio.Task[Task],
    result: Callable[[T, int], BaseModel],
) -> None:
    try:
        task = await row
        task_id = _task_id(task)
        event: dict[str, object] = {"task_id": task_id, "type": str(task.type)}
        await event_bus.emit(EventType.TASK_STARTED, event)
        try:
            value = await run.compute
            if await repo.complete_task(task_id, result(value, task_id).model_dump(mode="json")):
                await event_bus.emit(EventType.TASK_COMPLETED, event)
        except Exception as exc:
            error = scrub_text(str(exc))
            logger.exception("inline task failed", task_id=task_id, error=error)
            if await repo.fail_task(task_id, error=error):
                await event_bus.emit(EventType.TASK_FAILED, {**event, "error": error})
        repo.notify_task_group(task.group_id)
    finally:
        _forget(slot, run)


async def cancel_inline_tasks(repo: Repository) -> None:
    """关闭时调用: 取消这个库上还在算的请求内计算并等它们退出."""
    pending = [task for task, owner in _live.items() if owner is repo]
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
