"""运行 ffmpeg / ffprobe: 在线程里等它结束, 途中逐行读输出, 取消时结束进程并等它退出.

开发模式的事件循环在 Windows 上不支持子进程 (见 ``utils/process.py``), 而转码要运行几十分钟并持续汇报进度, 因此不使用 asyncio 的子进程.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
from typing import TYPE_CHECKING

from ..media.packs import in_thread

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

_TAIL = 4000


class ToolFailed(Exception):
    """程序没有成功. 内容是它的报错."""


def _flags() -> int:
    """不弹出控制台窗口, 并让出处理器给别的程序."""
    return subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0


def _watch(proc: subprocess.Popen[str], stop: threading.Event, ended: threading.Event) -> None:
    while not ended.is_set():
        if stop.wait(0.2):
            proc.kill()
            return


def _run(
    cmd: Sequence[str | Path], cwd: Path | None, on_line: Callable[[str], None] | None, stop: threading.Event
) -> tuple[str, str]:
    with tempfile.TemporaryFile() as errors:
        try:
            proc = subprocess.Popen(
                [str(part) for part in cmd],
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=errors,
                encoding="utf-8",
                errors="replace",
                creationflags=_flags(),
            )
        except OSError as exc:
            raise ToolFailed(f"无法启动 {cmd[0]}: {exc.strerror or type(exc).__name__}") from exc
        ended = threading.Event()
        watcher = threading.Thread(target=_watch, args=(proc, stop, ended), daemon=True)
        watcher.start()
        said: list[str] = []
        try:
            assert proc.stdout is not None
            with proc.stdout as out:
                for line in out:
                    if on_line is None:
                        said.append(line)
                    else:
                        on_line(line.rstrip("\r\n"))
            code = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            ended.set()
            watcher.join()
        errors.seek(0)
        complaint = errors.read().decode("utf-8", errors="replace").strip()
    if code != 0 and not stop.is_set():  # 停下的由 in_thread 抛出取消
        raise ToolFailed(complaint[-_TAIL:] or f"返回错误 {code}")
    return "".join(said), complaint


async def run_tool(
    cmd: Sequence[str | Path], *, cwd: Path | None = None, on_line: Callable[[str], None] | None = None
) -> tuple[str, str]:
    """返回 (输出, 警告). 给了 ``on_line`` 时逐行交给它 (在工作线程里调用), 输出为空. 不成功抛 ``ToolFailed``."""
    stop = threading.Event()
    return await in_thread(stop, _run, cmd, cwd, on_line, stop)
