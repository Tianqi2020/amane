"""当前任务所属的请求分组 (进程内上下文).

worker 为每个任务设置它, 使 handler 内直接入队的任务 (整理、审核重试等) 无需逐处传参就落在同一组.
归属最终仍写进 ``tasks.group_id`` 列; 上下文只是入队时的缺省来源, 不参与任何按任务号的推断.
"""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol

current_group_id: ContextVar[int | None] = ContextVar("amane_current_task_group_id", default=None)


system_origin: ContextVar[bool] = ContextVar("amane_task_system_origin", default=False)
"""为真时, 没有显式分组、也不在任务里入队的任务归当天的「系统任务」组而不是手动的「零散任务」组."""


@contextmanager
def as_system_origin() -> Generator[None]:
    """定时 / 系统自动排任务的循环用它包住入队调用 (见 ``system_origin``)."""
    token = system_origin.set(True)
    try:
        yield
    finally:
        system_origin.reset(token)


class _HasGroup(Protocol):
    group_id: int | None


def stamp_group(review: _HasGroup) -> None:
    """拦下文件的审核行记下当前任务所在的组 (任务页按组聚合「等审核」, 放行后的整理回到此组); 不在任务里则保留原值."""
    group_id = current_group_id.get()
    if group_id is not None:
        review.group_id = group_id
