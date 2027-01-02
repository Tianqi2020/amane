"""声纹的取与比: 同一段声音改了音量、混了噪声仍对得上, 不同的声音对不上."""

import asyncio
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from amane.compilation.sound.extract import ReadStalled, _why, take_print, video_there  # pyright: ignore[reportPrivateUsage]
from amane.compilation.sound.match import MIN_SECONDS, compare
from amane.compilation.sound.prints import RATE, NoSound, PrintBuilder, SoundPrint, joined
from amane.transcode.process import ToolFailed
from tests.helpers import LOAD_TOLERANT_TIMEOUT, wait_until

from .voices import pcm, print_of, voice

FIRST, SECOND = voice(1, 420), voice(2, 420)


def _cut(sound: np.ndarray, start: int, end: int) -> np.ndarray:
    return sound[start * RATE : end * RATE]


def test_finds_which_part_of_which_film() -> None:
    parts = [voice(3, 40), _cut(FIRST, 60, 400), voice(4, 30), _cut(SECOND, 0, 100)]
    mixed = np.concatenate(parts) * np.float32(0.5)
    mixed += np.random.default_rng(9).normal(0, 0.01, len(mixed)).astype(np.float32)
    compilation = print_of(mixed)

    first = compare(compilation, print_of(FIRST))
    assert first.matched and abs(first.seconds - 340) <= 20
    start, end, source = first.spans[0]
    assert abs(start - 40) <= 10 and abs(end - 380) <= 10 and abs(source - 60 - (start - 40)) <= 1

    second = compare(compilation, print_of(SECOND))
    assert not second.matched and 60 <= second.seconds < MIN_SECONDS  # 对上了, 但太短, 不算收录
    assert compare(compilation, print_of(voice(5, 420))).spans == ()


def test_shared_opening_alone_is_not_enough() -> None:
    opening = voice(6, 150)
    one, other = (np.concatenate([opening, voice(seed, 300)]) for seed in (7, 8))
    heard = compare(print_of(one), print_of(other))
    assert heard.spans and not heard.matched


def test_reading_in_pieces_gives_the_same_print() -> None:
    sound = _cut(FIRST, 0, 200)
    whole, pieces = print_of(sound, 10**9), print_of(sound, 4_097)
    assert np.array_equal(whole.hashes, pieces.hashes) and np.array_equal(whole.frames, pieces.frames)
    assert whole.seconds == pieces.seconds == 200
    saved = SoundPrint.load(whole.dump())
    assert np.array_equal(saved.hashes, whole.hashes) and saved.seconds == 200


def test_split_files_count_as_one_film() -> None:
    halves = joined([print_of(_cut(FIRST, 0, 200)), print_of(_cut(FIRST, 200, 420))])
    assert halves.seconds == 420
    heard = compare(print_of(FIRST), halves)
    assert heard.matched
    assert all(abs(start - source) <= 1 for start, _, source in heard.spans)


@pytest.mark.parametrize("data", [b"", b"\x01", bytes(2 * 100), bytes(2 * RATE * 5)])
def test_silence_and_nothing_are_not_prints(data: bytes) -> None:
    builder = PrintBuilder()
    builder.feed(data)
    with pytest.raises(NoSound):
        builder.finish()


def test_empty_print_matches_nothing() -> None:
    empty = SoundPrint(np.zeros(0, np.uint32), np.zeros(0, np.uint32), 0.0)
    assert compare(empty, print_of(_cut(FIRST, 0, 60))).spans == ()
    assert compare(print_of(_cut(FIRST, 0, 60)), empty).spans == ()


FFMPEG = shutil.which("ffmpeg")


@pytest.mark.parametrize(
    ("complaint", "reason"),
    [
        ("[mov] moov atom not found\nx.mp4: Invalid data found when processing input", "视频文件不完整"),
        ("x.mp4: Invalid data found when processing input", "文件内容损坏"),
        ("x.mp4: Input/output error", "读盘出错"),
        ("something new", "ffmpeg 读不出声音 (返回错误 1): something new"),
        ("", "ffmpeg 读不出声音 (返回错误 1)"),
    ],
)
def test_ffmpeg_complaints_are_reported_in_chinese(complaint: str, reason: str) -> None:
    assert _why(complaint, 1).startswith(reason)


@pytest.mark.skipif(FFMPEG is None, reason="本机没有 ffmpeg")
@pytest.mark.asyncio
async def test_ffmpeg_reads_the_sound_of_a_video(tmp_path: Path) -> None:
    assert FFMPEG is not None
    source, video = tmp_path / "a.wav", tmp_path / "ABP-123.mkv"
    with wave.open(str(source), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(pcm(_cut(FIRST, 0, 60)))
    command = [FFMPEG, "-v", "error", "-i", str(source), "-c:a", "aac", "-b:a", "64k", "-ar", "48000", str(video)]
    await asyncio.to_thread(subprocess.run, command, check=True)
    taken = await take_print(Path(FFMPEG), video)
    assert abs(taken.seconds - 60) < 1
    assert compare(taken, print_of(_cut(FIRST, 0, 60))).seconds >= 50

    (tmp_path / "broken.mp4").write_bytes(b"not a video")
    with pytest.raises(ToolFailed, match=r".+"):
        await take_print(Path(FFMPEG), tmp_path / "broken.mp4")
    with pytest.raises(ToolFailed, match="无法启动"):
        await take_print(tmp_path / "missing", video)


@pytest.mark.skipif(sys.platform == "win32", reason="用 shell 脚本模拟结束不掉的 ffmpeg")
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.asyncio
async def test_a_program_that_cannot_be_ended_is_left_behind(tmp_path: Path, cancelled: bool) -> None:
    stubborn = tmp_path / "ffmpeg"
    stubborn.write_text('#!/bin/sh\n: > "$0.started"\nsleep 20 &\nsleep 20\n', encoding="utf-8")  # 后台那个一直占着输出
    stubborn.chmod(0o755)
    began = time.monotonic()
    # 取消那一支把耐心放长: 否则机器慢时先按「卡住」结束, 取消落不到运行中的程序上
    patience = LOAD_TOLERANT_TIMEOUT if cancelled else 1
    taking = asyncio.create_task(take_print(stubborn, tmp_path / "a.mp4", patience=patience, leave=0.5))
    if cancelled:
        await wait_until((tmp_path / "ffmpeg.started").exists)
        began = time.monotonic()
        taking.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else ReadStalled):
        await taking
    assert time.monotonic() - began < 10


@pytest.mark.asyncio
async def test_a_disk_that_does_not_answer(tmp_path: Path) -> None:
    release = threading.Event()

    def hangs(_path: Path) -> bool:
        return release.wait(20)

    assert not await video_there(tmp_path / "a.mp4")
    try:
        with pytest.raises(ReadStalled):
            await video_there(tmp_path / "a.mp4", look=hangs, patience=0.2)
    finally:
        release.set()
