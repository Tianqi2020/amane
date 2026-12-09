"""当前任务所属的请求分组 (进程内上下文).

worker 为每个任务设置它, 使 handler 内直接入队的任务 (整理、审核重试等) 无需逐处传参就落在同一组.
归属最终仍写进 ``tasks.group_id`` 列; 上下文只是入队时的缺省来源, 不参与任何按任务号的推断.
"""

from contextvars import ContextVar

current_group_id: ContextVar[int | None] = ContextVar("amane_current_task_group_id", default=None)
