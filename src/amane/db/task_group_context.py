"""当前任务所属的请求分组 (进程内上下文).

worker 为每个任务设置它, 使 handler 内直接入队的任务 (整理、审核重试等) 无需逐处传参就落在同一组.
归属最终仍写进 ``tasks.group_id`` 列; 上下文只是入队时的缺省来源, 不参与任何按任务号的推断.
"""

from contextvars import ContextVar
from typing import Protocol

current_group_id: ContextVar[int | None] = ContextVar("amane_current_task_group_id", default=None)


class _HasGroup(Protocol):
    group_id: int | None


def stamp_group(review: _HasGroup) -> None:
    """拦下文件的审核行记下当前任务所在的组 (任务页按组聚合「等审核」, 放行后的整理回到此组); 不在任务里则保留原值."""
    group_id = current_group_id.get()
    if group_id is not None:
        review.group_id = group_id
