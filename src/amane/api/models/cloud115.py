"""115 网盘整理 (fork) 的接口模型."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from ...cloud115.api import Cloud115LoginApp, Cloud115QrStatus
from ...cloud115.classify import Cloud115Category
from ...cloud115.plan import Cloud115PlanKind
from ...db import TaskStatus
from ...db.cloud115_models import Cloud115OpKind, Cloud115OpReason, Cloud115OpStatus
from ...handlers import Cloud115ApplyResult, Cloud115ScanResult


class Cloud115Login(BaseModel):
    user_id: str
    user_name: str | None = None
    app: Cloud115LoginApp = Field(description="登录时绑定的登录位")
    logged_in_at: datetime


class Cloud115Folder(BaseModel):
    id: str
    name: str
    path: str


class Cloud115ScanInfo(BaseModel):
    id: int
    started_at: datetime
    finished_at: datetime | None = None
    dirs_listed: int
    entries_seen: int
    stopped: str | None = Field(
        default=None, description="最近一次中途停下的原因 (``StopReason``, 或 paused 暂停 / abandoned 中止); 做完为空"
    )


class Cloud115TaskInfo(BaseModel):
    task_id: int
    status: TaskStatus
    finished_at: datetime | None = None
    error: str | None = None


class Cloud115LastScan(Cloud115TaskInfo):
    result: Cloud115ScanResult | None = None


class Cloud115LastApply(Cloud115TaskInfo):
    result: Cloud115ApplyResult | None = None


class Cloud115CategoryTotal(BaseModel):
    count: int
    size: int = Field(description="字节")


class Cloud115Status(BaseModel):
    login: Cloud115Login | None = Field(default=None, description="空 = 没登录 (或登录失效后已清掉)")
    login_app: Cloud115LoginApp = Field(description="设置里的登录位 (下次登录用)")
    password_saved: bool = Field(description="设置里填了账号和密码: 可以直接登录, 过期时也会自动重新登录")
    archive_root: str
    include_paths: list[str] = Field(description="设置里要整理的文件夹; 空 = 还没选, 不能盘点")
    exclude_paths: list[str] = Field(description="其中跳过的子文件夹")
    trusted_paths: list[str] = Field(description="设置里标为内容核实过的文件夹")
    unlisted_paths: list[str] = Field(description="其中还没盘点过或没盘点完的 (改过范围要重新盘点)")
    scan: Cloud115ScanInfo | None = Field(default=None, description="最近一次盘点")
    last_finished_scan_at: datetime | None = None
    scanning: bool
    applying: bool
    last_scan: Cloud115LastScan | None = None
    last_apply: Cloud115LastApply | None = None
    categories: dict[str, Cloud115CategoryTotal] = Field(
        description="索引里各分类 (``classify.Cloud115Category``) 的个数与大小"
    )
    videos_recognized: int = Field(description="认出番号的视频个数 (含手动认领)")
    videos_unrecognized: int
    videos_in_library: int = Field(description="番号在片库里的视频个数")
    library_films_with_original: int = Field(description="在 115 上有视频或压缩包的片库番号数")


class Cloud115PasswordState(StrEnum):
    DONE = "done"
    SMS_SENT = "sms_sent"


class Cloud115PasswordLogin(BaseModel):
    state: Cloud115PasswordState = Field(
        description="done = 已登录; sms_sent = 115 要短信验证码, 已请它发到账号绑定的手机"
    )
    login: Cloud115Login | None = None


class Cloud115SmsRequest(BaseModel):
    code: str = Field(pattern=r"^\d{4,8}$", description="115 发到手机的短信验证码")


class Cloud115Account(BaseModel):
    user_id: str
    user_name: str | None = None
    vip: str | None = None
    space_total: int | None = None
    space_used: int | None = None


class Cloud115QrToken(BaseModel):
    uid: str
    time: int
    sign: str
    content: str = Field(description="二维码内容 (115 App 扫的就是它)")
    image_url: str = Field(description="二维码图片 (由本服务转发 115 的图片)")


class Cloud115QrState(BaseModel):
    status: Cloud115QrStatus
    login: Cloud115Login | None = Field(default=None, description="确认登录后才有")


class Cloud115ScanRequest(BaseModel):
    restart: bool = Field(default=False, description="丢下没做完的那次盘点 (在跑的先停下), 从根目录重新列")


class Cloud115ScanStopRequest(BaseModel):
    abandon: bool = Field(default=False, description="中止: 丢下进度, 下次从头列; 否则是暂停, 下次接着列")


class Cloud115ApplyRequest(BaseModel):
    kinds: list[Cloud115PlanKind] = Field(min_length=1)


class Cloud115TaskSubmitted(BaseModel):
    task_id: int


class Cloud115FileItem(BaseModel):
    id: str
    parent_id: str
    name: str
    path: str
    is_dir: bool
    size: int
    sha1: str | None = None
    duration_s: int | None = None
    definition: int | None = None
    uploaded_at: datetime | None = None
    category: Cloud115Category
    number: str | None = Field(default=None, description="生效番号 (手动认领优先)")
    recognized: str | None = Field(default=None, description="程序认出的番号")
    number_from: str | None = Field(default=None, description="``name`` 文件名 / ``folder`` 上级文件夹名")
    manual: bool = Field(description="番号是用户手动认领的 (含确认「不是影片」)")
    not_film: bool = Field(description="用户确认不是影片")
    cd: int | None = None
    hold: bool
    verified: bool = Field(description="内容核实过: 在设置里标为核实过的文件夹或归档分组里, 或手动填过番号")
    metadata_ids: list[int] = Field(default_factory=list, description="片库里同番号的条目")
    folder_url: str = Field(description="在 115 网页里打开所在文件夹")


class Cloud115FilePage(BaseModel):
    items: list[Cloud115FileItem]
    total: int


class Cloud115FileAnnotation(BaseModel):
    manual_number: str | None = Field(
        default=None, max_length=64, description="手动认领的番号; 空串 = 确认不是影片. 不传不改"
    )
    clear_manual: bool = Field(default=False, description="撤销手动认领, 回到程序认出的番号")
    hold: bool | None = Field(default=None, description="「不整理」标记; 不传不改")


class Cloud115PlanView(StrEnum):
    JUNK = "junk"
    IDENTICAL = "identical"
    ORGANIZE_LIBRARY = "organize_library"
    ORGANIZE_OTHER = "organize_other"
    ORGANIZE_UNVERIFIED = "organize_unverified"
    MULTI = "multi"
    BLOCKED = "blocked"


class Cloud115PlanReason(StrEnum):
    JUNK_EXTENSION = "junk_extension"
    JUNK_KEYWORD = "junk_keyword"
    IDENTICAL = "identical"
    ORGANIZE = "organize"
    MULTI = "multi"
    """同一番号有几个不同的视频, 这一版不动 (留到片源取舍)."""
    OCCUPIED = "occupied"
    """归档位置已有同名的别的文件."""


class Cloud115PlanItem(BaseModel):
    file: Cloud115FileItem
    reason: Cloud115PlanReason
    rule_value: str | None = Field(default=None, description="垃圾: 命中的扩展名或关键词")
    target_path: str | None = Field(default=None, description="归档后的路径 (归档 / 归档位置被占)")
    keeper_path: str | None = Field(default=None, description="完全相同的副本: 留下的那一份")
    group: str | None = Field(default=None, description="多片源: 番号")


class Cloud115PlanPreview(BaseModel):
    ready: bool = Field(description="有做完的盘点 (清单按它算)")
    counts: dict[str, int] = Field(description="各类的项数: 五种整理 + multi (多片源番号数) + blocked + in_place")
    sizes: dict[str, int] = Field(description="各类涉及的文件总大小 (字节)")
    view: Cloud115PlanView
    items: list[Cloud115PlanItem]
    total: int = Field(description="当前这一类的项数 (分页用)")


class Cloud115OpItem(BaseModel):
    id: int
    kind: Cloud115OpKind
    reason: Cloud115OpReason
    file_id: str
    path_before: str | None = None
    path_after: str | None = None
    size: int
    status: Cloud115OpStatus
    error: str | None = None
    created_at: datetime
    undone_at: datetime | None = None


class Cloud115BatchItem(BaseModel):
    batch: int
    created_at: datetime
    kinds: dict[str, int]
    reasons: dict[str, int]
    done: int
    undone: int
    undo_failed: int


class Cloud115BatchDetail(Cloud115BatchItem):
    ops: list[Cloud115OpItem]


class Cloud115OriginalsRequest(BaseModel):
    numbers: list[str] = Field(min_length=1, max_length=200, description="要查的番号")


class Cloud115NumberOriginals(BaseModel):
    """一个番号在 115 上已有的视频与压缩包, 核实过的排前面."""

    number: str = Field(description="请求里的写法")
    files: list[Cloud115FileItem]


class Cloud115MovieOriginals(BaseModel):
    number: str | None
    logged_in: bool
    scanned: bool = Field(description="盘点过 (没盘点过时列表必然为空)")
    files: list[Cloud115FileItem]
