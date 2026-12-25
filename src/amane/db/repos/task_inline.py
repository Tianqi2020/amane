"""(fork) 请求里直接算、超时后才建的任务行 (``api/support/inline_task.py``, Q222)."""

from pydantic import BaseModel

from ..models import Task, TaskStatus, TaskType
from ..repo_types import _utcnow
from .tasks import TasksRepoMixin, _insert_tasks, _payload_dict, _PendingTask, _resolve_group_id


class InlineTasksRepoMixin(TasksRepoMixin):
    async def create_running_task(
        self, task_type: TaskType, payload: dict[str, object] | BaseModel, priority: int = 0
    ) -> Task:
        """建一条状态直接是 RUNNING 的任务行: 计算已经在请求进程里跑着, worker 不认领它, 由发起方写回终态.

        插入与改状态在同一事务, worker 看不到排队状态. 进程退出时残留的行由 ``recover_interrupted_tasks`` 收尾."""
        async with self._write_session() as session:
            connection = await session.connection()
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            group = await _resolve_group_id(session, None)
            (task,) = await _insert_tasks(
                session, [_PendingTask(task_type, _payload_dict(payload), priority, None, group)]
            )
            task.status = TaskStatus.RUNNING
            task.started_at = _utcnow()
            session.add(task)
            await session.commit()
        self._notify_groups([group])
        return task

    def notify_task_group(self, group_id: int | None) -> None:
        """这类任务的终态不经 worker, 分组计数的推送由写回方触发."""
        self._notify_groups([group_id])
