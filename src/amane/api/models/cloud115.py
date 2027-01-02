"""115 网盘整理 (fork) 的接口模型."""

from datetime import datetime
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, Field, model_validator

from ...cloud115.api import Cloud115LoginApp, Cloud115QrStatus
from ...cloud115.classify import Cloud115Category
from ...cloud115.plan import Cloud115PlanKind
from ...config.manager import Cloud115FolderRule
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
    apply_held: bool = False
    """(Q620) 整理任务在排队、没有一个在跑, 而且被挡着认领不了 (队列暂停或类型挡住)."""
    scan_held: bool = False
    """(Q620) 盘点任务同上."""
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
    login: Cloud115Login | None = Field(default=None, description="只有确认登录的 POST 返回")


class Cloud115QrConfirm(BaseModel):
    """(fork, Q606)"""

    uid: str = Field(min_length=1, max_length=128, description="手机上已确认的那张二维码")


class Cloud115ScanRequest(BaseModel):
    restart: bool = Field(default=False, description="丢下没做完的那次盘点 (在跑的先停下), 从根目录重新列")
    only_new: bool = Field(default=False, description="只列还没列过的文件夹 (新加进范围的), 其余沿用上次的结果")
    path: str | None = Field(default=None, max_length=1000, description="只重新列这个文件夹, 其余沿用上次的结果")

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        if sum((self.restart, self.only_new, self.path is not None)) > 1:
            raise ValueError("从头盘点、只列新加的、只列一个文件夹只能选一种")
        return self


class Cloud115ScanStopRequest(BaseModel):
    abandon: bool = Field(default=False, description="中止: 丢下进度, 下次从头列; 否则是暂停, 下次接着列")


class Cloud115ApplyRequest(BaseModel):
    kinds: list[Cloud115PlanKind] = Field(min_length=1)
    until_done: bool = Field(default=False, description="一直做到清单做完, 不在每次的步数上限停下")
    seen: dict[Cloud115PlanKind, str] = Field(
        description="看到的清单: ``GET /plan`` 应答 ``digests`` 里所选各类的值. 清单和它对不上就 409"
    )

    @model_validator(mode="after")
    def _seen_every_kind(self) -> Self:
        if missing := [kind.value for kind in self.kinds if kind not in self.seen]:
            raise ValueError(f"seen 里缺少要执行的类别: {', '.join(missing)}")
        return self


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
    checked: bool = Field(default=False, description="已核实: 重新打包时解开检查过内容的新包")
    version: str | None = Field(default=None, description="版本文件夹名, 如「DMM-原版」; 空 = 定不了来源或不是影片")
    picked_version: str | None = Field(default=None, description="用户给这个文件选的来源或破解模型")
    origin: str | None = Field(default=None, description="归档前的路径; 没归档过为空")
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
    version: str | None = Field(
        default=None,
        max_length=100,
        description="来源或破解模型 (``/sources`` 的 ``choices``); 空串 = 不再手动选. 不传不改",
    )


class Cloud115PlanView(StrEnum):
    JUNK = "junk"
    IDENTICAL = "identical"
    ORGANIZE_LIBRARY = "organize_library"
    ORGANIZE_OTHER = "organize_other"
    ORGANIZE_UNVERIFIED = "organize_unverified"
    REVIEW = "review"
    APPROVED = "approved"
    NUMBER_PACKS = "number_packs"
    RESTORE_ORIGINALS = "restore_originals"
    BLOCKED = "blocked"


class Cloud115PlanReason(StrEnum):
    JUNK_EXTENSION = "junk_extension"
    JUNK_KEYWORD = "junk_keyword"
    IDENTICAL = "identical"
    IN_PACK = "in_pack"
    """同一个文件已经在重新打包的新包里."""
    ORGANIZE = "organize"
    RENAME = "rename"
    """只改名, 不移动."""
    OCCUPIED = "occupied"
    """归档位置已有同名的别的文件."""


class Cloud115PlanItem(BaseModel):
    file: Cloud115FileItem
    reason: Cloud115PlanReason
    rule_value: str | None = Field(default=None, description="垃圾: 命中的扩展名或关键词")
    target_path: str | None = Field(default=None, description="归档后的路径 (归档 / 归档位置被占)")
    keeper_path: str | None = Field(default=None, description="完全相同的副本: 留下的那一份, 或装着它的新包")
    copy_only: bool = Field(default=False, description="复制过去, 原件不动")
    kept: bool = Field(default=False, description="复制归档方式下归档外的垃圾与副本: 不删, 也不复制, 不能执行")


class Cloud115PlanPreview(BaseModel):
    ready: bool = Field(description="有做完的盘点 (清单按它算)")
    counts: dict[str, int] = Field(
        description="各类可执行的项数 + blocked + in_place + copied (已复制过) + kept (不复制) + key_held (装在新包里的副本中, 钥匙没导出、没确认过、执行时会留着的) + unreturned (要先复制回原文件夹) 及其中不列的 restore_held"
    )
    sizes: dict[str, int] = Field(description="各类涉及的文件总大小 (字节)")
    view: Cloud115PlanView
    items: list[Cloud115PlanItem]
    total: int = Field(description="当前这一类的项数 (分页用)")
    copying: bool = Field(default=False, description="现在按复制归档方式算的清单")
    digests: dict[str, str] = Field(
        default_factory=dict, description="各类现在内容的摘要; 执行时原样带回 (``POST /apply`` 的 ``seen``)"
    )


class Cloud115VersionChoice(BaseModel):
    name: str = Field(description="来源名, 或「AI破解-<模型名>」「破解」")
    folder: str = Field(description="归档后的文件夹名")


class Cloud115SourceFolder(BaseModel):
    path: str
    name: str
    files: int = Field(description="里面 (含子文件夹) 的视频与压缩包数")
    versions: dict[str, int] = Field(description="认出的版本文件夹名 → 文件数")
    undecided: int = Field(description="来源可信、但定不了来源的文件数 (归档前先放「待审核」)")
    expandable: bool
    rule: Cloud115FolderRule | None = Field(default=None, description="给这个文件夹定过的来源")


class Cloud115Sources(BaseModel):
    ready: bool = Field(description="盘点过")
    choices: list[Cloud115VersionChoice]
    folders: list[Cloud115SourceFolder]
    total: int
    undecided: int = Field(description="整个范围里定不了来源的文件数")
    rules: list[Cloud115FolderRule] = Field(description="定过来源的全部文件夹 (改的时候整张表一起保存)")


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
    pending: int
    """做到一半停下、还没核实做没做成的步数."""


class Cloud115BatchPage(BaseModel):
    items: list[Cloud115BatchItem]
    total: int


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


class Cloud115StagingOrphan(BaseModel):
    """(fork, Q511) 「打包暂存」里没人认领的一个包."""

    id: str
    name: str
    size: int


class Cloud115StagingOrphans(BaseModel):
    items: list[Cloud115StagingOrphan]


class Cloud115StagingDeleteRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=1000)
    """用户看过列表后确认要删的 115 文件 id."""


class Cloud115StagingDeleted(BaseModel):
    deleted: list[str]
    kept: list[str]
    """没删的: 已经有人认领、不是本程序的、不在了, 或 115 拒绝."""
