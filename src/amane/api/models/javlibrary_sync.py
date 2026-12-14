"""JavLibrary 状态同步 (fork) 的接口模型."""

from datetime import datetime

from pydantic import BaseModel, Field

from ...db import TaskStatus
from ...handlers import JavlibrarySyncResult


class JavlibrarySyncLastRun(BaseModel):
    task_id: int
    status: TaskStatus
    finished_at: datetime | None = None
    error: str | None = Field(default=None, description="失败原因 (已脱敏的中文说明)")
    result: JavlibrarySyncResult | None = Field(
        default=None, description="任务结果; 中途失败的任务可能只有已完成的部分"
    )


class JavlibrarySyncStatus(BaseModel):
    enabled: bool = Field(description="总开关")
    include_deleted: bool | None = Field(description="删掉的片是否一并从账号撤标记; 空 = 未决定")
    cron: str = Field(description="定时同步的 cron (本机时间)")
    running: bool = Field(description="有同步任务在排队或运行")
    write_locked: bool = Field(
        description="写接口参数还没实测核对 (硬闸 FAVORITE_TYPE_VERIFIED 为假): 同步只读不写, 界面开关禁用"
    )
    test_mode: bool = Field(description="测试模式开着: 写外部账号不进测试模式记账, 无法一键还原 (只提示, 不拒绝运行)")
    delete_spike: int = Field(
        description="删除刹车: 本次要撤标记的「删掉的片」超过 max(20, 账本行数的 5%) 且没确认过时的部数; 没有为 0"
    )
    ledger_total: int = Field(description="账本里的片数 (同步碰过的片)")
    pending_add: int = Field(
        description="估计还要加的标记数 (按账本里我们最后写入的状态与片库现状比, 不联网; 实际以下次同步读到的账号现状为准)"
    )
    pending_remove: int = Field(description="估计还要撤的标记数 (同上)")
    deleted_total: int = Field(description="已删 (有删除归档)、账本里还记着标记的片数")
    deleted_pending: int = Field(description="删掉的片里待用户决定的片数: 仅当「删掉的片」未决定时有值, 否则为 0")
    wanted_count: int = Field(description="想要清单的条数")
    last_run: JavlibrarySyncLastRun | None = Field(default=None, description="最近一次同步任务")


class JavlibrarySyncRunResponse(BaseModel):
    task_id: int = Field(description="提交的 JAVLIBRARY_SYNC 任务 id")


class IncludeDeletedRequest(BaseModel):
    value: bool = Field(description="真: 片库里删掉的片也撤掉账号上的标记; 假: 不动")


class WantedItem(BaseModel):
    number: str
    video_code: str = Field(description="JavLibrary 站内编号 (详情页 /cn/?v=<编号>)")
    url: str = Field(description="详情页地址")
    first_seen_at: datetime = Field(description="首次在想要清单里看到的时间 (站点不给加入时间, 以首次同步看到为准)")


class WantedListResponse(BaseModel):
    items: list[WantedItem]
    total: int
