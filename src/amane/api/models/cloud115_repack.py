"""115 原版核实与后台重新打包 (fork) 的接口模型."""

from datetime import datetime
from typing import Self

from pydantic import BaseModel, Field, model_validator

from ...cloud115.repack.originals import Cloud115Packing
from ...cloud115.repack.records import PackedFile
from ...cloud115.repack.service import Cloud115RepackPhase
from ...cloud115.stops import Cloud115PauseReason
from ...db.cloud115_models import Cloud115OriginalProblem, Cloud115OriginalStatus, Cloud115OriginalStep


class Cloud115OriginalItem(BaseModel):
    """一份原档: 一个压缩包 (含全部分卷) 或一个没打包的视频."""

    id: int
    number: str | None = None
    number_picked: bool = Field(description="番号是用户填的")
    cd: int | None = None
    version: str = Field(description="版本文件夹名, 如「DMM-原版」")
    packing: Cloud115Packing
    status: Cloud115OriginalStatus
    step: Cloud115OriginalStep
    problem: Cloud115OriginalProblem | None = None
    detail: str | None = None
    folder: str = Field(description="来源文件夹: 旧文件归档之前所在的文件夹")
    path: str = Field(description="现在的位置; 换好以后是新包")
    size: int = Field(description="旧文件的总字节数")
    volumes: int = Field(description="旧文件有几个 (分卷数)")
    old_sha1: str | None = Field(default=None, description="旧文件的 SHA-1; 分卷时是第一卷的")
    duration_s: int | None = None
    duration_checked: bool | None = Field(
        default=None, description="和标称片长 (片库, 没有时用本机 r18.dev 数据) 对过; 假 = 没有可比的"
    )
    width: int | None = None
    height: int | None = None
    frame_rate: float | None = None
    codec: str | None = None
    pack_name: str | None = None
    pack_size: int | None = None
    pack_sha1: str | None = None
    key_id: str | None = Field(default=None, description="新包用的哪把钥匙")
    uploaded_at: datetime | None = None
    updated_at: datetime
    can_accept: bool = Field(description="这个问题看过以后可以照样做下去")
    can_undo: bool = Field(description="换好了, 可以撤销 (旧文件从 115 回收站还原)")


class Cloud115OriginalPage(BaseModel):
    items: list[Cloud115OriginalItem]
    total: int


class Cloud115OriginalDetail(Cloud115OriginalItem):
    contents: list[PackedFile] = Field(description="包里的文件; 还没解压时为空")


class Cloud115CheckStep(BaseModel):
    name: str
    ok: bool
    detail: str


class Cloud115TransferCheck(BaseModel):
    """最近一次试传."""

    running: bool
    started_at: datetime
    steps: list[Cloud115CheckStep]
    error: str | None = None


class Cloud115RepackBlocker(BaseModel):
    reason: Cloud115PauseReason
    text: str


class Cloud115RepackStatus(BaseModel):
    running: bool = Field(description="开着: 有可做的就一直做. 重启后不变")
    phase: Cloud115RepackPhase
    trial_left: int | None = Field(default=None, description="试做还剩几份; 空 = 一直做")
    stopped: Cloud115PauseReason | None = Field(default=None, description="自己停下的原因; 用户停的为空")
    error: str | None = None
    blocker: Cloud115RepackBlocker | None = Field(default=None, description="现在按开始会被拒绝的原因")
    download_rate: float = Field(description="字节每秒")
    upload_rate: float = Field(description="字节每秒")
    uploaded_24h: int = Field(description="最近 24 小时传上去的字节数")
    daily_limit: int = Field(description="24 小时上传上限 (字节); 0 = 不限")
    counts: dict[Cloud115OriginalStatus, int]
    sizes: dict[Cloud115OriginalStatus, int] = Field(description="旧文件的字节数")
    problems: dict[Cloud115OriginalProblem, int]
    problems_seen: dict[Cloud115OriginalProblem, str] = Field(
        default_factory=dict, description="(fork) 每种问题的清单版本, 按问题全部重试时带回"
    )
    check: Cloud115TransferCheck | None = None


class Cloud115RepackStart(BaseModel):
    trial: int | None = Field(default=None, ge=1, le=100, description="只试做几份, 做完停下; 空 = 一直做")


class Cloud115OriginalRetry(BaseModel):
    """放回去再做. 给 ``ids``, 或按问题给全部."""

    ids: list[int] | None = Field(default=None, min_length=1, max_length=1000)
    problem: Cloud115OriginalProblem | None = Field(default=None, description="有这个问题的全部")
    accept: bool = Field(default=False, description="看过了, 照样做下去; 只对能照样做的问题有效")
    seen: str | None = Field(default=None, description="(fork) 按 problem 时必填: ``status.problems_seen``")

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        if (self.ids is None) == (self.problem is None):
            raise ValueError("要么给 ids, 要么给 problem")
        return self


class Cloud115OriginalIgnore(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000)


class Cloud115OriginalNumber(BaseModel):
    number: str = Field(min_length=1, max_length=64)


class Cloud115OriginalsChanged(BaseModel):
    changed: int


class Cloud115KeyHoldItem(BaseModel):
    """一个钥匙没导出、留着没删的旧文件."""

    file_id: str
    number: str | None = None
    name: str
    path: str
    size: int
    key_id: str = Field(description="新包用的钥匙; 查不到时为空")
    held_at: datetime
    background: bool = Field(description="确认后由后台重新打包删; 否则要再执行一次整理")


class Cloud115KeyHoldList(BaseModel):
    items: list[Cloud115KeyHoldItem]


class Cloud115KeyHoldRef(BaseModel):
    """待确认清单里的一行: 同一个文件可能挂在两把钥匙下, 分别确认."""

    file_id: str
    key_id: str = Field(description="清单里给的钥匙编号, 可能为空串")


class Cloud115KeyHoldConfirm(BaseModel):
    """确认这些旧文件不等钥匙导出也删."""

    holds: list[Cloud115KeyHoldRef] = Field(min_length=1, max_length=1000)
