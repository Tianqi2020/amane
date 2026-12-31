"""任务页的请求分组: 一次请求一行, 展开才看组内每部片."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ...db.models import TaskGroupKind, TaskGroupStatus, TaskType
from .tasks import TaskListItem


class TaskGroupCounts(BaseModel):
    """按状态的任务数."""

    queued: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0
    cancelled: int = 0
    """用户取消的任务, 单独计, 不算失败."""
    retried: int = 0
    """(fork) 已被新任务重试的失败任务, 单独计, 不算失败."""


class TaskGroupPhases(BaseModel):
    """分阶段计数: 刮削 / 整理 / 演员资料 / 其余 (扫描、清理等)."""

    scrape: TaskGroupCounts = Field(default_factory=TaskGroupCounts)
    organize: TaskGroupCounts = Field(default_factory=TaskGroupCounts)
    actor: TaskGroupCounts = Field(default_factory=TaskGroupCounts)
    other: TaskGroupCounts = Field(default_factory=TaskGroupCounts)


class TaskGroupTypeCount(BaseModel):  # (fork)
    """组里某一类任务还剩多少 (任务页按请求取消时按类型勾选)."""

    type: TaskType
    queued: int = 0
    running: int = 0


class TaskGroupItem(BaseModel):
    id: int
    kind: TaskGroupKind
    title: str = ""
    """对象名 (库名 / 计划名 / 数量); 来源文案由前端按 kind 本地化."""
    params: dict = Field(default_factory=dict)
    status: TaskGroupStatus
    created_at: datetime
    archived: bool = False  # (fork)
    """已清除 (归档): 只有 ``include_archived`` 列表里才会出现 (或归档后又有新任务时)."""
    total: int
    counts: TaskGroupCounts
    percent: int
    """(完成 + 失败) / 总数, 向下取整; 后继任务陆续派生, 总数会增长, 百分比可能回落."""
    phases: TaskGroupPhases
    eta_seconds: int | None = None
    """按该组最近完成速率估算; 样本不足或最近没有任务完成 (暂停 / 卡住) 时为空."""
    organize_waiting: bool = False
    """整理在等放行: 组内有排队的整理任务且 worker 暂停."""
    translation_failed: int = 0
    """组内翻译失败 (翻译服务出错, 影片仍是原文) 的刮削任务数."""
    rescue_failed: int = 0  # (fork)
    """组内记过未解决的兜底站失败的任务数 (任务分组里「兜底站失败」筛选)."""
    awaiting_review: int = 0
    """整理被身份审核 / 查重 / 系列文件夹审核拦下、仍待人工处理的审核数 (按拦下时记的组聚合)."""
    active_types: list[TaskGroupTypeCount] = Field(default_factory=list)  # (fork)
    """还有排队 / 运行中任务的类型, 剩余多的在前."""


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
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    group_ids: list[int] = Field(
        min_length=1, description="(fork) 只清这些 (用户看到的; 全部清除时先取 ``GET /task-groups/clear/scope``)"
    )
    include_failed: bool = Field(default=False, description="同时清掉失败的任务 (默认只清已完成与已取消的, 失败的留下)")


class TaskGroupClearScope(BaseModel):
    """(fork) 全部清除现在会涉及的分组."""

    group_ids: list[int]


class TaskGroupClearGroup(BaseModel):
    """一个组的清除结果 (任务数)."""

    group_id: int
    deleted: int = 0
    skipped_status: int = 0
    """状态不符而留下: 排队 / 运行中, 以及未勾含失败时的失败任务."""
    skipped_pending_descendants: int = 0
    """后续任务还没完成而留下."""
    skipped_failed_descendants: int = 0
    """后续任务有失败而留下."""
    skipped_other_group_descendants: int = 0
    """后续任务都已完成但在组外 (如被别的组共享), 为保住链根而留下; 不算失败."""
    skipped_retained: int = 0
    """来源库启用前的刮削类任务记录暂时保留 (补全来源库还没做过时, 要用它的各站结果补抓取时间), 批量清除时留下."""
    skipped_translation_failed: int = 0  # (fork)
    """翻译失败 (影片仍是原文) 的刮削任务, 批量清除时留下 (补译成功后它不再算失败, 才可清)."""
    removed: bool = False
    """组空了, 组行也删了."""
    archived: bool = False  # (fork)
    """组里只剩有意保留的任务, 组已归档 (任务与组行保留, 默认列表不再显示)."""


class TaskGroupClearResponse(BaseModel):
    cleared: int = 0
    """清空并删除的组数."""
    archived: int = 0  # (fork)
    """清除后只剩有意保留的任务而归档的组数 (默认列表不再显示)."""
    skipped: int = 0
    """仍有任务留下的组数 (不含归档的)."""
    deleted_tasks: int = 0
    skipped_status: int = 0
    skipped_pending_descendants: int = 0
    skipped_failed_descendants: int = 0
    skipped_other_group_descendants: int = 0
    skipped_retained: int = 0
    """刮削类任务暂时保留而留下的条数."""
    skipped_translation_failed: int = 0  # (fork)
    """翻译失败的刮削任务留下的条数."""
    note: str | None = None
    """有刮削类任务被保留时的一句说明."""
    groups: list[TaskGroupClearGroup] = Field(default_factory=list)
    """按组汇总 (只列有任务被处理或留下的组)."""


TaskGroupPhaseName = Literal["scrape", "organize", "actor", "other"]
