"""(fork) 转码与取声纹用的 ffmpeg."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...compilation.kinds import SoundScope
from ...transcode.process import ToolFailed
from ...transcode.program import FFMPEG
from ...transcode.trial import try_out
from ..base import TrialError
from .managed import ManagedProgram

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ..base import Context, Report


class Ffmpeg(ManagedProgram):
    name = FFMPEG.name
    program = FFMPEG

    def __init__(self, context: Context, transcoding: Callable[[], bool]) -> None:
        super().__init__(context)
        self._transcoding = transcoding

    def wanted(self) -> bool:
        compilation = self.hot.compilation
        fills = compilation.enabled and compilation.sound_fill is not SoundScope.OFF
        return bool(self.hot.transcode.output_folder) or fills

    async def busy(self) -> str | None:
        return "正在转码或取声纹" if self._transcoding() else None

    async def trial(self, path: Path, report: Report) -> None:
        report.step("用新版让显卡转一小段, 再算一次画质分")
        try:
            await try_out(path)
        except ToolFailed as exc:
            raise TrialError(f"新版不能转码: {str(exc)[-300:]}") from None
