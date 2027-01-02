"""(fork) 一个依赖项要提供什么. 新增依赖项: 实现 ``Dependency``, 在 ``registry.py`` 登记, 界面不用改."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ..config import HotSettings
    from .fetch import Fetch
    from .records import Check, RecordBook


class DependencyKind(StrEnum):
    MANAGED = "managed"
    """由本程序下载和更新."""
    INSTALLED = "installed"
    """用户自己安装的程序."""
    BUNDLED = "bundled"
    """随本程序一起更新."""


class DependencyState(StrEnum):
    READY = "ready"
    """可以使用; 需要时才运行的程序也算."""
    RUNNING = "running"
    STOPPED = "stopped"
    """装了, 但要常驻的服务没有运行."""
    MISSING = "missing"
    """没有安装或找不到."""
    BROKEN = "broken"
    """找到了但用不了, 或版本太旧."""


class DependencyAction(StrEnum):
    UPDATE = "update"
    ROLLBACK = "rollback"
    INSTALL = "install"
    """现在就下载 (平时是第一次用到时才下载)."""
    START = "start"
    STOP = "stop"
    RESTART = "restart"


class Probe(BaseModel):
    """现在的状态. 只读得出, 不改动任何东西."""

    state: DependencyState
    version: str | None = None
    path: str | None = None
    size: int | None = Field(default=None, description="占用的字节数; 只对由本程序下载的给出")
    detail: str | None = Field(default=None, description="补充说明或用不了的原因")
    previous: str | None = Field(default=None, description="可以退回的版本")
    actions: list[DependencyAction] = Field(default_factory=list, description="现在可以做的操作")


@dataclass(frozen=True, slots=True)
class Latest:
    version: str
    url: str
    """新版的说明页或下载页."""
    asset: str | None = None
    """能由本程序安装时, 安装包的地址."""
    sha256: str | None = None


class DependencyError(Exception):
    """操作没有完成. 内容直接给用户看."""


class TrialError(DependencyError):
    """新版试运行没有通过, 仍是原来的版本. 自动更新不再选用这个版本."""


class Report(Protocol):
    """操作进行中的汇报: 写进该依赖项的日志, 界面显示最近一条."""

    def step(self, text: str) -> None: ...

    def progress(self, done: int, total: int | None) -> None: ...


@dataclass(frozen=True, slots=True)
class Context:
    """依赖项能用到的环境."""

    hot: Callable[[], HotSettings]
    data_dir: Path
    fetch: Fetch
    records: RecordBook


class Dependency:
    """默认实现: 只能查看, 不查新版, 没有操作."""

    name: str
    """id, 也用作日志文件名与界面文案的键."""
    kind: DependencyKind
    service = False
    """常驻的服务: 没有运行时要提示."""
    latest_label = "官方最新版是"
    """(fork, Q630) 操作记录里怎么称呼 ``latest()`` 查到的版本."""

    def __init__(self, context: Context) -> None:
        self.context = context

    @property
    def hot(self) -> HotSettings:
        return self.context.hot()

    async def sweep_leftovers(self) -> list[str]:
        """(fork, Q616) 清掉上次被打断留下的半截安装包, 返回被打断的版本号."""
        return []

    def wanted(self) -> bool:
        """现在的设置用不用得到. 用不到的收起来显示, 也不自动检查."""
        return True

    async def probe(self) -> Probe:
        raise NotImplementedError

    async def latest(self) -> Latest | None:
        """官方的最新版; 空 = 不检查. 查不到抛 ``DependencyError`` 或 ``FetchError``."""
        return None

    @property
    def checks(self) -> bool:
        """有没有新版可查."""
        return type(self).latest is not Dependency.latest

    @property
    def updates(self) -> bool:
        """能不能由本程序更新; 不能的只提醒."""
        return type(self).update is not Dependency.update

    def outdated(self, probe: Probe, check: Check) -> bool:
        """(fork, Q630) 查到过版本、现在也装着: 该不该提醒换. 默认只认更新的版本号."""
        from .programs import is_newer  # 函数内导入: ``programs`` 顶层导入本模块

        return check.latest is not None and probe.version is not None and is_newer(check.latest, probe.version)

    async def busy(self) -> str | None:
        """现在不能更新的原因, 如正在传输; 空 = 可以."""
        return None

    async def update(self, latest: Latest, report: Report) -> None:
        """换上 ``latest``. 试运行没有通过时保持原来的版本并抛 ``TrialError``."""
        raise DependencyError("这一项不能在这里更新")

    async def act(self, action: DependencyAction, report: Report) -> None:
        """更新以外的操作."""
        raise DependencyError("这一项没有这个操作")

    def output(self) -> Path | None:
        """程序自己的日志文件."""
        return None
