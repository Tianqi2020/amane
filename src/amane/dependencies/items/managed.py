"""(fork) 由本程序下载的程序. 新增一个: 写好 ``GithubProgram``, 继承这里并实现 ``trial``."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ...utils.process import run_process
from ..base import (
    Dependency,
    DependencyAction,
    DependencyError,
    DependencyKind,
    DependencyState,
    Latest,
    Probe,
    TrialError,
)
from ..programs import ProgramError, Release, install, remove, sweep_leftovers
from ..records import Choice
from ..releases import github_latest

if TYPE_CHECKING:
    from pathlib import Path

    from ..base import Report
    from ..programs import GithubProgram


def folder_size(folder: Path) -> int:
    """(同步)"""
    return sum(file.stat().st_size for file in folder.rglob("*") if file.is_file())


async def ask_version(program: Path | str, *args: str, timeout: float = 20) -> str:
    """运行程序并返回它的全部输出; 起不来或返回错误时抛 ``DependencyError``."""
    try:
        done = await run_process([program, *args], timeout=timeout)
    except OSError as exc:
        raise DependencyError(f"起不来: {exc.strerror or type(exc).__name__}") from None
    if done.timed_out:
        raise DependencyError(f"运行 {timeout:g} 秒还没有回答")
    said = (done.stdout + done.stderr).decode("utf-8", errors="replace").strip()
    if done.returncode != 0:
        raise DependencyError(f"返回错误 {done.returncode}: {said[:200] or '没有输出'}")
    return said


class ManagedProgram(Dependency):
    kind = DependencyKind.MANAGED
    program: GithubProgram

    @property
    def checks(self) -> bool:
        return self.program.supported

    @property
    def updates(self) -> bool:
        return self.program.supported

    async def trial(self, path: Path, report: Report) -> None:
        """试运行新下载的版本; 用不了抛 ``TrialError``."""
        raise NotImplementedError

    async def activate(self, report: Report) -> None:
        """已改用另一个版本之后要做的事, 如重启服务; 不成功抛 ``TrialError``, 随后改回原来的版本."""

    async def sweep_leftovers(self) -> list[str]:
        return await sweep_leftovers(self.program, self.context.data_dir)

    async def probe(self) -> Probe:
        return await asyncio.to_thread(self._probe)

    def _probe(self) -> Probe:
        data_dir, program = self.context.data_dir, self.program
        version = program.updated(data_dir) or program.version
        path = program.path(data_dir, version)
        if not program.supported:
            return Probe(state=DependencyState.MISSING, detail="这个系统没有官方版本")
        if not path.is_file():
            return Probe(
                state=DependencyState.MISSING,
                version=version,
                detail="第一次用到时自动下载",
                actions=[DependencyAction.INSTALL],
            )
        previous = self.previous()
        return Probe(
            state=DependencyState.READY,
            version=version,
            path=str(path),
            size=folder_size(path.parent),
            previous=previous,
            actions=[DependencyAction.ROLLBACK] if previous else [],
        )

    def previous(self) -> str | None:
        """(同步) 可以退回的版本."""
        if self.program.updated(self.context.data_dir) is None:
            return None
        return self.context.records.read().choice(self.program.name).previous

    async def latest(self) -> Latest | None:
        return await github_latest(self.context.fetch, self.program.repo, self.program.asset().name)

    async def current(self) -> str | None:
        """更新前的版本, 记下来供退回."""
        return await asyncio.to_thread(self.program.updated, self.context.data_dir) or self.program.version or None

    async def update(self, latest: Latest, report: Report) -> None:
        if latest.asset is None or latest.sha256 is None:
            raise ProgramError("发布页没有给出这台机器的安装包或它的校验值, 没有更新")
        data_dir, records, name = self.context.data_dir, self.context.records, self.program.name
        report.step(f"下载 {latest.version}")
        release = Release(latest.version, latest.asset, latest.sha256)
        path = await install(self.program, release, data_dir, self.context.fetch, report.progress)
        report.step("校验值与官方一致, 开始试运行")
        old, before = await self.current(), records.read().choice(name)
        try:
            await self.trial(path, report)
            await asyncio.to_thread(records.choose, name, Choice(version=latest.version, previous=old))
            await self.activate(report)
        except TrialError:
            await asyncio.to_thread(records.choose, name, before.model_copy(update={"skipped": latest.version}))
            await self.restore(report)
            await asyncio.to_thread(remove, self.program, data_dir, latest.version)
            raise
        if before.previous and before.previous not in (old, latest.version):
            await asyncio.to_thread(remove, self.program, data_dir, before.previous)

    async def restore(self, report: Report) -> None:
        """已改回原来的版本之后要做的事."""

    async def act(self, action: DependencyAction, report: Report) -> None:
        if action is DependencyAction.INSTALL:
            report.step(f"下载 {self.program.version}")
            await install(
                self.program, self.program.pinned(), self.context.data_dir, self.context.fetch, report.progress
            )
        elif action is DependencyAction.ROLLBACK:
            await self._roll_back(report)
        else:
            await super().act(action, report)

    async def _roll_back(self, report: Report) -> None:
        records, name = self.context.records, self.program.name
        left = await asyncio.to_thread(self.program.updated, self.context.data_dir)
        previous = await asyncio.to_thread(self.previous)
        if left is None or previous is None:
            raise DependencyError("没有可以退回的版本")
        report.step(f"从 {left} 退回 {previous}")
        await asyncio.to_thread(records.choose, name, Choice(version=previous, skipped=left))
        await self.restore(report)
        await asyncio.to_thread(remove, self.program, self.context.data_dir, left)
