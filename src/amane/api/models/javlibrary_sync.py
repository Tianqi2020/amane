"""JavLibrary 状态同步 (fork) 的接口模型."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from ...db import TaskStatus
from ...handlers import JavlibrarySyncResult
from ...javlibrary_sync.diffs import DiffAction, DiffCategory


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
    cron: str = Field(description="定时同步的 cron (本机时间)")
    running: bool = Field(description="有同步任务在排队或运行")
    held: bool = Field(default=False, description="排着队但被挡住, 没有在跑")
    write_locked: bool = Field(
        description="写接口参数还没实测核对 (硬闸 FAVORITE_TYPE_VERIFIED 为假): 同步只读不写, 界面开关禁用"
    )
    test_mode: bool = Field(description="测试模式开着: 写外部账号不进测试模式记账, 无法一键还原 (只提示, 不拒绝运行)")
    ledger_total: int = Field(description="账本里的片数 (同步碰过的片)")
    wanted_count: int = Field(description="账号想要清单的条数")
    cloud_read_at: datetime | None = Field(description="账号三份清单最后一次读完的时间; 空 = 还没读过账号")
    emby_configured: bool = Field(description="媒体服务器已启用 (可以读播放记录)")
    diff_total: int | None = Field(description="还没决定的差异条数 (不含忽略过的); 同步任务在跑时不算, 为空")
    pending_total: int = Field(description="已决定、等同步任务写账号的条数")
    last_run: JavlibrarySyncLastRun | None = Field(default=None, description="最近一次同步任务")
    last_emby: JavlibrarySyncLastRun | None = Field(default=None, description="最近一次单独读 Emby 播放记录的任务")


class JavlibrarySyncRunResponse(BaseModel):
    task_id: int = Field(description="提交的 JAVLIBRARY_SYNC 任务 id")


class MarkFlags(BaseModel):
    owned: bool
    watched: bool
    wanted: bool


class DiffItem(BaseModel):
    number: str
    category: DiffCategory
    local: MarkFlags
    cloud: MarkFlags
    title: str | None = None
    video_code: str | None = Field(default=None, description="JavLibrary 站内编号")
    url: str | None = Field(default=None, description="账号站点的详情页地址")
    notes: list[str] = Field(
        description="辅助信息 (不参与判定): metadata_only / discarded / pack_uploaded / deleted_marked / ledger_written"
    )
    skipped: bool = Field(description="以前选过忽略")
    actions: list[DiffAction] = Field(description="这一类能选的动作")


class AccountWriteCounts(BaseModel):
    """「全部差异 + 本地同步到账号」会在账号上改的部数 (不受类别筛选影响)."""

    owned_add: int
    watched_add: int
    wanted_add: int
    watched_remove: int
    wanted_remove: int


class DiffListResponse(BaseModel):
    cloud_read_at: datetime | None = Field(description="空 = 还没读过账号, 此时没有差异可比")
    items: list[DiffItem]
    total: int = Field(description="当前筛选下的条数")
    counts: dict[DiffCategory, int] = Field(description="各类的条数")
    actionable: dict[DiffCategory, int] = Field(description="各类里批量决定会作用到的条数 (不含忽略过的)")
    clearable_watched: int = Field(
        description="只在本地的「看过」里「云端→本地」清得掉的条数 (不含忽略过的与来自 Emby 的; 确认框用)"
    )
    pending_total: int = Field(description="已决定、等同步任务写账号的条数")
    pending_writes: int = Field(description="其中要做的写入数: 同一部的同一种写入合成一个 (待执行区块按它列行)")
    sync_all: AccountWriteCounts = Field(description="对全部差异选「本地同步到账号」会改什么 (确认框用)")
    snapshots: dict[str, str] = Field(
        description="整类 (键为类别) 与全部 (键 ``all``) 批量决定要带回的清单版本 (``DecisionRequest.seen``)"
    )


class DecisionRef(BaseModel):
    number: str
    category: DiffCategory


class DecisionRequest(BaseModel):
    """三选一: ``items`` (逐条), ``category`` (整类), ``all`` (全部)."""

    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    action: DiffAction
    items: list[DecisionRef] | None = Field(default=None, min_length=1)
    category: DiffCategory | None = None
    all: bool = False
    seen: str | None = Field(
        default=None,
        description="整类 / 全部时必填: 用户看到的清单版本 (``DiffListResponse.snapshots``); 之后清单变了返回 409",
    )


class DecisionResponse(BaseModel):
    batch_id: str | None = Field(description="这一批的编号; 一条都没记时为空")
    recorded: int
    pending: int = Field(description="其中要写账号、等下次同步任务执行的条数")
    not_applicable: int = Field(description="动作用不上或已经不是差异、没有记录的条数")


class HistoryGroupBy(StrEnum):
    MOVIE = "movie"
    BATCH = "batch"
    DAY = "day"


class DecisionItem(BaseModel):
    id: int
    batch_id: str
    number: str
    category: DiffCategory
    action: DiffAction
    decided_at: datetime
    status: str = Field(description="pending / done / failed / skipped")
    error: str | None = Field(default=None, description="失败或未写的原因类别")
    finished_at: datetime | None = None
    write: str | None = Field(default=None, description="要写账号的哪一项 (如 owned:add); 不写账号的为空")


class DecisionGroup(BaseModel):
    key: str = Field(description="按片为番号, 按次为批次编号, 按天为 YYYY-MM-DD")
    decided_at: datetime = Field(description="组里最新的决定时间")
    items: list[DecisionItem]


class DecisionHistoryResponse(BaseModel):
    groups: list[DecisionGroup]
    total: int = Field(description="组数")
    pending_total: int


class HistoryDeleteRequest(BaseModel):
    """三选一: ``ids``, ``group`` + ``keys`` (整组), ``all``. 清掉记录后下次会再问; 清掉待执行的等于取消."""

    ids: list[int] | None = Field(default=None, min_length=1)
    group: HistoryGroupBy | None = None
    keys: list[str] | None = Field(default=None, min_length=1)
    tz_offset: int = Field(default=0, ge=-1440, le=1440, description="本地时间比 UTC 快的分钟数 (按天分组用)")
    all: bool = False


class HistoryDeleteResponse(BaseModel):
    removed: int


class WantedItem(BaseModel):
    number: str
    video_code: str = Field(description="JavLibrary 站内编号 (详情页 /cn/?v=<编号>)")
    url: str = Field(description="详情页地址")
    first_seen_at: datetime = Field(description="首次在想要清单里看到的时间 (站点不给加入时间, 以首次同步看到为准)")


class WantedListResponse(BaseModel):
    items: list[WantedItem]
    total: int
