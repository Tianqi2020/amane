"""任务页的请求分组: 一次请求一行, 展开才看组内每部片."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from ...db.models import TaskGroupKind, TaskGroupStatus
from .tasks import TaskListItem


class TaskGroupCounts(BaseModel):
    """按状态的任务数."""

    queued: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0


class TaskGroupPhases(BaseModel):
    """分阶段计数: 刮削 / 整理 / 演员资料 / 其余 (扫描、清理等)."""

    scrape: TaskGroupCounts = Field(default_factory=TaskGroupCounts)
    organize: TaskGroupCounts = Field(default_factory=TaskGroupCounts)
    actor: TaskGroupCounts = Field(default_factory=TaskGroupCounts)
    other: TaskGroupCounts = Field(default_factory=TaskGroupCounts)


class TaskGroupItem(BaseModel):
    id: int
    kind: TaskGroupKind
    title: str = ""
    """对象名 (库名 / 计划名 / 数量); 来源文案由前端按 kind 本地化."""
    params: dict = Field(default_factory=dict)
    status: TaskGroupStatus
    created_at: datetime
    total: int
    counts: TaskGroupCounts
    percent: int
    """(完成 + 失败) / 总数, 向下取整; 后继任务陆续派生, 总数会增长, 百分比可能回落."""
    phases: TaskGroupPhases
    eta_seconds: int | None = None
    """按该组最近完成速率估算; 样本不足或最近没有任务完成 (暂停 / 卡住) 时为空."""
    organize_waiting: bool = False
    """组内有排队的整理任务且 worker 暂停: 整理在等放行."""


class TaskGroupListResponse(BaseModel):
    items: list[TaskGroupItem]
    total: int
    worker_paused: bool = False


class TaskGroupTaskListResponse(BaseModel):
    items: list[TaskListItem]
    total: int


class TaskOverviewResponse(BaseModel):
    """全局还剩多少 (排队 + 运行中)."""

    scrape: int = 0
    organize: int = 0
    actor: int = 0
    active_groups: int = 0
    worker_paused: bool = False


class TaskGroupClearRequest(BaseModel):
    group_ids: list[int] | None = Field(default=None, description="None = 全部分组")
    include_failed: bool = Field(default=False, description="含失败任务的组也算「完成」")


class TaskGroupClearResponse(BaseModel):
    cleared: int = 0
    """清掉的组数."""
    skipped: int = 0
    """跳过的组数: 仍有排队 / 运行中 (或失败) 的任务, 或组内有任务因后继在组外而没能删除."""
    deleted_tasks: int = 0


TaskGroupPhaseName = Literal["scrape", "organize", "actor", "other"]
