"""(fork) 海报超分程序. 用哪一个由 ``sr.preset`` 决定; Real-ESRGAN 早已不出新版, 只有 waifu2x 可以更新."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

from ...sr.args import build_args
from ...sr.binary import ensure_binary, get_binary_path, is_binary_available
from ...sr.tool import SrTool, get_preset_meta
from ...utils.process import run_process
from ..base import DependencyAction, DependencyState, Probe, TrialError
from ..replacements import WAIFU2X, WAIFU2X_BUILTIN
from .managed import ManagedProgram, folder_size

if TYPE_CHECKING:
    from ..base import Report

_REALESRGAN_VERSION = "0.2.5.0"
_TRIAL_S = 120.0


class Upscaler(ManagedProgram):
    name = WAIFU2X.name
    program = WAIFU2X

    def _tool(self) -> SrTool:
        return get_preset_meta(self.hot.sr.preset).tool

    @property
    def checks(self) -> bool:
        return self.updates

    @property
    def updates(self) -> bool:
        return WAIFU2X.supported and self._tool() is SrTool.WAIFU2X

    def wanted(self) -> bool:
        return self.hot.sr.enabled

    def _probe(self) -> Probe:
        data_dir, tool = self.context.data_dir, self._tool()
        ready = is_binary_available(tool, data_dir)
        path = get_binary_path(tool, data_dir)
        waifu2x = tool is SrTool.WAIFU2X
        previous = self.previous() if ready and waifu2x else None
        version = (WAIFU2X.updated(data_dir) or WAIFU2X_BUILTIN) if waifu2x else _REALESRGAN_VERSION
        actions = [DependencyAction.ROLLBACK] if previous else []
        return Probe(
            state=DependencyState.READY if ready else DependencyState.MISSING,
            version=version,
            path=str(path) if ready else None,
            size=folder_size(path.parent) if ready else None,
            detail=f"现在用 {tool}" if ready else f"第一次用到时自动下载 {tool}",
            previous=previous,
            actions=actions if ready else [DependencyAction.INSTALL],
        )

    async def current(self) -> str | None:
        return await super().current() or WAIFU2X_BUILTIN

    async def act(self, action: DependencyAction, report: Report) -> None:
        if action is DependencyAction.INSTALL:
            tool = self._tool()
            report.step(f"下载 {tool}")
            await ensure_binary(tool, self.context.data_dir)
        else:
            await super().act(action, report)

    async def trial(self, path: Path, report: Report) -> None:
        """放大一张小图."""
        report.step("用新版放大一张小图")
        with tempfile.TemporaryDirectory(prefix="amane-upscaler-") as folder:
            small, large = Path(folder) / "in.png", Path(folder) / "out.png"
            await asyncio.to_thread(Image.new("RGB", (64, 64), "gray").save, small)
            args = build_args(small, large, self.hot.sr)
            try:
                done = await run_process([path, *args], cwd=path.parent, timeout=_TRIAL_S)
            except OSError as exc:
                raise TrialError(f"新版起不来: {exc.strerror or type(exc).__name__}") from None
            if done.timed_out:
                raise TrialError(f"新版放大一张小图超过 {_TRIAL_S:g} 秒")
            if done.returncode != 0 or not large.is_file():
                said = done.stderr.decode("utf-8", errors="replace").strip()
                raise TrialError(f"新版放大失败 (返回值 {done.returncode}): {said[-200:] or '没有输出'}")
