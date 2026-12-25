"""拼出来的命令行里与设置有关的部分."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import pytest

from amane.transcode.encoder import Scene, Tools, decode, encode, nvenc, score
from amane.transcode.probe import Frames, MediaFacts, VideoFacts

TOOLS = Tools(Path("ffmpeg"), Path("ffprobe"))
VIDEO = VideoFacts(index=0, codec="h264", width=1920, height=1080, frame_rate="30/1", time_base="1/30")
FACTS = MediaFacts(size=100, duration=10.0, video=VIDEO)


@pytest.mark.parametrize("hardware", [True, False])
def test_hardware_decoding_is_optional(hardware: bool) -> None:
    frames = Frames(range(300), Fraction(1, 30), Fraction(0), Fraction(30))
    made = encode(TOOLS, Path("a.mp4"), Path("b"), FACTS, frames, (0, 30), nvenc(VIDEO, 27), hardware_decode=hardware)
    assert ("-hwaccel" in made, "-hwaccel" in decode(TOOLS, Path("a.mp4"), hardware_decode=hardware, mp4=True)) == (
        hardware,
        hardware,
    )


@pytest.mark.parametrize("threads", [1, 6])
def test_scoring_uses_the_set_number_of_threads(threads: int) -> None:
    scene = Scene(Path("a.mp4"), 0, Fraction(0))
    made = score(TOOLS, scene, scene, VIDEO, 30, threads)
    assert any(f"n_threads={threads}:" in str(part) for part in made)


def test_only_mp4_is_told_to_ignore_chapters() -> None:
    assert "-ignore_chapters" in decode(TOOLS, Path("a.part"), hardware_decode=False, mp4=True)
    assert "-ignore_chapters" not in decode(TOOLS, Path("a.part"), hardware_decode=False, mp4=False)
