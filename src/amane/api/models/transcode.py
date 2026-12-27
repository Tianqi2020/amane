"""(fork) 视频转码的 API 模型."""

from datetime import datetime

from pydantic import BaseModel, Field

from ...db.transcode_models import TranscodeOrigin, TranscodeProblem, TranscodeStatus, TranscodeVerdict, TurnStage
from ...transcode.runner import Stage
from ...transcode.service import TranscodePhase, TranscodeStop

MAX_TRANSCODE_IDS = 1000


class TranscodeProgress(BaseModel):
    """正在做的一件做到哪了."""

    job_id: int
    name: str = Field(description="番号; 认不出番号时是文件名")
    stage: Stage
    done: int = Field(description="编码与核对时是帧数, 试片段时是试到第几个数值")
    total: int = Field(description="0 = 不知道一共多少")
    fps: float


class TranscodeStatusResponse(BaseModel):
    phase: TranscodePhase
    stopped: TranscodeStop | None = Field(description="自己停下的原因; 用户停的为空")
    error: str | None
    counts: dict[TranscodeStatus, int]
    replaceable: int = Field(description="转好了、可以换进片库、还没换的件数")
    unsent: int = Field(description="换进了片库、还没传到 115 的件数")
    restorable: int = Field(description="换进了片库、可以把旧文件换回去的件数")
    near_source: int = Field(description="转好了、还没换进片库、和原档差不多大的件数")
    remind_size_percent: int = Field(description="大于原档的百分之几算差不多大")
    source_size: int = Field(description="转好的那些, 原档一共多大")
    output_size: int = Field(description="转好的那些, 转后一共多大")
    progress: TranscodeProgress | None
    turning: int = Field(description="点过替换、还没做完的件数")
    turn_problems: int = Field(description="其中停着、要处理的件数")
    output_folder: str
    replaced_folder: str
    source_folder: str
    upload_replaced: bool


class TranscodePicture(BaseModel):
    codec: str
    width: int
    height: int
    fps: float
    bitrate: float = Field(description="整个文件的平均码率 (bit/s)")
    duration: float


class TranscodeCompare(BaseModel):
    """片库里现有的那一份."""

    path: str
    size: int
    codec: str
    width: int
    height: int
    old_score: float | None = Field(description="现有的那一份的画质分 (VMAF), 以原档为准")
    new_score: float | None = Field(description="新转的在相同片段上的画质分")
    note: str = Field(description="比不了的原因")


class TranscodeItem(BaseModel):
    id: int
    origin: TranscodeOrigin
    status: TranscodeStatus
    number: str | None
    metadata_id: int | None = Field(description="片库里这部片的条目")
    cd: int | None
    version: str | None = Field(description="原档的来源")
    source: str
    source_size: int
    picture: TranscodePicture | None = Field(description="原档的画面; 还没开始做时为空")
    cq: float | None = Field(description="选定的质量数值, 越大文件越小")
    estimate: int | None = Field(description="按片段估计的大小")
    problem: TranscodeProblem | None
    detail: str | None
    wait_until: datetime | None
    output: str | None
    output_size: int | None
    near_source: bool = Field(description="转好的文件大于原档的设定百分比, 只提醒")
    score: float | None = Field(description="转好的文件的画质分 (VMAF)")
    verdict: TranscodeVerdict | None
    compare: TranscodeCompare | None
    replaced_at: datetime | None
    kept: str | None = Field(description="换下来的旧文件在哪里")
    uploaded_at: datetime | None
    created_at: datetime
    finished_at: datetime | None
    can_retry: bool
    can_restart: bool = Field(description="可以扔掉已经做的, 从选参数开始")
    can_cancel: bool
    can_top: bool
    can_recompare: bool
    can_replace: bool
    can_restore: bool = Field(description="可以把换下来的旧文件换回片库")
    half_done: bool = Field(description="替换或换回时中断了, 再点一次接着做")
    can_upload: bool = Field(description="换进了片库、本机还留着一份, 可以传到 115 或删掉")
    turn_stage: TurnStage | None = Field(description="替换走到哪一步; 没点过替换为空")
    turn_back: bool = Field(description="正在换回")
    turn_problem: str = Field(description="停下的原因; 空 = 没有问题")
    can_abandon: bool = Field(description="片库还没动过, 可以「不换了」(调 ``/restore``)")
    can_continue: bool = Field(description="停着: 再提交一次 (``turn_back`` 时换回, 否则替换) 接着做")


class TranscodePage(BaseModel):
    items: list[TranscodeItem]
    total: int


class TranscodeIds(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=MAX_TRANSCODE_IDS)


class TranscodeRetryRequest(TranscodeIds):
    restart: bool = Field(default=False, description="扔掉已经做的, 从选参数开始")


class TranscodeChanged(BaseModel):
    changed: int


class TranscodeMoveRequest(BaseModel):
    paths: list[str] = Field(min_length=1, max_length=500, description="取回的文件或文件夹的完整路径")


class TranscodeFindRequest(BaseModel):
    paths: list[str] | None = Field(
        default=None, max_length=500, description="文件或文件夹的完整路径; 不传 = 从 115 取回影片的文件夹"
    )


class TranscodeOriginal(BaseModel):
    """可以转码的一个文件."""

    path: str
    size: int
    number: str | None
    cd: int | None
    version: str | None = Field(description="取回时记下的来源")
    transcoded: bool = Field(description="取回时标明是转码过的, 不能再转")
    fetched: bool = Field(description="是从 115 取回的")
    library_size: int | None = Field(description="片库里现有的那一份多大; 没有为空")
    status: TranscodeStatus | None = Field(description="最近一次转码的状态; 没转过为空")


class TranscodeOriginals(BaseModel):
    folders: list[str]
    items: list[TranscodeOriginal]


class TranscodeFile(BaseModel):
    path: str = Field(min_length=1)
    number: str | None = Field(default=None, max_length=100, description="不传 = 按取回记录或文件名认")


class TranscodeAddRequest(BaseModel):
    files: list[TranscodeFile] = Field(min_length=1, max_length=MAX_TRANSCODE_IDS)


class TranscodeReplaceQueued(BaseModel):
    task_id: int
