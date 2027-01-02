"""(fork, Q630) camoufox: Python 包随本程序安装, 浏览器本体由这里下载、核对校验值、试运行和退回."""

from __future__ import annotations

import asyncio
import shutil
from contextlib import suppress
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, cast

from ...net import camoufox_program
from ...net.backends import module_available
from ..base import Dependency, DependencyAction, DependencyKind, DependencyState, Latest, Probe, TrialError
from ..programs import install, sweep_leftovers
from ..records import Choice
from .managed import folder_size

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.async_api import Browser

    from ..base import Report
    from ..records import Check

_TRIAL_S = 180.0


async def launch_once(executable: Path) -> str:
    """无界面启动一次, 返回浏览器版本号."""
    from camoufox.async_api import AsyncCamoufox

    async with asyncio.timeout(_TRIAL_S), AsyncCamoufox(headless=True, executable_path=str(executable)) as browser:
        return cast("Browser", browser).version  # 没开持久配置, 一定是 Browser


@dataclass(frozen=True, slots=True)
class _Own:
    """camoufox 自己下载的那一份."""

    version: str
    path: str


def _own_install() -> _Own | None:
    """(同步) 只读: 不改 camoufox 的配置, 不下载."""
    from camoufox.browser_pin import effective_pin, matches
    from camoufox.multiversion import list_installed

    pin = effective_pin()
    for found in list_installed():
        if pin is None or matches(pin, found.repo_name, found.version.version or "", found.version.build):
            return _Own(found.version.full_string, str(found.path))
    return None


class CamoufoxBrowser(Dependency):
    name = "camoufox"
    kind = DependencyKind.MANAGED
    latest_label = "本版本配套的浏览器是"

    async def latest(self) -> Latest | None:
        """与随本程序安装的 camoufox 包配套的浏览器. 不查官方最新版: 别的版本不保证能用; 只提醒, 换不换由用户点."""
        program = camoufox_program.CAMOUFOX
        if not program.supported:
            return None
        return Latest(program.version, f"https://github.com/{program.repo}/releases/tag/v{program.version}")

    def outdated(self, probe: Probe, check: Check) -> bool:
        """装着的不是配套的那一版就提醒. 程序刚升级、记录里还是旧的配套版本时, 等下次检查."""
        return check.latest == camoufox_program.CAMOUFOX.version and probe.version not in (None, check.latest)

    async def trial(self, path: Path) -> str:
        return await launch_once(path)

    async def sweep_leftovers(self) -> list[str]:
        return await sweep_leftovers(camoufox_program.CAMOUFOX, self.context.data_dir)

    async def probe(self) -> Probe:
        return await asyncio.to_thread(self._probe)

    def _probe(self) -> Probe:
        program, data_dir = camoufox_program.CAMOUFOX, self.context.data_dir
        if not module_available("camoufox"):
            return Probe(state=DependencyState.MISSING, detail=f"没有安装, 补装: {camoufox_program.package_fix()}")
        try:
            version("camoufox")
        except PackageNotFoundError:
            return Probe(state=DependencyState.MISSING, detail=f"没有安装, 补装: {camoufox_program.package_fix()}")
        install_action = [DependencyAction.INSTALL] if program.supported else []
        active = camoufox_program.active_version(data_dir)
        if active is not None:
            previous = self.previous()
            other = active != program.version
            actions = install_action if other else []
            return Probe(
                state=DependencyState.READY,
                version=active,
                path=str(program.path(data_dir, active)),
                size=folder_size(program.folder(data_dir, active)),
                detail=f"本版本配套的浏览器是 {program.version}, 可以下载" if other else None,
                previous=previous,
                actions=[*actions, *([DependencyAction.ROLLBACK] if previous else [])],
            )
        own = None if camoufox_program.packaged() else _own_install()
        if own is not None:
            return Probe(
                state=DependencyState.READY,
                version=own.version,
                path=own.path,
                detail="用的是 camoufox 自己下载的那一份",
                actions=install_action,
            )
        if not program.supported:
            return Probe(state=DependencyState.MISSING, detail="这个系统没有官方版本")
        detail = (
            "浏览器本体还没下载, 下载前登录窗口和验证小窗用不了 (约 1.3 GB)"
            if camoufox_program.packaged()
            else "第一次用到时 camoufox 自己下载, 也可以现在下载 (约 1.3 GB)"
        )
        return Probe(state=DependencyState.MISSING, version=program.version, detail=detail, actions=install_action)

    def previous(self) -> str | None:
        """(同步) 可以退回的版本."""
        program, data_dir = camoufox_program.CAMOUFOX, self.context.data_dir
        previous = self.context.records.read().choice(self.name).previous
        return previous if previous and program.path(data_dir, previous).is_file() else None

    async def act(self, action: DependencyAction, report: Report) -> None:
        if action is DependencyAction.INSTALL:
            await self._install(report)
        elif action is DependencyAction.ROLLBACK:
            await self._roll_back(report)
        else:
            await super().act(action, report)

    async def _install(self, report: Report) -> None:
        program, data_dir = camoufox_program.CAMOUFOX, self.context.data_dir
        release = program.pinned()
        old = await asyncio.to_thread(camoufox_program.active_version, data_dir)
        report.step(f"下载 {release.version}")
        path = await install(program, release, data_dir, self.context.fetch, report.progress)
        report.step("校验值与官方一致, 开始试运行 (无界面启动一次)")
        try:
            running = await self.trial(path)
        except Exception as exc:
            if release.version != old:
                await asyncio.to_thread(self._drop, release.version)
            raise TrialError(f"试运行没有通过, 仍是原来的版本 ({type(exc).__name__})") from exc
        if release.version != old:
            stale = (await asyncio.to_thread(self.context.records.read)).choice(self.name).previous
            await asyncio.to_thread(
                self.context.records.choose, self.name, Choice(version=release.version, previous=old)
            )
            if stale and stale not in (old, release.version):
                await asyncio.to_thread(self._drop, stale)
        report.step(f"已装好 {release.version}, 试运行拿到浏览器版本 {running}")

    async def _roll_back(self, report: Report) -> None:
        left = await asyncio.to_thread(camoufox_program.active_version, self.context.data_dir)
        previous = await asyncio.to_thread(self.previous)
        if left is None or previous is None:
            raise TrialError("没有可以退回的版本")
        report.step(f"从 {left} 退回 {previous}")
        await asyncio.to_thread(self.context.records.choose, self.name, Choice(version=previous, skipped=left))
        await asyncio.to_thread(self._drop, left)

    def _drop(self, version: str) -> None:
        """(同步) 删除一个版本. 先整个改名: 浏览器还开着 (Windows 上改不了名) 就原样留着, 不删成半套."""
        folder = camoufox_program.CAMOUFOX.folder(self.context.data_dir, version)
        doomed = folder.with_name(f"{folder.name}.partial")
        with suppress(OSError):
            folder.rename(doomed)
            shutil.rmtree(doomed, ignore_errors=True)
