"""分段用的时间点 (``Frames.cut``) 交给 ffmpeg 后, 落在要的那一帧上."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from amane.transcode.encoder import Tools, encode
from amane.transcode.probe import Frames, MediaFacts, read_facts, read_frames

_SECONDS = 4
pytestmark = pytest.mark.asyncio


def _hashes(tools: Tools, path: Path, *, at: float = 0.0, frames: int | None = None) -> list[str]:
    seek = ["-ss", f"{at:.6f}"] if at > 0 else []
    limit = ["-frames:v", str(frames)] if frames is not None else []
    cmd = [tools.ffmpeg, "-v", "error", *seek, "-i", path, *limit, "-fps_mode", "passthrough", "-f", "framemd5", "-"]
    text = subprocess.run(cmd, capture_output=True, check=True, text=True).stdout
    return [line.rsplit(",", 1)[1].strip() for line in text.splitlines() if not line.startswith("#")]


@pytest.fixture(scope="module")
def ffmpeg() -> Tools:
    found, probe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if found is None or probe is None:
        pytest.skip("没有 ffmpeg")
    return Tools(Path(found), Path(probe))


async def _clip(tools: Tools, folder: Path, rate: str) -> tuple[Path, MediaFacts, Frames]:
    """时间单位取一帧 (接好的文件就是这样记的), 每一帧画面都不同."""
    target = folder / "clip.mp4"
    cmd = [tools.ffmpeg, "-v", "error", "-f", "lavfi", "-i", f"testsrc2=s=160x90:r={rate}:d={_SECONDS}"]
    cmd += ["-c:v", "mpeg4", "-q:v", "2", "-video_track_timescale", rate.split("/")[0], target]
    subprocess.run(cmd, check=True)
    facts = await read_facts(tools.ffprobe, target)
    return target, facts, await read_frames(tools.ffprobe, target, facts)


@pytest.mark.parametrize("rate", ["24", "25", "30", "60", "30000/1001", "24000/1001"])
async def test_seeking_to_a_cut_reads_that_frame(ffmpeg: Tools, tmp_path: Path, rate: str) -> None:
    clip, _, frames = await _clip(ffmpeg, tmp_path, rate)
    every = _hashes(ffmpeg, clip)
    assert len(every) == frames.total
    for index in range(1, frames.total, 7):
        assert _hashes(ffmpeg, clip, at=float(frames.cut(index)), frames=1) == [every[index]], index


@pytest.mark.parametrize("rate", ["24", "25", "30", "60", "30000/1001"])
async def test_each_span_keeps_exactly_its_frames(ffmpeg: Tools, tmp_path: Path, rate: str) -> None:
    clip, facts, frames = await _clip(ffmpeg, tmp_path, rate)
    for span in [(0, 17), (17, 30), (47, 13)]:
        part = tmp_path / f"part{span[0]}.mp4"
        settings = ["-c:v", "mpeg4", "-q:v", "2"]
        subprocess.run(
            encode(ffmpeg, clip, part, facts, frames, span, settings, hardware_decode=False),
            check=True,
            capture_output=True,
        )
        assert len(_hashes(ffmpeg, part)) == span[1], span
