"""运行 ffmpeg / ffprobe: 在单独的守护线程里等它结束, 途中逐行读输出, 取消时或长时间没有进展时结束进程.

结束以后最多等它退出几秒: 卡在读写网络盘上的进程结束不掉, 这时放下它, 后面的照常进行.

开发模式的事件循环在 Windows 上不支持子进程 (见 ``utils/process.py``), 而转码要运行几十分钟并持续汇报进度, 因此不使用 asyncio 的子进程.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING

import structlog

from ..concurrency.detached import start_detached

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path
    from typing import IO

logger = structlog.get_logger()

_TAIL = 4000
_LOOK_S = 0.2
_PATIENCE_S = 600.0
"""能看到进展的命令, 这么久没有进展算卡住: 显卡解码与编码偶尔会停住, 不报错也不退出."""
_SILENT_PATIENCE_S = 7200.0
"""看不到进展的命令 (合并、算画质分) 最多运行多久."""
_LEAVE_S = 5.0
"""结束进程以后最多等它退出多久: 能结束的马上就退, 卡在读写上的要等盘恢复, 可能永远等不到; 也不能让程序关不掉."""


class ToolFailed(Exception):
    """程序没有成功. 内容是它的报错."""


class ToolStalled(ToolFailed):
    """没有进展而被结束. ``abandoned``: 结束以后仍没有退出."""

    def __init__(self, patience: float, *, abandoned: bool = False) -> None:
        self.abandoned = abandoned
        ending = "结束它以后仍不退出, 已放下不等" if abandoned else "已结束它"
        super().__init__(f"卡住了, {patience / 60:.0f} 分钟没有进展, {ending}")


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


def supervise[Out: (str, bytes)](proc: subprocess.Popen[Out], watched: Watched, read: Callable[[IO[Out]], None]) -> int:
    """看着 ``proc`` 读完它的标准输出 (``read``) 并等它退出, 返回退出码; 读的途中出错就结束它再往外抛."""
    watcher = threading.Thread(target=watched.watch, args=(proc,), daemon=True)
    watcher.start()
    try:
        assert proc.stdout is not None
        with proc.stdout as out:
            read(out)
        return proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        watched.ended.set()
        watcher.join()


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
        said: list[str] = []

        def read(out: IO[str]) -> None:
            for line in out:
                if watched.stop.is_set() or watched.stuck.is_set():
                    continue  # 正在结束, 可能已经没有人在等
                if on_line is None:
                    said.append(line)
                elif on_line(line.rstrip("\r\n")):
                    watched.steps += 1

        code = supervise(proc, watched, read)
        errors.seek(0)
        complaint = errors.read().decode("utf-8", errors="replace").strip()
    if watched.stuck.is_set():
        raise ToolStalled(watched.patience)
    if code != 0 and not watched.stop.is_set():  # 停下的由 run_tool 抛出取消
        raise ToolFailed(complaint[-_TAIL:] or f"返回错误 {code}")
    return "".join(said), complaint


async def run_tool(
    cmd: Sequence[str | Path],
    *,
    cwd: Path | None = None,
    on_line: Callable[[str], bool] | None = None,
    patience: float | None = None,
) -> tuple[str, str]:
    """返回 (输出, 警告). 不成功抛 ``ToolFailed``, 没有进展的抛它的子类 ``ToolStalled``.

    ``on_line``: 逐行交给它 (在工作线程里调用), 输出为空; 它返回这一行算不算有进展, 不能一律返回真: ffmpeg 卡住以后照样输出进度行.
    ``patience``: 多少秒没有进展就结束进程.
    """
    if patience is None:
        patience = _SILENT_PATIENCE_S if on_line is None else _PATIENCE_S
    watched = Watched(threading.Event(), patience)
    work = start_detached(partial(_run, cmd, cwd, on_line, watched))
    try:
        while not watched.stuck.is_set():
            if (await asyncio.wait({work}, timeout=_LOOK_S))[0]:
                return work.result()
        if (await asyncio.wait({work}, timeout=_LEAVE_S))[0]:
            return work.result()
        logger.warning("stuck program did not exit, left behind", program=str(cmd[0]))
        raise ToolStalled(patience, abandoned=True)
    except asyncio.CancelledError:
        watched.stop.set()
        if not (await asyncio.wait({work}, timeout=_LEAVE_S))[0]:
            logger.warning("program did not exit after cancel, left behind", program=str(cmd[0]))
        raise
    finally:
        if work.done() and not work.cancelled():
            work.exception()  # 取走, 免得报「没有人接的异常」
        else:
            work.cancel()
