"""试一试这份 ffmpeg 能不能用: 显卡编码, 与新版的画质分模型."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .encoder import model_for, nvenc
from .probe import VideoFacts
from .process import run_tool

if TYPE_CHECKING:
    from pathlib import Path

_SIZE, _RATE = (1920, 1080), 30
_PATIENCE_S = 300.0


async def try_out(ffmpeg: Path) -> None:
    """不能用时抛 ``ToolFailed``."""
    width, height = _SIZE
    video = VideoFacts(index=0, codec="", width=width, height=height, frame_rate=str(_RATE), time_base=f"1/{_RATE}")
    clip = ["-f", "lavfi", "-i", f"testsrc2=s={width}x{height}:r={_RATE}:d=0.5"]
    quiet = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    await run_tool([*quiet, *clip, *nvenc(video, 28), "-f", "null", "-"], patience=_PATIENCE_S)
    graph = f"[0:v][1:v]libvmaf=model=version={model_for(video)}"
    await run_tool([*quiet, *clip, *clip, "-lavfi", graph, "-f", "null", "-"], patience=_PATIENCE_S)
