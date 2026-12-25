"""(fork) 任务因一时资源不够退回队列 (见 ``amane/transient.py``)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from sqlalchemy import func, or_
from sqlmodel import col, select

from ...transient import MARKERS, RESULT_KEY
from ..models import RESULT_REDO_KEY, RESULT_RETRIED_BY_KEY, Task, TaskLink, TaskStatus, TaskType
from ..task_group_context import user_request
from .base import RepositoryMixinBase

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from sqlalchemy.sql.elements import ColumnElement


def transient_due_clause() -> ColumnElement[bool]:
    """排队任务可以认领了: 没有「稍后再试」的记号, 或时刻已到."""
    not_before = func.json_extract(col(Task.result), f"$.{RESULT_KEY}.not_before")
    return or_(not_before.is_(None), not_before <= time.time())


def wake(task: Task) -> None:
    """用户提交的请求并进了这条排队任务: 不再等下一次自动重试的时刻, 次数从头算."""
    if not user_request.get() or task.status is not TaskStatus.QUEUED:
        return
    if (task.payload or {}).get("own_retry"):
        task.payload = {key: value for key, value in task.payload.items() if key != "own_retry"}
    if RESULT_KEY in (task.result or {}):
        task.result = {key: value for key, value in (task.result or {}).items() if key != RESULT_KEY} or None
        task.error = None


NFO_LAG_TYPES: frozenset[TaskType] = frozenset(
    {
        TaskType.FACET_DEDUP,
        TaskType.ACTOR_DUP_MERGE,
        TaskType.TAG_TRANSLATION_REPAIR,
        TaskType.TAG_TRANSLATE_LEFTOVER,
        TaskType.REVIEW_REJUDGE,
    }
)
"""(fork) 改库提交之后才排 NFO 同步 / 过期标记的类型: 半途没了再放回队列时, 重跑看不到已改的部分, 所以同时排一次全量过期检查."""


class TaskTransientRepoMixin(RepositoryMixinBase):
    if TYPE_CHECKING:

        def _notify_groups(self, group_ids: Iterable[int | None]) -> None: ...

        async def queue_outputs_stale_check(self, metadata_ids: Collection[int] | None = None) -> Task | None: ...

    async def defer_task(
        self, task_id: int, *, count: int, not_before: float, note: str, payload: dict | None = None
    ) -> bool:
        """``RUNNING → QUEUED``, 记下第几次与最早再认领时刻; 返回是否命中."""
        async with self._session() as session:
            current = await session.get(Task, task_id)
        if current is not None and current.type in NFO_LAG_TYPES:  # (fork) 先排检查再放回: 中途被杀下次还会再排
            await self.queue_outputs_stale_check()
        async with self._write_session() as session:
            task = await session.get(Task, task_id)
            if task is None or task.status is not TaskStatus.RUNNING:
                return False
            task.status = TaskStatus.QUEUED
            task.started_at = None
            task.error = note
            if payload is not None:  # 只重做没做成的部分
                task.payload = payload
            task.result = {**(task.result or {}), RESULT_KEY: {"count": count, "not_before": not_before}}
            session.add(task)
            await session.commit()
        return True

    async def create_retry_task(
        self, parent_id: int, payload: dict, *, count: int, not_before: float, note: str
    ) -> int | None:
        """父任务做完但有一部分没做成: 排一个只做那部分的后继, 到 ``not_before`` 才认领. 返回任务 id;
        同一对象已有活动任务时并进它 (返回 ``None``), 不另记重试状态."""
        from .tasks import _insert_tasks, _PendingTask  # tasks 反过来引本模块

        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            parent = await session.get(Task, parent_id)
            if parent is None:
                return None
            newest = (await session.exec(select(func.max(col(Task.id))))).one() or 0
            root = parent.root_task_id or parent_id
            pending = _PendingTask(parent.type, payload, parent.priority - 1, root, parent.group_id)
            child = (await _insert_tasks(session, [pending]))[0]
            if child.id is None or child.id <= newest:
                await session.commit()
                return None
            child.error = note
            child.result = {RESULT_KEY: {"count": count, "not_before": not_before}}
            parent.root_task_id = root
            if parent.result and RESULT_REDO_KEY in parent.result:  # 已排上自动重试, 不再给「重做失败项」
                parent.result = {k: v for k, v in parent.result.items() if k != RESULT_REDO_KEY}
            session.add(child)
            session.add(parent)
            session.add(TaskLink(parent_task_id=parent_id, child_task_id=child.id, key=f"retry:{count}"))
            await session.commit()
            group = child.group_id
        self._notify_groups([group])
        return child.id

    async def requeue_transient_failed(self, task_types: Iterable[TaskType]) -> int:
        """启动时补做: 以前因一时资源不够直接记了失败的任务, 原地放回队列, 每个只放一次.

        不动: 结果里已有 ``_transient`` 的 (走过新机制, 次数用完才失败)、已被重试过的、之后又建过同样任务的.
        返回放回的条数."""
        types = list(task_types)
        matches = or_(*(col(Task.error).contains(marker) for marker, _ in MARKERS))
        async with self._session() as session:  # (fork) 要补过期检查的先排好 (见 ``NFO_LAG_TYPES``)
            lagging = select(Task.id).where(
                col(Task.status) == TaskStatus.FAILED,
                col(Task.type).in_([t for t in types if t in NFO_LAG_TYPES]),
                matches,
            )
            found = (await session.exec(lagging.limit(1))).first()
        if found is not None:
            await self.queue_outputs_stale_check()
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
