"""(fork) 任务因一时资源不够退回队列 (见 ``amane/transient.py``)."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_
from sqlmodel import col, select

from ... import failures
from ...task_warnings import RESULT_KEY as WARNINGS_KEY
from ...transient import MARKERS, RESULT_KEY
from ..models import RESULT_REDO_KEY, RESULT_RETRIED_BY_KEY, Task, TaskLink, TaskStatus, TaskType
from ..task_group_context import is_user_request
from .base import RepositoryMixinBase

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping
    from datetime import datetime

    from sqlalchemy.sql.elements import ColumnElement


def _same_task(task_type: TaskType, payload: Mapping[str, Any] | None) -> tuple[TaskType, str]:
    """类型和载荷都相同的算同样的任务."""
    return task_type, repr(sorted((payload or {}).items()))


def transient_due_clause() -> ColumnElement[bool]:
    """排队任务可以认领了: 没有「稍后再试」的记号, 或时刻已到."""
    not_before = func.json_extract(col(Task.result), f"$.{RESULT_KEY}.not_before")
    return or_(not_before.is_(None), not_before <= time.time())


def wake(task: Task) -> None:
    """用户提交的请求并进了这条排队任务: 不再等下一次自动重试的时刻, 次数从头算."""
    if not is_user_request() or task.status is not TaskStatus.QUEUED:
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


ORGANIZE_TRIGGERS: dict[TaskType, str] = {TaskType.NFO_FIELD_SYNC: "reorganize"}
"""(fork) 任务类型 -> 载荷里打开后会引出整理的字段. 整理只由用户本人发起: 不是用户按键的放回一律经 ``without_organize``."""
ORGANIZE_DROPPED_KEY = "_organize_dropped"
"""(fork) 载荷里的记号: 放回时去掉过整理. 告警栏在进程内, 启动时按它补说一次."""


def without_organize(task_type: TaskType, payload: Mapping[str, object] | None, *, mark: bool = True) -> dict | None:
    """载荷开着会引出整理的字段时返回去掉它的新载荷, 否则 ``None``. ``mark``: 留记号供告警补说 (自动放回用)."""
    field = ORGANIZE_TRIGGERS.get(task_type)
    if field is None or not payload or not payload.get(field):
        return None
    dropped = {**payload, field: False}
    return {**dropped, ORGANIZE_DROPPED_KEY: True} if mark else dropped


def announce_organize_dropped(task_id: int, payload: Mapping[str, object]) -> None:
    """告警栏: 哪次改名、多少部片还没按新名字整理."""
    renames = payload.get("renames")
    named = "、".join(
        f"{r.get('old') or '(加回)'}→{r.get('new') or '(删除)'}"
        for r in (renames if isinstance(renames, list) else [])
        if isinstance(r, dict)
    )
    ids = payload.get("metadata_ids")
    films = len(ids) if isinstance(ids, list) else 0
    failures.item(
        "organize_dropped",
        task_id,
        "有 {n} 个改名同步是自动续做的, 没有顺带整理",
        f"任务 #{task_id}: {films} 部片还没按新名字整理, 改名 {named}",
        hint="软件不会自己整理; 要按新名字挪文件夹, 请自己在页面上对这些影片点「整理」",
    )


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
            dropped = without_organize(task.type, task.payload)  # (fork) 自动再试不带整理
            if dropped is not None:
                task.payload = dropped
            task.result = {**(task.result or {}), RESULT_KEY: {"count": count, "not_before": not_before}}
            session.add(task)
            await session.commit()
        if dropped is not None:
            announce_organize_dropped(task_id, dropped)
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
            dropped = without_organize(parent.type, payload)  # (fork) 自动再试不带整理
            pending = _PendingTask(parent.type, dropped or payload, parent.priority - 1, root, parent.group_id)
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
        if dropped is not None:
            announce_organize_dropped(child.id, dropped)
        self._notify_groups([group])
        return child.id

    async def requeue_transient_failed(
        self, task_types: Iterable[TaskType], *, leave: Callable[[Task], bool] | None = None
    ) -> int:
        """启动时补做: 以前因一时资源不够直接记了失败的任务, 原地放回队列, 每个只放一次.

        不动: 结果里已有 ``_transient`` 的 (走过新机制, 次数用完才失败)、已被重试过的、之后又建过同样任务的.
        ``leave`` 对本来要放回的任务返回真时原样不动.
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
                key = _same_task(task_type, payload)
                newest[key] = max(newest.get(key, 0), int(task_id or 0))
            groups: set[int | None] = set()
            told: list[tuple[int, dict]] = []
            count = 0
            for task in candidates:
                if newest.get(_same_task(task.type, task.payload), 0) > (task.id or 0):
                    continue
                if leave is not None and leave(task):
                    continue
                task.status = TaskStatus.QUEUED
                task.started_at = None
                task.finished_at = None
                task.error = None
                task.result = {RESULT_KEY: {"count": 0, "not_before": 0}}
                if (dropped := without_organize(task.type, task.payload)) is not None:  # (fork)
                    task.payload = dropped
                    told.append((task.id or 0, dropped))
                session.add(task)
                groups.add(task.group_id)
                count += 1
            await session.commit()
        for task_id, payload in told:
            announce_organize_dropped(task_id, payload)
        self._notify_groups(groups)
        return count

    async def list_interrupted_tasks(self, markers: Collection[str], since: datetime) -> list[Task]:
        """(fork) 错误以 ``markers`` 之一开头、``since`` 之后结束 (或没记结束时刻) 的失败任务, 新的在前."""
        async with self._session() as session:
            stmt = (
                select(Task)
                .where(
                    col(Task.status) == TaskStatus.FAILED,
                    col(Task.type).in_(list(TaskType)),
                    or_(*(col(Task.error).startswith(marker, autoescape=True) for marker in markers)),
                    or_(col(Task.finished_at).is_(None), col(Task.finished_at) >= since),
                )
                .order_by(col(Task.created_at).desc(), col(Task.id).desc())
            )
            return list((await session.exec(stmt)).all())

    async def reword_task_warnings(self, task_id: int, old: str, new: str) -> None:
        """(fork) 已落库的「完成但有问题」里把 ``old`` 换成 ``new``."""
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            task = await session.get(Task, task_id)
            if task is None or not task.result or not (items := task.result.get(WARNINGS_KEY)):
                return
            reworded = [{**item, "reason": str(item.get("reason", "")).replace(old, new)} for item in items]
            task.result = {**task.result, WARNINGS_KEY: reworded}
            session.add(task)
            await session.commit()

    async def done_again_later(self, tasks: Collection[Task]) -> set[int]:
        """(fork) ``tasks`` 里哪些之后又提交过同样的任务 (类型和载荷都相同) 并且做完了."""
        if not tasks:
            return set()
        async with self._session() as session:
            later = (
                await session.exec(
                    select(col(Task.id), col(Task.type), col(Task.payload)).where(
                        col(Task.id) > min(t.id or 0 for t in tasks),
                        col(Task.type).in_({t.type for t in tasks}),
                        col(Task.status) == TaskStatus.DONE,
                    )
                )
            ).all()
        newest: dict[tuple[TaskType, str], int] = {}
        for task_id, task_type, payload in later:
            key = _same_task(task_type, payload)
            newest[key] = max(newest.get(key, 0), int(task_id or 0))
        return {t.id for t in tasks if t.id is not None and newest.get(_same_task(t.type, t.payload), 0) > t.id}

    async def organize_dropped_tasks(self, since: datetime) -> list[Task]:
        """(fork) 放回时去掉过整理、还没做完或 ``since`` 之后做完的任务."""
        async with self._session() as session:
            stmt = select(Task).where(
                col(Task.type).in_(ORGANIZE_TRIGGERS),
                func.json_extract(col(Task.payload), f"$.{ORGANIZE_DROPPED_KEY}") == 1,
                or_(col(Task.finished_at).is_(None), col(Task.finished_at) >= since),
            )
            return list((await session.exec(stmt)).all())
