"""用 ffmpeg 取一个视频文件的声音, 边取边算声纹. 只读视频, 画面不解码, 处理器占用排在所有程序后面."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import threading
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ...concurrency.detached import start_detached
from ...transcode.process import ToolFailed, Watched
from .prints import RATE, NoSound, PrintBuilder

if TYPE_CHECKING:
    from collections.abc import Callable

    from .prints import SoundPrint

__all__ = ["UNREADABLE", "ReadStalled", "take_print", "video_there"]

UNREADABLE = frozenset({".iso", ".img", ".mdf", ".nrg", ".ifo", ".strm"})
"""光盘镜像与只有网址的文件取不了声音."""
_CHUNK = 1024 * 1024
_PATIENCE_S = 600.0
"""这么久没有新的声音算卡住: 网络盘断开时读取会一直等."""
_LEAVE_S = 10.0
"""结束 ffmpeg 后最多等它退出多久: 它卡在读网络盘上时不会马上退出."""
_LOOK_S = 0.5
_THERE_S = 30.0
_TAIL = 300
_COMPLAINTS = (  # (fork, Q422) ffmpeg 常见报错原话 -> 中文原因
    ("moov atom not found", "视频文件不完整 (缺少索引)"),
    ("invalid data found", "文件内容损坏或不是认得的视频"),
    ("permission denied", "没有读取权限"),
    ("no such file", "视频文件不存在"),
    ("input/output error", "读盘出错 (硬盘或网络)"),
    ("i/o error", "读盘出错 (硬盘或网络)"),
)


class ReadStalled(Exception):
    """视频所在的盘没有响应."""


def _flags() -> int:
    return subprocess.CREATE_NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS if sys.platform == "win32" else 0


def _command(ffmpeg: Path, video: Path) -> list[str]:
    quiet = [str(ffmpeg), "-nostdin", "-v", "error", "-threads", "1"]
    return [*quiet, *["-vn", "-sn", "-dn", "-i"], str(video), *f"-map 0:a:0 -ac 1 -ar {RATE} -f s16le -".split()]


def _why(complaint: str, code: int) -> str:
    """(fork, Q422) ffmpeg 失败的中文原因, 后面附它的原话备查."""
    low = complaint.lower()
    reason = next((zh for mark, zh in _COMPLAINTS if mark in low), f"ffmpeg 读不出声音 (返回错误 {code})")
    return f"{reason}: {complaint[-_TAIL:]}" if complaint else reason


def _take(command: list[str], watched: Watched) -> SoundPrint:
    builder = PrintBuilder()
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors, creationflags=_flags()
            )
        except OSError as exc:
            raise ToolFailed(f"无法启动 {command[0]}: {exc.strerror or type(exc).__name__}") from exc
        watcher = threading.Thread(target=watched.watch, args=(proc,), daemon=True)
        watcher.start()
        try:
            assert proc.stdout is not None
            with proc.stdout as out:
                while data := out.read(_CHUNK):
                    builder.feed(data)
                    watched.steps += 1
            code = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            watched.ended.set()
            watcher.join()
        errors.seek(0)
        complaint = errors.read().decode("utf-8", errors="replace").strip()
    if watched.stuck.is_set():
        raise ReadStalled
    if code != 0 and "matches no streams" in complaint:  # (fork, Q422) 没有音轨: 不是工具出错
        raise NoSound("视频里没有音轨")
    if code != 0 and not watched.stop.is_set():
        raise ToolFailed(_why(complaint, code))  # (fork)
    return builder.finish()


async def take_print(
    ffmpeg: Path, video: Path, *, patience: float = _PATIENCE_S, leave: float = _LEAVE_S
) -> SoundPrint:
    """读不出时抛 ``ToolFailed``, 没有声音抛 ``prints.NoSound``, ``patience`` 秒没有读到新的声音抛 ``ReadStalled``.

    卡住或取消时结束 ffmpeg, 最多等它 ``leave`` 秒.
    """
    watched = Watched(threading.Event(), patience)
    work = start_detached(partial(_take, _command(ffmpeg, video), watched))
    try:
        while not watched.stuck.is_set():
            if (await asyncio.wait({work}, timeout=_LOOK_S))[0]:
                return work.result()
        await asyncio.wait({work}, timeout=leave)
        raise ReadStalled
    except asyncio.CancelledError:
        watched.stop.set()
        await asyncio.wait({work}, timeout=leave)
        raise
    finally:
        work.cancel()


async def video_there(path: Path, *, look: Callable[[Path], bool] = Path.is_file, patience: float = _THERE_S) -> bool:
    """视频在不在. 盘没有响应时抛 ``ReadStalled``."""
    work = start_detached(partial(look, path))
    try:
        return await asyncio.wait_for(work, patience)
    except TimeoutError as exc:
        raise ReadStalled from exc
