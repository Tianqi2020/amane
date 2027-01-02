"""加入下载 (fork) 的接口模型. 不含 cookie / 页面原文; JavLibrary 错误只给类别名."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from ...enums import ForumQuality
from .cloud115_jobs import Cloud115JobItem

DownloadStatus = Literal["active", "canceled", "done"]
DownloadKind = Literal["download", "redownload"]
DownloadStateName = Literal["pending", "has_links", "not_found"]
SearchPhaseName = Literal["listed", "scheduled", "searching", "finished"]
JlWantState = Literal[
    "none",
    "pending_add",
    "writing",
    "added",
    "preexisting",
    "pending_remove",
    "removed",
    "not_on_site",
    "failed",
]


class DownloadBrief(BaseModel):
    """一部片的下载请求摘要 (卡片角标 / 按钮用)."""

    status: DownloadStatus = Field(description="active 进行中 / canceled 已取消 / done 片库里出现了视频")
    kind: DownloadKind = Field(description="download 没有这部片 / redownload 弃置过, 重新下载 (角标「重下」)")
    state: DownloadStateName | None = Field(
        default=None,
        description="进行中时的显示状态: pending 待下载 / has_links 有链接 / not_found 没找到; 非进行中为空",
    )
    phase: SearchPhaseName | None = Field(
        default=None,
        description="论坛搜索阶段: listed 只在列表里 / scheduled 已交给论坛 (等定时或马上开始排队) / searching 搜索中 / finished 搜索结束",
    )
    link_count: int = Field(default=0, description="视频来源的链接条数 (不含外挂字幕文件; 重复的只算一条)")
    has_subtitle_file: bool = False
    best_quality: ForumQuality | None = Field(default=None, description="视频链接所在帖子标题里最高的清晰度")
    target_met: bool = Field(default=False, description="已抽出的链接是否达到停止条件 (设置 → 论坛下载)")
    next_search_at: datetime | None = None
    last_searched_at: datetime | None = None
    jl_state: JlWantState = Field(description="JavLibrary「我想要」写入状态")
    jl_error: str | None = Field(default=None, description="最近一次失败的类别名")
    jl_next_at: datetime | None = Field(default=None, description="下次尝试写 / 撤的时间")


class DownloadItem(DownloadBrief):
    number: str
    title: str | None = None
    metadata_id: int | None = None
    source: str
    search_mode: Literal["listed", "scheduled"]
    discarded: bool = Field(default=False, description="片库里这部片已弃置")
    in_library: bool = Field(default=False, description="片库里有这部片的视频")
    on_cloud115: bool = Field(default=False, description="115 上已有这部片的视频或压缩包 (只看盘点的结果)")
    transfer: Cloud115JobItem | None = Field(
        default=None, description="这次请求以来最近一次云下载或取回 (取消了的不算)"
    )
    created_at: datetime | None = None
    done_at: datetime | None = None
    canceled_at: datetime | None = None


class DownloadForumInfo(BaseModel):
    enabled: bool = Field(description="论坛总开关 (定时任务也受它控制)")
    cron: str = Field(description="定时搜索的 cron")
    cron_local: bool = Field(description="cron 按本机时间写; 否则按 UTC")
    next_auto_run: datetime | None = Field(default=None, description="下次定时任务时间; 总开关关着为空")
    running: bool = Field(description="有论坛任务在排队或运行")
    login_state: str = Field(description="论坛登录状态 (logged_in / logged_out / needs_verify / unknown)")


class DownloadListResponse(BaseModel):
    items: list[DownloadItem]
    total: int
    counts: dict[str, int] = Field(description="各状态的请求数 (active / canceled / done)")
    forum: DownloadForumInfo


class DownloadAddRequest(BaseModel):
    numbers: list[str] = Field(min_length=1, max_length=200)
    source: Literal["series", "alerts", "meta", "list", "wanted"] = "series"


class DownloadNumbersRequest(BaseModel):
    numbers: list[str] = Field(min_length=1, max_length=200)


class DownloadStartRequest(BaseModel):
    numbers: list[str] = Field(min_length=1, max_length=200)
    mode: Literal["now", "schedule"] = Field(
        description="now 马上开始 (另排一个只搜这些番号的论坛任务) / schedule 加入定时任务"
    )


class DownloadActionResult(BaseModel):
    number: str
    result: str = Field(
        description="added / already / in_library (片库里已有视频, 用弃置) / archived (弃置了且 115 上有存档, 用撤销弃置) / on_cloud (没弃置, 115 上有视频或压缩包) / canceled / not_active / scheduled / listed"
    )


class DownloadActionResponse(BaseModel):
    results: list[DownloadActionResult]
    task_id: int | None = Field(default=None, description="马上开始时提交的论坛任务 id")


class DownloadByNumberResponse(BaseModel):
    number: str
    discarded: bool
    in_library: bool
    archived: bool = Field(default=False, description="弃置了且 115 上有存档: 算已拥有, 不能加入下载 (用撤销弃置取回)")
    cloud_only: bool = Field(
        default=False, description="没弃置, 库里没有视频而 115 上有视频或压缩包: 算已拥有, 不能加入下载"
    )
    download: DownloadBrief | None = None
