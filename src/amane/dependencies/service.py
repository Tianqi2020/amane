"""(fork) 依赖项的检查、更新与启停. 每项同时只做一个操作; 进度在内存里, 经过写进该项的操作记录."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog
from pydantic import BaseModel

from .. import failures  # (fork)
from .base import DependencyAction, DependencyError, DependencyKind, DependencyState, Probe, TrialError
from .fetch import FetchError
from .programs import is_newer
from .records import Check, Choice, Records

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..config import HotSettings
    from .base import Dependency, Latest
    from .journal import Journal
    from .records import RecordBook

logger = structlog.get_logger()

_TICK_S = 600.0
_FIRST_TICK_S = 120.0
"""启动后先让别的事做完再检查."""
_PROBE_S = 30.0
_CHECK_S = 60.0


class Operation(BaseModel):
    """正在做或最近一次做完的操作."""

    action: DependencyAction
    started_at: datetime
    finished_at: datetime | None = None
    ok: bool | None = None
    """做完才有."""
    message: str = ""
    """最近一步, 或没做成的原因."""
    done: int = 0
    total: int | None = None
    """正在下载时的字节数."""


class DependencyRow(BaseModel):
    name: str
    kind: DependencyKind
    service: bool
    wanted: bool
    probe: Probe
    check: Check | None
    newer: bool
    """官方有更新的版本."""
    auto_update: bool | None
    """有新版时自动更新; 空 = 不能由本程序更新."""
    operation: Operation | None


class Overview(BaseModel):
    rows: list[DependencyRow]
    checked_at: datetime | None
    next_check_at: datetime | None
    """关闭定期检查时为空."""
    due: bool
    """已经到了检查的时间, 等程序空下来就查."""


class DependencyBusy(DependencyError):
    """现在做不了: 正在用, 或上一个操作还没做完."""


class UnknownDependency(DependencyError):
    pass


@dataclass(slots=True)
class _Running:
    operation: Operation
    task: asyncio.Task[None] | None = None


@dataclass(slots=True)
class _Report:
    journal: Journal
    name: str
    operation: Operation

    def step(self, text: str) -> None:
        self.operation.message, self.operation.done, self.operation.total = text, 0, None
        self.journal.write(self.name, text)

    def progress(self, done: int, total: int | None) -> None:
        self.operation.done, self.operation.total = done, total


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class DependencyService:
    items: Sequence[Dependency]
    hot: Callable[[], HotSettings]
    records: RecordBook
    journal: Journal
    now: Callable[[], datetime] = _now
    _operations: dict[str, _Running] = field(default_factory=dict)
    _loop: asyncio.Task[None] | None = None
    _checking: asyncio.Lock = field(default_factory=asyncio.Lock)
    _newer: set[str] = field(default_factory=set)

    # ------------------------------------------------------------------ 查看

    def get(self, name: str) -> Dependency:
        item = next((item for item in self.items if item.name == name), None)
        if item is None:
            raise UnknownDependency(f"没有这个依赖项: {name}")
        return item

    async def overview(self) -> Overview:
        records = await asyncio.to_thread(self.records.read)
        rows = await asyncio.gather(*(self._row(item, records) for item in self.items))
        self._newer = {row.name for row in rows if row.newer and row.wanted}
        due = self._next_check(records)
        return Overview(
            rows=list(rows),
            checked_at=records.checked_at,
            next_check_at=due,
            due=due is not None and due <= self.now(),
        )

    def newer(self) -> set[str]:
        """有新版、现在又用得到的; 取自最近一次查看, 不重新探测."""
        return self._newer

    async def _row(self, item: Dependency, records: Records) -> DependencyRow:
        probe = await self._probe(item)
        check, running = records.checks.get(item.name), self._operations.get(item.name)
        newer = _is_outdated(probe, check)
        busy = running is not None and running.operation.finished_at is None
        if newer and item.updates and not busy:
            probe.actions = [DependencyAction.UPDATE, *probe.actions]
        return DependencyRow(
            name=item.name,
            kind=item.kind,
            service=item.service,
            wanted=item.wanted(),
            probe=probe.model_copy(update={"actions": []}) if busy else probe,
            check=check if item.checks else None,
            newer=newer,
            auto_update=item.name in self.hot().dependencies.auto_update if item.updates else None,
            operation=running.operation if running is not None else None,
        )

    async def _probe(self, item: Dependency) -> Probe:
        try:
            async with asyncio.timeout(_PROBE_S):
                return await item.probe()
        except TimeoutError:
            return Probe(state=DependencyState.BROKEN, detail="查看状态超时")
        except Exception as exc:
            logger.exception("dependency probe failed", dependency=item.name)
            return Probe(state=DependencyState.BROKEN, detail=f"查看状态出错: {type(exc).__name__}")

    def _next_check(self, records: Records) -> datetime | None:
        settings = self.hot().dependencies
        if not settings.check_updates:
            return None
        if records.checked_at is None:
            return self.now()
        return records.checked_at + timedelta(days=settings.check_every_days)

    # ------------------------------------------------------------------ 检查新版

    async def check(self, *, everything: bool = True) -> None:
        """逐项查官方的最新版. ``everything`` 为假时跳过现在用不到的."""
        async with self._checking:
            chosen = [item for item in self.items if item.checks and (everything or item.wanted())]
            found = await asyncio.gather(*(self._check(item) for item in chosen))
            checks = {item.name: check for item, check in zip(chosen, found, strict=True) if check is not None}
            await asyncio.to_thread(self.records.checked, checks, self.now())

    async def _check(self, item: Dependency) -> Check | None:
        """这台机器没有可查的新版时为空."""
        problem = None
        latest: Latest | None = None
        try:
            async with asyncio.timeout(_CHECK_S):
                latest = await item.latest()
        except FetchError as exc:
            problem = f"连不上官方网站 ({exc})"
        except DependencyError as exc:
            problem = str(exc)
        except TimeoutError:
            problem = "官方网站没有及时回答"
        if problem is not None:
            await asyncio.to_thread(self.journal.write, item.name, f"检查新版没有成功: {problem}", "warning")
            return Check(checked_at=self.now(), problem=problem)
        if latest is None:
            return None
        await asyncio.to_thread(self.journal.write, item.name, f"官方最新版是 {latest.version}")
        return Check(checked_at=self.now(), latest=latest.version, url=latest.url)

    # ------------------------------------------------------------------ 操作

    async def run(self, name: str, action: DependencyAction) -> None:
        """开始一个操作, 不等它做完. 现在做不了抛 ``DependencyBusy``."""
        item = self.get(name)
        running = self._operations.get(name)
        if running is not None and running.operation.finished_at is None:
            raise DependencyBusy("上一个操作还没做完")
        operation = Operation(action=action, started_at=self.now())
        slot = self._operations[name] = _Running(operation)
        # (fork) 退回同样会重启服务、换掉正在用的版本, 和更新一样要等用完
        if action in (DependencyAction.UPDATE, DependencyAction.ROLLBACK) and (reason := await item.busy()):
            if running is not None:
                self._operations[name] = running
            else:
                del self._operations[name]
            raise DependencyBusy(reason)
        slot.task = asyncio.create_task(self._perform(item, operation))

    async def _perform(self, item: Dependency, operation: Operation) -> None:
        report = _Report(self.journal, item.name, operation)
        key = f"dependency_operation:{item.name}"  # (fork)
        failed = False  # (fork) 真的没做成 (程序关闭时被打断不算)
        problem = "程序关闭, 没有做完"
        try:
            if operation.action is DependencyAction.UPDATE:
                message = await self._update(item, report)
            else:
                await item.act(operation.action, report)
                message = operation.message or "完成"
            problem = None
            operation.message = message
            failures.ok(key)  # (fork)
        except FetchError as exc:
            problem, failed = f"下载不到 ({exc})", True
        except DependencyError as exc:
            problem, failed = str(exc), True
        except Exception as exc:
            failed = True
            logger.exception("dependency operation failed", dependency=item.name, action=str(operation.action))
            problem = f"意外出错: {type(exc).__name__}"
        finally:
            operation.ok, operation.finished_at = problem is None, self.now()
            operation.done, operation.total = 0, None
            if problem is not None:
                operation.message = problem
                self.journal.write(item.name, problem, "error")
            if problem is not None and failed:  # (fork) 自动更新没人看着, 只写依赖日志等于没说
                failures.note(
                    key,
                    f"依赖项 {item.name} 的操作没有成功",
                    problem,
                    threshold=1,
                    hint="请到依赖项页查看; 自动更新会在下次检查后再试",
                )

    async def _update(self, item: Dependency, report: _Report) -> str:
        latest = await item.latest()
        if latest is None:
            raise DependencyError("没有可查的新版")
        before = await item.probe()
        try:
            await item.update(latest, report)
        except TrialError:
            choice = (await asyncio.to_thread(self.records.read)).choice(item.name)
            await asyncio.to_thread(
                self.records.choose, item.name, choice.model_copy(update={"skipped": latest.version})
            )
            raise
        report.step(f"已从 {before.version or '未知版本'} 更新到 {latest.version}")
        return report.operation.message

    # ------------------------------------------------------------------ 定期检查

    def start(self) -> None:
        self._loop = asyncio.create_task(self._watch())

    async def aclose(self) -> None:
        tasks = [self._loop, *(running.task for running in self._operations.values())]
        for task in filter(None, tasks):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _sweep_leftovers(self) -> None:
        """(fork, Q616) 启动时收拾上次被强杀的下载, 并在该项的操作记录里说一句."""
        for item in self.items:
            try:
                versions = await item.sweep_leftovers()
            except Exception:
                logger.exception("dependency leftovers sweep failed", dependency=item.name)
                continue
            for version in versions:
                text = f"上次下载 {version} 时被中断, 没有装上; 半截文件已清掉"
                await asyncio.to_thread(self.journal.write, item.name, text, "warning")

    async def _watch(self) -> None:
        await self._sweep_leftovers()
        await asyncio.sleep(_FIRST_TICK_S)
        while True:
            try:
                with failures.watch("dependency_check", "依赖检查一直失败"):
                    await self.tick()
            except Exception:
                logger.exception("dependency check failed")
            await asyncio.sleep(_TICK_S)

    async def tick(self) -> None:
        """到了时间就检查, 再更新选了自动更新的. 正在使用的留到下一次."""
        records = await asyncio.to_thread(self.records.read)
        due = self._next_check(records)
        if due is not None and due <= self.now():
            await self.check(everything=False)
            records = await asyncio.to_thread(self.records.read)
        await self.overview()
        if due is None:
            return
        for item in self.items:
            if item.name in self.hot().dependencies.auto_update and item.updates and item.wanted():
                await self._auto_update(item, records.checks.get(item.name), records.choice(item.name))

    async def _auto_update(self, item: Dependency, check: Check | None, choice: Choice) -> None:
        if check is None or check.latest is None or check.latest == choice.skipped:
            return
        last = self._operations.get(item.name)
        if last is not None and last.operation.ok is not True and last.operation.started_at >= check.checked_at:
            return  # 正在做, 或这次检查之后已经试过一次没成: 等下次检查
        if not _is_outdated(await self._probe(item), check):
            return
        with suppress(DependencyBusy):
            await self.run(item.name, DependencyAction.UPDATE)


def _is_outdated(probe: Probe, check: Check | None) -> bool:
    if check is None or check.latest is None or probe.version is None or probe.state is DependencyState.MISSING:
        return False
    return is_newer(check.latest, probe.version)
