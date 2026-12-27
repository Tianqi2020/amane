"""视频转码的两张表 (fork 自有; 业务见 ``amane.transcode``).

- ``transcode_jobs``: 要转码的一个视频文件一行: 做到哪一步、选了什么参数、核对与比较的结果.
- ``transcode_state``: 转码的开关, 只有一行.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING

import sqlalchemy as sa
from pydantic import BaseModel
from pydantic import Field as PydanticField
from sqlmodel import Field, SQLModel

if TYPE_CHECKING:
    from ..config.manager import TranscodeConfig


def _utcnow() -> datetime:
    return datetime.now(UTC)


class TranscodeOrigin(StrEnum):
    """原档从哪来."""

    FOLDER = "folder"
    """在取回影片的文件夹里."""
    PICKED = "picked"
    """用户指定的文件."""
    REPACK = "repack"
    """115 后台重新打包时留下的一份, 转完即删."""


class TranscodeStatus(StrEnum):
    PENDING = "pending"
    WORKING = "working"
    """做了一部分, 中断后接着做."""
    WAITING = "waiting"
    """现在做不了, 到 ``wait_until`` 再看."""
    PROBLEM = "problem"
    """做不下去, 等用户处理. 原档没有动过."""
    DONE = "done"
    CANCELED = "canceled"


class TranscodeStep(StrEnum):
    NEW = "new"
    CHOSEN = "chosen"
    """选好了质量数值."""
    ENCODED = "encoded"
    """各段都编完了."""
    PLACED = "placed"
    """核对过, 放进了输出文件夹."""
    FINISHED = "finished"
    """与片库里现有的比过."""


class TranscodeProblem(StrEnum):
    NO_RESPONSE = "no_response"
    """读原档的盘没有响应, 过一会再做."""
    GONE = "gone"
    """原档不在了, 或排队以后变了."""
    UNREADABLE = "unreadable"
    DISC_IMAGE = "disc_image"
    """光盘镜像."""
    UNSUPPORTED = "unsupported"
    """隔行扫描、旋转过的画面、杜比视界."""
    ALREADY_TRANSCODED = "already_transcoded"
    """本身就是转码过的文件."""
    ENCODE_FAILED = "encode_failed"
    MISMATCH = "mismatch"
    """转好的与原档对不上: 帧数、时长、音轨、字幕、章节."""
    LOW_QUALITY = "low_quality"
    """转完以后在别的位置量, 画质分没有达标."""
    TARGET_TAKEN = "target_taken"
    """输出文件夹里已有别的同名文件."""
    NO_FOLDER = "no_folder"


class TranscodeVerdict(StrEnum):
    """新转的与片库里现有的那一份比."""

    ABSENT = "absent"
    """片库里没有这部片的视频."""
    BETTER = "better"
    """画质更好, 可以替换."""
    SMALLER = "smaller"
    """画质一样, 新的更小, 可以替换."""
    ORIGINAL = "original"
    """现有的就是原档, 可以替换."""
    WORSE = "worse"
    """不比现有的好; 档位关掉 ``beat_library`` 时才能替换 (``ReplaceRule``)."""
    UNKNOWN = "unknown"
    """比不了, 原因在 ``plan.compare.note``."""


REPLACEABLE = (TranscodeVerdict.BETTER, TranscodeVerdict.SMALLER, TranscodeVerdict.ORIGINAL)


class TurnStage(StrEnum):
    """用户点了替换的一件走到哪一步 (``transcode.turn``)."""

    SAVING = "saving"
    """正在把旧的复制到本机."""
    SAVED = "saved"
    """旧的影片和刮削内容都在本机, SHA-1 核对过."""
    ARCHIVED = "archived"
    """旧的已传到 115 并核对 (v00)."""
    SWAPPED = "swapped"
    """片库里已经是新影片, 刮削内容还没写."""
    WRITTEN = "written"
    """新刮削内容也写好了."""
    CONFIRMED = "confirmed"
    """新的也传到 115, 新旧两份在 115 上都核对过."""
    CLEARING = "clearing"
    """正在删本机的."""
    CLEARED = "cleared"


class SavedFile(BaseModel, frozen=True):
    """存到本机的一个旧文件."""

    name: str
    """相对片子文件夹, 正斜杠; 模板放在别处的带 ``..``."""
    path: str
    """本机."""
    size: int
    sha1: str
    mtime_ns: int
    """NAS 上那一份的, 用来认出存了以后又变过."""
    video: bool = False
    gone: bool = False
    """存过以后片库里没有了: 本机这份照样留着、照样传, 只是不算「变过」, 换回时不放回去."""


class SentPack(BaseModel, frozen=True):
    """传到 115 上的一个包."""

    id: str
    path: str
    size: int
    sha1: str


class Archived(BaseModel, frozen=True):
    """一部片在 115 上的一份: 视频包与刮削内容包."""

    content: str
    """视频包里那个视频的 SHA-1."""
    video: SentPack
    extras: SentPack | None = None
    digest: str = ""
    """``extras`` 里各文件的摘要."""


class Turn(BaseModel):
    """替换的进度 (``TranscodeJob.plan["turn"]``). 只经 ``change_transcode_turn`` 改."""

    stage: TurnStage | None = None
    """空 = 没有在换 (换回完了的, 只留 ``old``、``new`` 供以后不重传)."""
    folder: str = ""
    """本机存放旧文件的文件夹."""
    files: list[SavedFile] = PydanticField(default_factory=list)
    old: Archived | None = None
    new: Archived | None = None
    back: bool = False
    """正在换回."""
    problem: str = ""
    task_id: int | None = None
    tries: int = 0
    """这一步排过几次任务."""
    moved_at: datetime | None = None
    asked_at: datetime | None = None
    """上次自动排传输的时间."""
    writing: bool = False
    """开始写新刮削内容了: 重做时片库里的是自己写了一半的, 不再比对."""
    owed: bool = False
    """换进去以后片库里的附属文件又变过, 存下了还没传."""
    written: list[tuple[str, int, int]] = PydanticField(default_factory=list)
    """写完以后片库里的附属文件 (名字, 大小, 修改时间)."""
    verified: list[int] = PydanticField(default_factory=list)
    """原视频在 115 上核对过的几条取回记录."""
    copied_at: datetime | None = None
    """最后一次从片库存下文件的时间, 写库时调成单调递增. 同片几碟换回的先后看它
    (``transcode/turn.py::Turner._restore_blocker``)."""
    stale: list[tuple[str, int]] = PydanticField(default_factory=list)
    """换新以后不再有记录指着的本机旧件 (位置, 大小): 改记录时一起记下, 随后删; 删不掉的在换回、清本机时再删."""


class TranscodeJob(SQLModel, table=True):
    __tablename__ = "transcode_jobs"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    origin: TranscodeOrigin = Field(sa_type=sa.String)
    status: TranscodeStatus = Field(default=TranscodeStatus.PENDING, sa_type=sa.String, index=True)
    step: TranscodeStep = Field(default=TranscodeStep.NEW, sa_type=sa.String)
    number: str | None = None
    variant: str = ""
    match_key: str = Field(default="", index=True)
    """番号的比对键; 认不出番号的为空."""
    cd: int | None = None
    source: str = Field(index=True)
    """原档的位置."""
    source_size: int = Field(sa_type=sa.BigInteger)
    source_mtime_ns: int = Field(sa_type=sa.BigInteger)
    source_sha1: str | None = Field(default=None, index=True)
    version: str | None = None
    """原档的来源 (``cloud115.versions.Version.name``), 不知道为空."""
    original_id: int | None = None
    """由哪份 115 原档来的 (``cloud115_originals.id``); 不建外键."""
    urgent: int = 0
    """用户要求先做的, 数字越大越先."""
    plan: dict[str, object] = Field(default_factory=dict, sa_column=sa.Column(sa.JSON, nullable=False))
    """见 ``transcode.records.TranscodePlan``."""
    problem: TranscodeProblem | None = Field(default=None, sa_type=sa.String)
    detail: str | None = None
    wait_until: datetime | None = None
    output: str | None = None
    """转好的文件的位置."""
    output_size: int | None = Field(default=None, sa_type=sa.BigInteger)
    output_sha1: str | None = Field(default=None, index=True)
    verdict: TranscodeVerdict | None = Field(default=None, sa_type=sa.String)
    media_file_id: int | None = None
    """与片库里哪个文件比的; 不建外键."""
    replaced_at: datetime | None = None
    """换进片库的时间."""
    uploaded_at: datetime | None = None
    """换进片库以后传到 115 的时间."""
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)
    finished_at: datetime | None = None


def near_source(output_size: int | None, source_size: int, percent: int) -> bool:
    """转好的文件是否大于原档的 ``percent``% (只提醒).

    ``db/repos/transcode.py::transcode_near_source_count`` 用同一个式子拼 SQL, 两处一起改.
    """
    return output_size is not None and output_size * 100 > source_size * percent


@dataclass(frozen=True)
class ReplaceRule:
    """比较的结论能不能替换: ``REPLACEABLE`` 的能; ``WORSE`` 的看选它时用的档位现在是否关着 ``beat_library``.

    ``db/repos/transcode.py`` 按同样的几项拼 SQL, 两处一起改.
    """

    loose: frozenset[str]
    """关着 ``beat_library`` 的档位名."""
    known: frozenset[str]
    """设置里有的档位名."""
    otherwise: bool
    """记的档位名不在设置里 (改名、删掉、旧记录没记) 时: 现在选用的档位是否关着."""

    @classmethod
    def of(cls, config: TranscodeConfig) -> ReplaceRule:
        return cls(
            loose=frozenset(name for name, profile in config.profiles.items() if not profile.beat_library),
            known=frozenset(config.profiles),
            otherwise=not config.chosen.beat_library,
        )

    def allows(self, job: TranscodeJob) -> bool:
        if job.verdict != TranscodeVerdict.WORSE:
            return job.verdict in REPLACEABLE
        profile = job.plan.get("profile")
        return profile in self.loose if profile in self.known else self.otherwise


class TranscodeState(SQLModel, table=True):
    """没有行 = 照常进行."""

    __tablename__ = "transcode_state"  # type: ignore[assignment]

    id: int = Field(default=1, primary_key=True)
    paused: bool = False
    stopped: str | None = None
    """自己停下的原因 (``transcode.service.TranscodeStop``); 用户停的为空."""
    error: str | None = None
    updated_at: datetime = Field(default_factory=_utcnow)
