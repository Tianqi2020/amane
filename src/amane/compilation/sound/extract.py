"""用 ffmpeg 取一个视频文件的声音, 边取边算声纹. 只读视频, 画面不解码, 处理器占用排在所有程序后面."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
from typing import TYPE_CHECKING

from ...media.packs import in_thread
from ...transcode.process import ToolFailed, Watched
from .prints import RATE, PrintBuilder

if TYPE_CHECKING:
    from pathlib import Path

    from .prints import SoundPrint

__all__ = ["UNREADABLE", "take_print"]

UNREADABLE = frozenset({".iso", ".img", ".mdf", ".nrg", ".ifo", ".strm"})
"""光盘镜像与只有网址的文件取不了声音."""
_CHUNK = 1024 * 1024
_PATIENCE_S = 600.0
"""这么久没有新的声音算卡住: 网络盘断开时读取会一直等."""
_TAIL = 300


def _flags() -> int:
    return subprocess.CREATE_NO_WINDOW | subprocess.IDLE_PRIORITY_CLASS if sys.platform == "win32" else 0


def _command(ffmpeg: Path, video: Path) -> list[str]:
    quiet = [str(ffmpeg), "-nostdin", "-v", "error", "-threads", "1"]
    return [*quiet, *["-vn", "-sn", "-dn", "-i"], str(video), *f"-map 0:a:0 -ac 1 -ar {RATE} -f s16le -".split()]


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
        raise ToolFailed(f"{watched.patience / 60:.0f} 分钟没有读到声音, 已停下")
    if code != 0 and not watched.stop.is_set():
        raise ToolFailed(complaint[-_TAIL:] or f"返回错误 {code}")
    return builder.finish()


async def take_print(ffmpeg: Path, video: Path) -> SoundPrint:
    """读不出时抛 ``ToolFailed``, 没有声音抛 ``prints.NoSound``. 取消时结束 ffmpeg 并等它退出."""
    stop = threading.Event()
    return await in_thread(stop, _take, _command(ffmpeg, video), Watched(stop, _PATIENCE_S))
