from __future__ import annotations

import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Self

import pytest
import pytest_asyncio

from amane.concurrency import detached
from amane.llm import local_turn
from amane.llm.local_turn import LocalModelTurn
from amane.transcode import replace
from amane.transcode.encoder import Tools

if TYPE_CHECKING:
    from collections.abc import Iterator

    from amane.db.repository import Repository
    from amane.transcode.probe import VideoFacts


@pytest_asyncio.fixture
async def repo(repo: Repository) -> Repository:
    """「暂停处理」清单已导入, 没有标记."""
    await repo.initialize_processing_holds()
    return repo


@pytest.fixture
def model_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """换一个干净的「本机模型在用」记录, 时间由测试拨动. 返回值的第一项就是现在的时间."""
    now = [1000.0]
    monkeypatch.setattr(local_turn, "_TURN", LocalModelTurn(clock=lambda: now[0], wait_s=20))
    return now


def x265(_video: VideoFacts, cq: float) -> list[str]:
    """没有显卡时代替 NVENC: 同样是 10 bit H265, 数值越大越小."""
    params = "log-level=none:pools=2:frame-threads=1"
    return [
        "-c:v",
        "libx265",
        "-preset",
        "ultrafast",
        "-crf",
        f"{cq:g}",
        "-pix_fmt",
        "yuv420p10le",
        "-x265-params",
        params,
    ]


@pytest.fixture(scope="session")
def tools() -> Tools:
    """本机的 ffmpeg; 没有, 或缺编码器与新版 VMAF 时跳过."""
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if ffmpeg is None or ffprobe is None:
        pytest.skip("没有 ffmpeg")
    probe = ["-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=0.2"]
    vmaf = "[0:v][1:v]libvmaf=model=version=vmaf_v1.0.16_3d0h"
    cmd = [ffmpeg, "-v", "error", *probe, *probe, "-lavfi", vmaf, "-c:v", "libx265", "-f", "null", "-"]
    if subprocess.run(cmd, capture_output=True, check=False).returncode != 0:
        pytest.skip("本机的 ffmpeg 不带 libx265 或新版 VMAF")
    return Tools(Path(ffmpeg), Path(ffprobe))


@pytest.fixture(scope="session")
def film(tools: Tools, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """12 秒带声音、字幕、章节的 H264, 码率给得很高."""
    folder = tmp_path_factory.mktemp("film")
    (folder / "sub.srt").write_text("1\n00:00:01,000 --> 00:00:03,000\nhello\n", "utf-8")
    chapters = ";FFMETADATA1\ntitle=Film\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=6000\ntitle=one\n"
    (folder / "chapters.txt").write_text(f"{chapters}[CHAPTER]\nTIMEBASE=1/1000\nSTART=6000\nEND=12000\n", "utf-8")
    target = folder / "ABC-123.mp4"
    noisy = "testsrc2=s=320x180:r=30000/1001:d=12,noise=alls=2:allf=t"
    cmd: list[str | Path] = [tools.ffmpeg, "-v", "error", "-f", "lavfi", "-i", noisy]
    cmd += ["-f", "lavfi", "-i", "sine=d=12", "-i", folder / "sub.srt", "-i", folder / "chapters.txt"]
    cmd += ["-map", "0:v", "-map", "1:a", "-map", "2:s", "-map_metadata", "3", "-c:v", "libx264", "-crf", "8"]
    cmd += ["-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-c:s", "mov_text", target]
    subprocess.run(cmd, check=True)
    return target


@pytest.fixture
def hang() -> Iterator[threading.Event]:
    """没有响应的盘: 用它 ``wait()`` 的调用不返回, 直到测试结束. 兜底 15 秒放开, 修复失效时测试失败而不是挂住."""
    release = threading.Event()
    timer = threading.Timer(15, release.set)
    timer.daemon = True
    timer.start()
    yield release
    release.set()
    timer.cancel()
    detached._ABANDONED.clear()
    replace._RUNNING.clear()


def stuck_stat(monkeypatch: pytest.MonkeyPatch, target: Path, release: threading.Event) -> None:
    """``target`` 的 ``stat`` 不返回."""
    real = Path.stat

    def stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if self == target:
            release.wait()
        return real(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", stat)


class _Silent:
    def __init__(self, release: threading.Event) -> None:
        self.release = release

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def __iter__(self) -> Iterator[str]:
        self.release.wait()
        return iter(())


class Unkillable:
    """顶替 ``subprocess.Popen``: 不理会结束, 不输出, 直到 ``release``."""

    def __init__(self, release: threading.Event) -> None:
        self.release, self.stdout = release, _Silent(release)
        self.killed = threading.Event()

    def __call__(self, *_: object, **__: object) -> Self:
        return self

    def kill(self) -> None:
        self.killed.set()

    def wait(self) -> int:
        self.release.wait()
        return 1
