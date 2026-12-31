"""(fork) 用户自己安装的程序: WinRAR、Claude 命令行、psql、BrowserSkill 与 solver 服务."""

from __future__ import annotations

import asyncio
import re
import shutil
from typing import TYPE_CHECKING

from ...config.manager import NfoLlmProvider
from ...enums import BrowserBackendName
from ...library.rar import RarError, exe_banner, locate_rar, version_warning
from ...net.backends import probe_solver
from ...net.bsk import probe_bsk, resolve_bsk_path
from ..base import Dependency, DependencyError, DependencyKind, DependencyState, Latest, Probe
from ..programs import is_newer
from ..releases import npm_latest, winrar_latest
from .managed import ask_version

if TYPE_CHECKING:
    from ..base import Report

_UPDATE_S = 900.0


class WinRar(Dependency):
    name = "winrar"
    kind = DependencyKind.INSTALLED

    async def probe(self) -> Probe:
        return await asyncio.to_thread(self._probe)

    def _probe(self) -> Probe:
        try:
            exe = locate_rar(self.hot.discard.rar_path)
        except RarError as exc:
            return Probe(state=DependencyState.MISSING, detail=str(exc))
        banner = exe_banner(exe)
        if banner is None:
            return Probe(state=DependencyState.BROKEN, path=exe, detail="运行不了")
        found = re.search(r"RAR (\d+\.\d+)", banner)
        warning = version_warning(banner)
        return Probe(
            state=DependencyState.BROKEN if warning else DependencyState.READY,
            version=found[1] if found else None,
            path=exe,
            detail=warning,
        )

    async def latest(self) -> Latest | None:
        return await winrar_latest(self.context.fetch)


class ClaudeCli(Dependency):
    name = "claude"
    kind = DependencyKind.INSTALLED

    def wanted(self) -> bool:
        settings = self.hot.nfo_import
        overrides = (task.provider for task in settings.task_models.values())  # (fork) 单项任务可另选方式
        return settings.llm_enabled and NfoLlmProvider.CLAUDE_CLI in (settings.provider, *overrides)

    def _path(self) -> str | None:
        return shutil.which(self.hot.nfo_import.cli_path or "claude")

    async def _version(self, path: str) -> str:
        said = await ask_version(path, "--version")
        found = re.search(r"\d+\.\d+\.\d+", said)
        if found is None:
            raise DependencyError(f"认不出版本号: {said[:100]}")
        return found[0]

    async def probe(self) -> Probe:
        path = await asyncio.to_thread(self._path)
        if path is None:
            return Probe(state=DependencyState.MISSING, detail="找不到 claude")
        try:
            return Probe(state=DependencyState.READY, version=await self._version(path), path=path)
        except DependencyError as exc:
            return Probe(state=DependencyState.BROKEN, path=path, detail=str(exc))

    async def latest(self) -> Latest | None:
        return await npm_latest(self.context.fetch, "@anthropic-ai/claude-code")

    async def update(self, latest: Latest, report: Report) -> None:
        """由它自己的更新命令完成, 它自己核对下载的内容."""
        path = await asyncio.to_thread(self._path)
        if path is None:
            raise DependencyError("找不到 claude")
        report.step("运行 claude update")
        said = await ask_version(path, "update", timeout=_UPDATE_S)
        for line in filter(None, map(str.strip, said.splitlines())):
            report.step(line[:300])
        now = await self._version(path)
        if is_newer(latest.version, now):
            raise DependencyError(f"claude update 运行完仍是 {now}")


class Psql(Dependency):
    name = "psql"
    kind = DependencyKind.INSTALLED

    def wanted(self) -> bool:
        return self.hot.r18.enabled and bool(self.hot.r18.download_url)

    def _find(self) -> str | None:
        return shutil.which(self.hot.r18.psql_path)

    async def probe(self) -> Probe:
        path = await asyncio.to_thread(self._find)
        if path is None:
            return Probe(state=DependencyState.MISSING, detail=f"找不到 {self.hot.r18.psql_path}")
        try:
            said = await ask_version(path, "--version")
        except DependencyError as exc:
            return Probe(state=DependencyState.BROKEN, path=path, detail=str(exc))
        found = re.search(r"\d+(\.\d+)*", said)
        return Probe(state=DependencyState.READY, version=found[0] if found else None, path=path)


class BrowserSkill(Dependency):
    name = "bsk"
    kind = DependencyKind.INSTALLED

    def wanted(self) -> bool:
        return BrowserBackendName.BSK in self.hot.network.browser.backend

    async def probe(self) -> Probe:
        path = await asyncio.to_thread(resolve_bsk_path, self.hot.network.browser.bsk_path)
        if path is None:
            return Probe(state=DependencyState.MISSING, detail="找不到 bsk")
        status = await probe_bsk(path)
        return Probe(
            state=DependencyState.READY if status.available else DependencyState.BROKEN,
            version=status.daemon_version,
            path=path,
            detail=status.detail,
        )


class Solver(Dependency):
    name = "solver"
    kind = DependencyKind.INSTALLED
    service = True

    def wanted(self) -> bool:
        chain = self.hot.network.browser.backend
        return not chain or BrowserBackendName.SOLVER in chain

    async def probe(self) -> Probe:
        found = await probe_solver(self.hot.network.browser.solver_url)
        state = DependencyState.RUNNING if found.available else DependencyState.STOPPED
        return Probe(state=state, detail=found.detail)
