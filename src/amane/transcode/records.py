"""一次转码的记录 (``transcode_jobs.plan``) 与做不下去时抛的异常."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from ..cloud115.holds import film_holds
from ..db.holds import HELD_LABEL, paths_touch_holds
from ..db.transcode_models import TranscodeProblem, Turn
from .probe import MediaFacts
from .quality import Trial

if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..db.repository import Repository
    from ..db.transcode_models import TranscodeJob

_HELD_AGAIN_MIN = 60
MARK = "amane-transcode"
"""转好的文件在「注释」标签里带着它, 以后不会再当原档."""


class TranscodeTrouble(Exception):
    """这个文件转不了, 原因给用户看. 原档没有动."""

    def __init__(self, problem: TranscodeProblem, detail: str) -> None:
        self.problem = problem
        self.detail = detail
        super().__init__(detail)


class TranscodeWaits(Exception):
    """影片暂停处理, 过一会再看."""

    def __init__(self) -> None:
        self.until = datetime.now(UTC) + timedelta(minutes=_HELD_AGAIN_MIN)
        super().__init__(HELD_LABEL)


class Chunk(BaseModel, frozen=True):
    """编好的一段."""

    first: int
    """第一帧."""
    count: int
    size: int
    name: str = ""
    """文件名; 空 = 按 ``first`` 起的默认名. 默认名被放下的进程占着时换一个."""


class Compared(BaseModel, frozen=True):
    """与片库里现有的那一份比的结果. 分数都以原档为准, 取相同的几个片段."""

    path: str
    size: int
    codec: str = ""
    width: int = 0
    height: int = 0
    old_score: float | None = None
    new_score: float | None = None
    note: str = ""
    """比不了的原因."""


class Swap(BaseModel, frozen=True):
    """换掉片库里的文件的几个位置. 动文件之前写库, 中断后按磁盘上还有哪些接着做 (``transcode.replace``)."""

    back: bool = False
    """假: 换进转好的; 真: 把换下来的旧文件换回去."""
    old: str
    """片库里现有的, 要换出去的."""
    aside: str
    """换出去的先在原处改成的名字."""
    fresh: str
    """换进来的复制过去时用的名字."""
    final: str
    """换进来的最后的名字."""
    kept: str
    """换出去的最后移到哪里."""


class LibraryScore(BaseModel):
    """片库里那一份的画质分, 与打分时它的样子."""

    path: str
    size: int
    mtime_ns: int
    score: float


class TranscodePlan(BaseModel):
    folder: str = ""
    """原档取回时所在的来源文件夹名; 空 = 不知道."""
    turn: Turn | None = None
    """替换的进度; 只经 ``change_transcode_turn`` 改."""
    facts: MediaFacts | None = None
    """原档的概况."""
    frames: int = 0
    trials: list[Trial] = Field(default_factory=list)
    """试转过的质量数值."""
    cq: float | None = None
    """选定的质量数值."""
    profile: str = ""
    """选 ``cq`` 时用的画质档位名; 以后改档位不影响已选好的."""
    library: LibraryScore | None = None
    """选 ``cq`` 前给片库现有那一份打的分; 文件没变就接着用. 从头转时作废."""
    estimate: int | None = None
    """按片段估计的大小, 实际的常大出一成左右."""
    settings: list[str] = Field(default_factory=list)
    """编码参数. 选定后不再变, 中断后接着做时各段用的是同一套."""
    expected: list[float] = Field(default_factory=list)
    """核对用的几个片段各该得多少分."""
    whole: bool = False
    """不分段, 一次编完."""
    chunks: list[Chunk] = Field(default_factory=list)
    hangs: int = 0
    """程序连续几次卡死 (盘有回应). 编好一段或重试时归零."""
    result: MediaFacts | None = None
    """转好的文件的概况."""
    scores: list[float] = Field(default_factory=list)
    """转好的文件在核对用的几个片段上得的分."""
    extras: list[str] = Field(default_factory=list)
    """跟着放过去的外挂字幕的位置."""
    extra_sizes: dict[str, int] = Field(default_factory=dict)
    """``extras`` 各自的大小."""
    compare: Compared | None = None
    swap: Swap | None = None
    """换到一半."""
    kept: str | None = None
    """换下来的旧文件在哪里."""
    generations: dict[str, int] = Field(default_factory=dict)
    """成品的 SHA-1 → 传 115 时包名里给过的版本号 (``db/repos/transcode.py::transcode_generation``). 重做也不清."""

    @property
    def score(self) -> float | None:
        return sum(self.scores) / len(self.scores) if self.scores else None


def plan_of(job: TranscodeJob) -> TranscodePlan:
    return TranscodePlan.model_validate(job.plan)


def turn_of(job: TranscodeJob) -> Turn:
    return plan_of(job).turn or Turn()


async def ensure_free(repo: Repository, number: str | None, paths: Iterable[str]) -> None:
    """影片暂停处理时抛 ``TranscodeWaits``. 每次动文件之前都要调. 清单读不出抛 ``cloud115.holds.HoldsUnavailable``."""
    holds = await film_holds(repo)
    if (number and holds.holds(number)) or paths_touch_holds(paths, holds.keys):
        raise TranscodeWaits


def comment_for(sha1: str, cq: float, score: float | None, old: str) -> str:
    mark = f"{MARK} source-sha1={sha1} cq={cq:g}" + (f" vmaf={score:.1f}" if score is not None else "")
    return f"{mark}; {old}" if old else mark
