"""批量刮削结束后自动排查重任务 (fork, 台账 Q210): 判断「一个请求分组是不是刚做完一批刮削」并一次性排队.

判断与排队在同一个 ``BEGIN IMMEDIATE`` 事务里, 靠分组参数里的 ``post_dedup`` 标记保证每个分组只触发一次
(进程重启、多个 worker 同时收到分组通知都不会重复排). 触发的任务进「零散任务」组, 不回到被触发的分组:
否则它们结束时分组又「刚做完」, 会无限循环. 触发条件与排哪些任务由 ``scheduler/post_batch_dedup.py`` 决定.
"""

from collections.abc import Sequence

from sqlalchemy import func, update
from sqlmodel import col, select

from ..models import Task, TaskGroup, TaskGroupKind, TaskStatus, TaskType
from .base import RepositoryMixinBase, acquire_write_lock
from .tasks import _ACTIVE_STATUSES, _insert_tasks, _loose_group_id, _payload_dict, _PendingTask

POST_DEDUP_KEY = "post_dedup"
"""分组参数里的标记: 已为这个分组排过 (或判定无需排) 自动查重."""

BATCH_TASK_TYPES = (TaskType.SCRAPE, TaskType.ACTOR_SCRAPE, TaskType.REFRESH)
"""算「批量刮削」的任务类型: 这些任务做完会新建 / 改动导演与演员实体."""

_SKIP_KINDS = (TaskGroupKind.LOOSE, TaskGroupKind.HISTORY)


class PostBatchDedupRepoMixin(RepositoryMixinBase):
    async def queue_post_batch_dedup(
        self, group_id: int, min_tasks: int, wanted: Sequence[tuple[TaskType, dict[str, object]]]
    ) -> list[Task]:
        """分组 ``group_id`` 已没有排队 / 运行中的任务、做完的刮削类任务不少于 ``min_tasks``、还没排过自动查重时, 排 ``wanted``.

        返回新建的任务 (没排返回空表). 同类型同载荷已有排队 / 运行中的不重复排. 满足前两条才写标记: 分组还没做完时不动它.
        """
        async with self._write_session() as session:
            await acquire_write_lock(session)
            group = await session.get(TaskGroup, group_id)
            if group is None or group.kind in _SKIP_KINDS or (group.params or {}).get(POST_DEDUP_KEY):
                return []
            active = (
                await session.exec(
                    select(col(Task.id))
                    .where(col(Task.group_id) == group_id, col(Task.status).in_(_ACTIVE_STATUSES))
                    .limit(1)
                )
            ).first()
            if active is not None:
                return []
            finished = (
                await session.exec(
                    select(func.count())
                    .select_from(Task)
                    .where(
                        col(Task.group_id) == group_id,
                        col(Task.type).in_(BATCH_TASK_TYPES),
                        col(Task.status) == TaskStatus.DONE,
                    )
                )
            ).one()
            if finished < min_tasks:
                return []
            # 整体替换 params (JSON 列), 不用 json_set: 与其它写 params 的路径同一种写法.
            await session.exec(
                update(TaskGroup)
                .where(col(TaskGroup.id) == group_id)
                .values(params={**(group.params or {}), POST_DEDUP_KEY: True})
            )
            pending: list[_PendingTask] = []
            target_group = await _loose_group_id(session)
            for task_type, payload in wanted:
                body = _payload_dict(payload)
                running = (
                    await session.exec(
                        select(col(Task.payload)).where(
                            col(Task.type) == task_type, col(Task.status).in_(_ACTIVE_STATUSES)
                        )
                    )
                ).all()
                if any(existing == body for existing in running):
                    continue
                pending.append(_PendingTask(task_type, body, 0, None, target_group))
            created = await _insert_tasks(session, pending)
            await session.commit()
        if created:
            self._notify_groups([target_group])
        return created
