"""与 115 传输 (fork): 弃置包上传、云下载、取回本机、撤销弃置时补下载的接口模型."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from ...cloud115.jobs.service import Cloud115JobsPhase
from ...cloud115.repack.originals import Cloud115Packing
from ...cloud115.stops import Cloud115PauseReason
from ...config.manager import Cloud115Grade
from ...db.cloud115_models import Cloud115JobKind, Cloud115JobProblem, Cloud115JobStatus

MAX_JOB_IDS = 500


class Cloud115JobItem(BaseModel):
    """一部片的一件事."""

    id: int
    kind: Cloud115JobKind
    status: Cloud115JobStatus
    number: str
    metadata_id: int | None = None
    version: str | None = Field(default=None, description="取回的这一份的版本文件夹名, 如「DMM-原版」")
    problem: Cloud115JobProblem | None = None
    detail: str | None = None
    post: str | None = Field(default=None, description="云下载用的是哪个帖子的链接 (帖子标题)")
    percent: float | None = Field(default=None, description="115 云下载到百分之几; 不在云下载的为空")
    size: int = Field(description="要传的总字节数; 0 = 还不知道")
    moved: int | None = Field(default=None, description="程序这次运行以来传了多少字节; 不在做的为空")
    download_rate: float = 0
    upload_rate: float = 0
    places: list[str] = Field(description="做完的文件放在哪: 上传的与云下载的是 115 上的位置, 其余是本机位置")
    task_id: int | None = Field(default=None, description="包取回来以后提交的撤销弃置任务")
    wait_until: datetime | None = Field(default=None, description="等着的, 什么时候再看")
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None
    can_retry: bool
    can_cancel: bool
    can_change_post: bool = Field(description="云下载的, 可以换一个帖子的链接")
    can_replace_old: bool
    old_tasks: list[str]
    """(fork) 确认后要撤掉的旧离线任务名."""
    old_tasks_token: str
    """(fork) 确认时原样带回: 只撤当时看到的那几条."""
    can_accept: bool = Field(description="云下载的影片番号对不上, 用户看过后可以照样要")
    can_fetch: bool = Field(description="云下载好了, 还没取回本机")


class Cloud115JobPage(BaseModel):
    items: list[Cloud115JobItem]
    total: int


class Cloud115JobsStatus(BaseModel):
    phase: Cloud115JobsPhase
    stopped: Cloud115PauseReason | None = Field(default=None, description="自己停下的原因; 用户停的为空")
    error: str | None = None
    counts: dict[Cloud115JobStatus, int]
    download_rate: float
    upload_rate: float
    unsent_films: int = Field(description="还有包没传到 115 的弃置影片")
    unsent_size: int
    unsent_seen: str = Field(default="", description="(fork) 没传的清单版本, 全部上传时带回")
    upload_discards: bool = Field(description="弃置后自动上传")
    fetch_folder: str = Field(description="取回的影片放在本机哪里; 空 = 还没设置")
    cloud_folder: str = Field(description="云下载存到 115 的哪个文件夹")


class Cloud115JobIds(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=MAX_JOB_IDS)


class Cloud115ReplaceOldTask(BaseModel):
    token: str
    """(fork) 件上的 ``old_tasks_token``."""


class Cloud115JobsChanged(BaseModel):
    changed: int


class Cloud115UploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # (fork) 写错键名回 422, 不按「没给」执行

    metadata_ids: list[int] | None = Field(
        default=None, max_length=MAX_JOB_IDS, description="上传这些弃置影片的包; 不传 = 全部没传过的, 要带 seen"
    )
    seen: str | None = Field(default=None, description="(fork) 全部上传时必填: ``status.unsent_seen``")


class Cloud115UndiscardRequest(BaseModel):
    metadata_ids: list[int] = Field(min_length=1, max_length=MAX_JOB_IDS)


class Cloud115Copy(BaseModel):
    """115 上的一份 (分集齐的算一份), 可以取回."""

    ids: list[str] = Field(description="取回时原样传回来")
    folder: str
    names: list[str] = Field(description="各分集第一个文件的名字")
    folder_url: str
    version: str | None = Field(default=None, description="版本文件夹名, 如「DMM-原版」; 空 = 来源还没定")
    transcoded: bool = Field(description="转码后的, 不是原版")
    grade: Cloud115Grade | None = Field(default=None, description="来源的级别; 空 = 来源还没定, 或破解的")
    verified: bool = Field(description="在内容核实过的文件夹里, 或番号是用户填的")
    checked: bool = Field(description="重新打包时核对过内容")
    packing: Cloud115Packing
    encrypted: bool = Field(description="我们自己打的加密包")
    size: int
    cds: list[int]
    missing: bool = Field(description="分卷不全, 取不回来")
    duration_s: int | None = None
    definition: int | None = None
    width: int | None = None
    height: int | None = None
    frame_rate: float | None = None


class Cloud115Copies(BaseModel):
    number: str
    options: list[Cloud115Copy]
    fetching: Cloud115JobItem | None = Field(default=None, description="已经在取回的那一件")


class Cloud115FetchRequest(BaseModel):
    number: str = Field(min_length=1, max_length=100)
    ids: list[str] = Field(min_length=1, max_length=50)
    transcode: bool = Field(default=False, description="取回以后排队转码")


class Cloud115CloudRequest(BaseModel):
    numbers: list[str] = Field(min_length=1, max_length=MAX_JOB_IDS)


class Cloud115CloudSkip(StrEnum):
    """为什么没有交给 115."""

    NO_LINKS = "no_links"
    """论坛还没找到磁力或 ed2k 链接."""


class Cloud115CloudSkipped(BaseModel):
    number: str
    reason: Cloud115CloudSkip


class Cloud115CloudQueued(BaseModel):
    queued: int
    skipped: list[Cloud115CloudSkipped]


class Cloud115LeftBehind(BaseModel):
    """换文件夹时留在原处的: 取回本机、还没入库的影片, 或云下载好的影片."""

    folder: str
    films: int
    size: int
    places: list[str] = Field(description="原来在哪几个文件夹里")
    seen: str = Field(default="", description="(fork) 这份清单的版本, 搬的时候带回")


class Cloud115LeftBehindMove(BaseModel):
    """(fork) 只搬用户看到的那一批."""

    model_config = ConfigDict(extra="forbid")

    seen: str
