"""一件事的公共部分: ``cloud115_jobs.plan`` 的结构, 做的途中能用的东西, 与做不下去时抛的异常."""

from __future__ import annotations

import errno
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel, Field

from ...db.cloud115_models import Cloud115JobProblem
from ...enums import ForumSource

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from ...config import HotSettings
    from ...db.cloud115_models import Cloud115Job
    from ...db.repository import Repository
    from ...transcode.turn import CompanionLocator
    from ..budget import SpaceBudget
    from ..classify import Classifier
    from ..cloud_download.board import CloudTaskBoard
    from ..connection import Connection
    from ..rar_headers import HeaderReader
    from ..repack.table import FilmFolders
    from ..scope import Scope
    from ..transfer.courier import Courier

_BATCH_BASE = 1_000_000_000


def batch_of(job_id: int) -> int:
    """归位时操作记录的批次号: 负数, 且和重新打包的 (``repack.pipeline.batch_of``) 分开."""
    return -(_BATCH_BASE + job_id)


def local_fault(exc: OSError) -> bool:
    """本机的毛病 (文件被占用或没权限、磁盘满), 不是这个包坏了: 原样抛给服务, 过一会再试或整个停下."""
    return isinstance(exc, PermissionError) or exc.errno == errno.ENOSPC


class JobTrouble(Exception):
    """做不下去, 要用户处理."""

    def __init__(self, problem: Cloud115JobProblem, detail: str) -> None:
        self.problem = problem
        self.detail = detail
        super().__init__(detail)


class JobWaits(Exception):
    """现在做不了, 过 ``minutes`` 分钟再看."""

    def __init__(self, problem: Cloud115JobProblem, detail: str, *, minutes: int) -> None:
        self.problem = problem
        self.detail = detail
        self.until = datetime.now(UTC) + timedelta(minutes=minutes)
        super().__init__(detail)


class JobDropped(Exception):
    """不用做了."""

    def __init__(self, problem: Cloud115JobProblem, detail: str) -> None:
        self.problem = problem
        self.detail = detail
        super().__init__(detail)


class JobFile(BaseModel, frozen=True):
    """传完的一个文件, 给界面看, 也用来认出弃置的视频是不是取回来的那一份."""

    name: str
    size: int
    sha1: str | None = None
    cloud_path: str | None = None
    """115 上的完整路径."""
    local_path: str | None = None
    generation: int | None = None
    """取回来的: 它所在那份包名里的版本号."""


class CloudFile(BaseModel, frozen=True):
    """云下载好的一个文件. 云下载的文件夹不盘点, 索引里没有, 取回时靠这里."""

    id: str
    parent_id: str
    name: str
    path: str
    size: int
    sha1: str | None = None
    pick_code: str | None = None


class TaskSnapshot(BaseModel):
    """(fork) 一条 115 离线任务当时的样子."""

    info_hash: str
    name: str = ""
    added_at: datetime | None = None
    folder_id: str | None = None
    status: str = ""


class BlockedLinks(BaseModel):
    """(fork) 被旧任务挡住的一组链接."""

    key: str
    title: str = ""
    urls: list[str] = Field(default_factory=list)
    why: str = ""
    tasks: list[TaskSnapshot]
    """挡路的任务, 当时给用户看的样子."""


def blocked_token(blocked: list[BlockedLinks]) -> str:
    """(fork) 认出给用户看的是哪几条、什么样子: 确认时带回来."""
    lines = sorted(
        f"{task.info_hash}|{task.added_at}|{task.folder_id}|{task.status}" for item in blocked for task in item.tasks
    )
    return hashlib.sha1("\n".join(lines).encode(), usedforsecurity=False).hexdigest()


class Cancelling(BaseModel):
    """(fork) 正要撤的旧任务: 撤之前先记下, 应答丢了或程序中途没了也补得出记录."""

    entries: list[BlockedLinks]
    """只含撤之前列表里还在的那几条."""
    why: str
    auto: bool = False


class CloudProgress(BaseModel):
    """云下载进行到哪一步."""

    tried: list[str] = Field(default_factory=list)
    """没下成的链接 (``cloud_download.links.LinkSet.key``)."""
    failures: list[str] = Field(default_factory=list)
    """各是为什么没下成, 给用户看."""
    current: str | None = None
    """正在用的那一组链接的 ``key``."""
    folder: str = ""
    """115 上存到哪个番号文件夹 (完整路径)."""
    resource_id: str | None = None
    title: str = ""
    """帖子的标题."""
    source: ForumSource | None = None
    hashes: list[str] = Field(default_factory=list)
    """115 的任务."""
    ours: list[str] = Field(default_factory=list)
    """其中我们交的; 之前就有的不去取消."""
    maybe: list[str] = Field(default_factory=list)
    """(fork) 115 说已有, 可能是我们上次交的、也可能是用户原来就有的: 从不自动撤, 放弃时告诉用户."""
    sent: str | None = None
    """(fork) 交链接的请求发出去了、还不知道结果的那一组的 ``key``."""
    percent: float = 0.0
    changed_at: datetime | None = None
    """进度上次变化的时间."""
    skip: bool = False
    """用户要换一个帖子."""
    accepted: bool = False
    """番号对不上, 用户看过说照样要."""
    uncanceled: str = ""
    """(fork) 取消时有离线任务可能没撤掉的原因, 给用户看."""
    checked: bool = False
    """(fork) ``ours`` 是按「只认 115 明说新收下的」记的. 为假是以前按旧规则记的, 从不自动撤."""
    notes: list[str] = Field(default_factory=list)
    """(fork) 要用户自己到 115 上确认的事, 一直显示在这一件上."""
    folder_id: str = ""
    """(fork) 交链接时本程序这部片的文件夹在 115 上的编号."""
    marks: dict[str, TaskSnapshot] = Field(default_factory=dict)
    """(fork) 亲手交的任务第一次出现在列表里时的样子, 按编号: 认以后列表里的是不是同一条."""
    blocked: list[BlockedLinks] = Field(default_factory=list)
    """(fork) 被 115 上旧离线任务挡住、等用户确认撤掉的各组链接."""
    confirmed_at: datetime | None = None
    """(fork) 用户确认撤掉 ``blocked`` 的时间; 撤成了清掉."""
    prefer: str | None = None
    """(fork) 撤掉旧任务后马上重交的那一组的 ``key``."""
    no_auto: list[str] = Field(default_factory=list)
    """(fork) 撤过的旧任务编号: 撤完重交仍说已有的, 不再自动撤."""
    held: list[str] = Field(default_factory=list)
    """(fork) 撤之前发现变了、或别的件在用的任务编号: 设置开着也等用户点."""
    cancelling: Cancelling | None = None
    """(fork) 撤旧任务的请求要发了、还没核实结果; 记完账清掉."""


class JobPlan(BaseModel):
    files: list[JobFile] = Field(default_factory=list)
    """已经传完的."""
    copies: list[str] = Field(default_factory=list)
    """取回哪几份 (分集各是一份): 每份第一个文件在 115 上的 id."""
    version: str | None = None
    """取回的这一份的来源 (``cloud115.versions.Version.name``)."""
    transcoded: bool = False
    generation: int = 0
    """取回的这一份包名里的版本号 (``versions.generation_of``)."""
    transcode: bool = False
    """取回以后自动排队转码 (``transcode.sources``). 搬动 (RELOCATE): 搬到为转码取回的文件夹."""
    folder: str = ""
    """取回的这一份所在的来源文件夹名 (``versions.Versions.source_folder``)."""
    fetches: list[int] = Field(default_factory=list)
    """RELOCATE 且 ``transcode``: 搬哪几次取回的."""
    verified: bool = True
    """内容核实过; 假的弃置后上传到「未核实」."""
    task_id: int | None = None
    """包取回来以后提交的撤销任务."""
    restore_after: int | None = None
    """提交撤销任务前记下的意图: 那时本片最大的撤销任务号 (没有为 0). 续跑时比它新的就是这件事交的."""
    staged: list[str] = Field(default_factory=list)
    """(fork) 取回: 与 ``files`` 同序, 各自在临时文件夹里的来源. 放到一半被挡住时凭它接着放."""
    blocked_since: datetime | None = None
    """(fork) 从什么时候起被占用或没权限的本机文件挡住."""
    cloud: CloudProgress | None = None
    cloud_files: list[CloudFile] = Field(default_factory=list)
    """云下载好的影片文件; 取回的那一件也带着它, 没有 ``copies``."""


def plan_of(job: Cloud115Job) -> JobPlan:
    return JobPlan.model_validate(job.plan)


@dataclass(frozen=True, slots=True)
class JobContext:
    """做一件事用的东西, 每件一份."""

    repo: Repository
    connection: Connection
    courier: Courier
    """已按这件事的先后排好名额."""
    hot: HotSettings
    scope: Scope
    classifier: Classifier
    folders: FilmFolders
    scan_id: int
    work: Path
    """这件事自己的本机临时文件夹, 做完或做不下去都清掉."""
    space: SpaceBudget
    """本机临时文件夹的名额."""
    board: CloudTaskBoard
    disk: asyncio.Lock
    """解压、搬大文件一次一件, 免得几件一起抢硬盘."""
    read_headers: HeaderReader
    companion_targets: CompanionLocator
    """片库里一部片的附属文件各在哪."""
    sleep: Callable[[float], Awaitable[None]]


class JobWorker(Protocol):
    async def __call__(self, job: Cloud115Job, ctx: JobContext) -> None:
        """做完一件. 中断后再来一次要能接着做; 做不下去抛 ``JobTrouble`` / ``JobWaits`` / ``JobDropped``."""
        ...
