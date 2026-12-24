"""运行 ffmpeg / ffprobe: 在线程里等它结束, 途中逐行读输出, 取消时结束进程并等它退出, 长时间没有进展时也结束它.

开发模式的事件循环在 Windows 上不支持子进程 (见 ``utils/process.py``), 而转码要运行几十分钟并持续汇报进度, 因此不使用 asyncio 的子进程.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..media.packs import in_thread

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

_TAIL = 4000
_LOOK_S = 0.2
_PATIENCE_S = 600.0
"""能看到进展的命令, 这么久没有进展算卡住: 显卡解码与编码偶尔会停住, 不报错也不退出."""
_SILENT_PATIENCE_S = 7200.0
"""看不到进展的命令 (合并、算画质分) 最多运行多久."""


class ToolFailed(Exception):
    """程序没有成功. 内容是它的报错."""


def _flags() -> int:
    """不弹出控制台窗口, 并让出处理器给别的程序."""
    return subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0


@dataclass(slots=True)
class Watched:
    """看着一个进程: 该停下时结束它."""

    stop: threading.Event
    patience: float
    ended: threading.Event = field(default_factory=threading.Event)
    stuck: threading.Event = field(default_factory=threading.Event)
    steps: int = 0
    """有过几次进展."""

    def watch(self, proc: subprocess.Popen[str] | subprocess.Popen[bytes]) -> None:
        seen, quiet = self.steps, 0.0
        while not self.ended.is_set():
            if self.stop.wait(_LOOK_S):
                proc.kill()
                return
            # 按检查的次数累计, 不看钟: 电脑睡眠的时间不算.
            seen, quiet = self.steps, quiet + _LOOK_S if self.steps == seen else 0.0
            if quiet >= self.patience:
                self.stuck.set()
                proc.kill()
                return


def _run(
    cmd: Sequence[str | Path], cwd: Path | None, on_line: Callable[[str], bool] | None, watched: Watched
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
        watcher = threading.Thread(target=watched.watch, args=(proc,), daemon=True)
        watcher.start()
        said: list[str] = []
        try:
            assert proc.stdout is not None
            with proc.stdout as out:
                for line in out:
                    if on_line is None:
                        said.append(line)
                    elif on_line(line.rstrip("\r\n")):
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
        raise ToolFailed(f"卡住了, {watched.patience / 60:.0f} 分钟没有进展, 已结束它")
    if code != 0 and not watched.stop.is_set():  # 停下的由 in_thread 抛出取消
        raise ToolFailed(complaint[-_TAIL:] or f"返回错误 {code}")
    return "".join(said), complaint


async def run_tool(
    cmd: Sequence[str | Path],
    *,
    cwd: Path | None = None,
    on_line: Callable[[str], bool] | None = None,
    patience: float | None = None,
) -> tuple[str, str]:
    """返回 (输出, 警告). 不成功抛 ``ToolFailed``.

    ``on_line``: 逐行交给它 (在工作线程里调用), 输出为空; 它返回这一行算不算有进展, 不能一律返回真: ffmpeg 卡住以后照样输出进度行.
    ``patience``: 多少秒没有进展就结束进程.
    """
    if patience is None:
        patience = _SILENT_PATIENCE_S if on_line is None else _PATIENCE_S
    stop = threading.Event()
    return await in_thread(stop, _run, cmd, cwd, on_line, Watched(stop, patience))
