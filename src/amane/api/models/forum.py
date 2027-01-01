"""论坛下载 (fork) 的接口模型. 不含用户名、密码与 cookie 值."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from ...db import TaskStatus
from ...enums import ForumPostOrder, ForumQuality, ForumSource
from ...forum.state import LoginStatus
from ...handlers import ForumBoardQuota, ForumSearchResult
from .site_cookies import LoginWindowResponse


class ForumLoginInfo(BaseModel):
    state: LoginStatus = Field(description="程序最后一次看到的登录结论: 已登录 / 未登录 / 需要重新验证 / 未知")
    last_login_at: float | None = Field(default=None, description="最近一次在登录窗口里登录成功的时间 (unix 秒)")
    window: LoginWindowResponse = Field(description="登录窗口的状态")


class ForumLastRun(BaseModel):
    task_id: int
    status: TaskStatus
    finished_at: datetime | None = None
    error: str | None = Field(default=None, description="失败原因 (已脱敏的中文说明)")
    result: ForumSearchResult | None = Field(default=None, description="任务结果; 中途失败的任务可能只有已完成的部分")


class ForumTrackingCounts(BaseModel):
    total: int
    active: int = Field(description="还在找的 (有下次搜索时间且没找到)")
    found: int


class ForumStatus(BaseModel):
    enabled: bool = Field(description="总开关")
    running: bool = Field(description="有论坛任务在排队或运行")
    held: bool = Field(default=False, description="排着队但被挡住, 没有在跑")
    browser_busy: bool = Field(description="浏览器配置目录正被占用 (登录窗口开着或任务在跑)")
    login: ForumLoginInfo
    boards: list[ForumBoardQuota] = Field(description="各板块今日次数 (取最近一次读到的)")
    boards_read_at: datetime | None = Field(default=None, description="上面这份次数读取的时间")
    reset_at: datetime | None = Field(default=None, description="站方次数的下次重置时间 (北京时间 0 点)")
    next_auto_run: datetime | None = Field(default=None, description="下次定时任务的时间 (总开关关着为空)")
    retry_at: datetime | None = Field(
        default=None, description="因用户在用电脑 / 锁屏而推迟的搜索的下次重试时刻 (没有推迟为空)"
    )
    tracking: ForumTrackingCounts
    last_run: ForumLastRun | None = None


class ForumRunResponse(BaseModel):
    task_id: int = Field(description="提交的 FORUM_SEARCH 任务 id")


class ForumTrackingItem(BaseModel):
    number: str
    origin: str = Field(
        description="wanted = JavLibrary「想要」清单同步来的; manual = 手动添加; download = 下载列表交来的 (在下载列表里取消)"
    )
    release_date: str | None = Field(default=None, description="片库里的发售日 (没有为空)")
    next_search_at: datetime | None = Field(default=None, description="下次搜索时间; 空 = 不再搜索")
    last_searched_at: datetime | None = None
    stop_after: datetime | None = None
    found: bool
    last_result: str | None = Field(default=None, description="最近一次搜索的结果类别")


class ForumTrackingList(BaseModel):
    items: list[ForumTrackingItem]
    total: int


class ForumTrackingAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    numbers: list[str] = Field(min_length=1, max_length=200)
    search_now: bool = Field(default=True, description="立刻排一个搜索任务 (总开关开着且没有别的论坛任务在排队时)")


class ForumTrackingAddResponse(BaseModel):
    added: int
    task_id: int | None = Field(default=None, description="排了搜索任务时的任务 id; 没排 (总开关关着或已有任务) 为空")


class ForumLinkPost(BaseModel):
    resource_id: str
    board_name: str | None = None
    title: str | None = None


class ForumLinkVolume(BaseModel):
    index: int = Field(description="第几卷")
    total: int = Field(description="同一帖里同组分卷看得到的最大序号")
    missing: list[int] = Field(default_factory=list, description="1 到 total 之间帖子里没给的卷号 (缺卷, 解压不出来)")
    guessed: bool = Field(
        default=False, description="链接里看不出文件名, 是照同帖另一组条数相同的分卷按次序推的 (可能是分卷)"
    )


class ForumLinkItem(BaseModel):
    id: int
    source: ForumSource
    value: str = Field(
        description="链接; baidu_qr 时是图片路径 (用 image 接口取图), subtitle 时是字幕文件路径 (用 file 接口下载)"
    )
    extract_code: str | None = None
    unzip_password: str | None = None
    decoded_url: str | None = Field(
        default=None,
        description="baidu_qr: 从二维码图片里解出的分享链接 (pan.baidu.com / yun.baidu.com; 只当文本, 不请求); 解不出为空, 界面照旧只显示图片",
    )
    decoded_code: str | None = Field(default=None, description="baidu_qr: 二维码链接里 pwd 参数带的提取码")
    resource_id: str
    title: str | None = None
    board_name: str | None = None
    created_at: datetime | None = None
    has_subtitle: bool = Field(default=False, description="这条链接所在的帖子带外挂字幕文件")
    quality: ForumQuality = Field(description="这条链接所在帖子标题里标出的清晰度 (没有标记为 unknown)")
    suggested_filename: str | None = Field(
        default=None,
        description="字幕条目: 下载时建议的文件名 (片库有这个番号的影片时是它的视频文件名 + 字幕后缀, 否则是规范番号 + 后缀)",
    )
    also_in: list[ForumLinkPost] = Field(
        default_factory=list,
        description="同一条链接 (来源、内容、提取码、解压密码都相同) 也出现在这些别的帖子里",
    )
    volume: ForumLinkVolume | None = Field(default=None, description="能从文件名认出是分卷压缩包时: 第几卷 / 共几卷")
    together: int | None = Field(
        default=None,
        description="看不出文件名的 1fichier 链接: 同帖共几条, 可能需要全部下载 (只有一条或推得出第几卷时为空)",
    )


class ForumLinkGroup(BaseModel):
    number: str
    has_subtitle: bool = Field(default=False, description="这个番号有带外挂字幕文件的帖子")
    links: list[ForumLinkItem]


class ForumLinksResponse(BaseModel):
    items: list[ForumLinkGroup]
    total: int = Field(description="符合条件的番号总数")
    link_total: int = Field(description="符合条件的全部番号实际列出的链接条数 (合并重复之后)")
    priority: list[ForumSource] = Field(description="当前的来源优先级 (设置里的顺序)")
    post_order: ForumPostOrder = Field(description="当前的帖子顺序 (设置 forum.post_order)")
