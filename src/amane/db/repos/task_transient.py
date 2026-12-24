"""(fork) 任务因一时资源不够退回队列 (见 ``amane/transient.py``)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from sqlalchemy import func, or_
from sqlmodel import col, select

from ...transient import MARKERS, RESULT_KEY
from ..models import RESULT_RETRIED_BY_KEY, Task, TaskStatus, TaskType
from .base import RepositoryMixinBase

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.sql.elements import ColumnElement


def transient_due_clause() -> ColumnElement[bool]:
    """排队任务可以认领了: 没有「稍后再试」的记号, 或时刻已到."""
    not_before = func.json_extract(col(Task.result), f"$.{RESULT_KEY}.not_before")
    return or_(not_before.is_(None), not_before <= time.time())


class TaskTransientRepoMixin(RepositoryMixinBase):
    async def defer_task(self, task_id: int, *, count: int, not_before: float, note: str) -> bool:
        """``RUNNING → QUEUED``, 记下第几次与最早再认领时刻; 返回是否命中."""
        async with self._write_session() as session:
            task = await session.get(Task, task_id)
            if task is None or task.status is not TaskStatus.RUNNING:
                return False
            task.status = TaskStatus.QUEUED
            task.started_at = None
            task.error = note
            task.result = {**(task.result or {}), RESULT_KEY: {"count": count, "not_before": not_before}}
            session.add(task)
            await session.commit()
        return True

    async def requeue_transient_failed(self, task_types: Iterable[TaskType]) -> int:
        """启动时补做: 以前因一时资源不够直接记了失败的任务, 原地放回队列, 每个只放一次.

        不动: 结果里已有 ``_transient`` 的 (走过新机制, 次数用完才失败)、已被重试过的、之后又建过同样任务的.
        返回放回的条数."""
        types = list(task_types)
        matches = or_(*(col(Task.error).contains(marker) for marker, _ in MARKERS))
        async with self._write_session() as session:
            rows = (
                await session.exec(
                    select(Task).where(col(Task.status) == TaskStatus.FAILED, col(Task.type).in_(types), matches)
                )
            ).all()
            candidates = [t for t in rows if not {RESULT_KEY, RESULT_RETRIED_BY_KEY} & set(t.result or {})]
            if not candidates:
                return 0
            oldest = min(t.id for t in candidates if t.id is not None)
            later = (
                await session.exec(
                    select(col(Task.id), col(Task.type), col(Task.payload)).where(
                        col(Task.id) > oldest, col(Task.type).in_({t.type for t in candidates})
                    )
                )
            ).all()
            newest: dict[tuple[TaskType, str], int] = {}
            for task_id, task_type, payload in later:
                key = (task_type, repr(sorted((payload or {}).items())))
                newest[key] = max(newest.get(key, 0), int(task_id or 0))
            groups: set[int | None] = set()
            count = 0
            for task in candidates:
                if newest.get((task.type, repr(sorted((task.payload or {}).items()))), 0) > (task.id or 0):
                    continue
                task.status = TaskStatus.QUEUED
                task.started_at = None
                task.finished_at = None
                task.error = None
                task.result = {RESULT_KEY: {"count": 0, "not_before": 0}}
                session.add(task)
                groups.add(task.group_id)
                count += 1
            await session.commit()
        self._notify_groups(groups)
        return count
