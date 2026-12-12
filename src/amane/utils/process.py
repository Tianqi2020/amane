"""一次性子进程: 跑完取全部输出, 带超时.

Windows 上 ``uvicorn --reload`` 使用 SelectorEventLoop, ``asyncio.create_subprocess_exec`` 会抛
``NotImplementedError``; 此时退回到线程里跑 ``subprocess.run`` (同样的参数与超时, Windows 下不弹控制台窗口).
"""

import asyncio
import subprocess
import sys
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import structlog

logger = structlog.get_logger()


@dataclass
class ProcessOutput:
    returncode: int | None
    stdout: bytes = b""
    stderr: bytes = b""
    timed_out: bool = False
    """超时时进程已被杀掉, returncode 与输出无意义."""


async def run_process(cmd: Sequence[str | Path], *, cwd: Path | None = None, timeout: float) -> ProcessOutput:
    """不因非零返回值抛异常; 超时返回 ``timed_out=True`` (进程已杀). 找不到可执行文件等 ``OSError`` 照常抛出."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
        )
    except NotImplementedError:
        logger.debug("event loop has no subprocess support, running in a thread", cmd=str(cmd[0]))
        return await asyncio.to_thread(_run_blocking, cmd, cwd, timeout)

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        await kill_and_reap(proc)
        return ProcessOutput(None, timed_out=True)
    except asyncio.CancelledError:
        # 任务被取消 (Q23): 子进程 (超分等) 不能留着继续占显卡 / 写文件, 杀掉并回收后再把取消传上去.
        await kill_and_reap(proc)
        raise
    return ProcessOutput(proc.returncode, stdout, stderr)


async def kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    """杀掉子进程并等它退出; 已经退出的不报错. 回收这一步不受再次取消打断, 免得留下僵尸进程.

    只杀这一个进程, 不杀它的子进程 (Windows 上 ``kill`` 是 TerminateProcess). 现在的调用方都直接起可执行文件;
    以后若改成经 shell / bat 起, 要改成杀整个进程树 (Windows 用 job object), 否则孙进程会留下.
    """
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            proc.kill()
    await asyncio.shield(proc.wait())


def _run_blocking(cmd: Sequence[str | Path], cwd: Path | None, timeout: float) -> ProcessOutput:
    # subprocess.run 超时时自己杀进程并回收.
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        done = subprocess.run(
            list(cmd), cwd=cwd, capture_output=True, timeout=timeout, check=False, creationflags=creationflags
        )
    except subprocess.TimeoutExpired:
        return ProcessOutput(None, timed_out=True)
    return ProcessOutput(done.returncode, done.stdout, done.stderr)
