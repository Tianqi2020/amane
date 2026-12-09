import asyncio
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import structlog

from ..utils.process import run_process
from .args import build_args
from .binary import ensure_binary
from .post import finalize_output
from .tool import get_preset_meta

if TYPE_CHECKING:
    from ..config import SrConfig

logger = structlog.get_logger()


@dataclass
class SrResult:
    success: bool
    output: Path | None = None
    error: str | None = None
    duration_ms: float = 0
    input_size: int = 0
    output_size: int = 0
    stdout: str = ""
    stderr: str = ""


class _ConcurrencyGate:
    """进程内同时运行数的闸门, 上限随每次调用传入, 因而热改配置后对之后的启动立即生效.

    不用 ``asyncio.Semaphore``: 其容量不可变, 且跨事件循环复用会出错. 已在跑的不收缩, 只影响后续放行.
    """

    def __init__(self) -> None:
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def active(self) -> int:
        return self._active

    async def acquire(self, limit: int) -> None:
        while self._active >= limit:
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await waiter
            except asyncio.CancelledError:
                with suppress(ValueError):
                    self._waiters.remove(waiter)
                self._wake()  # 被唤醒的同时被取消: 把名额让给下一个
                raise
        self._active += 1

    def release(self) -> None:
        self._active -= 1
        self._wake()

    def _wake(self) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                return


_gate = _ConcurrencyGate()


async def run_SR(input: Path, output: Path, config: SrConfig, data_dir: Path, *, timeout: float = 600) -> SrResult:
    """不抛异常; 失败时 SrResult.success 为 False. 同时运行数受 ``config.concurrency`` 限制, 排队时间不计入 timeout."""
    await _gate.acquire(config.concurrency)
    try:
        return await _run_SR(input, output, config, data_dir, timeout=timeout)
    finally:
        _gate.release()


async def _run_SR(input: Path, output: Path, config: SrConfig, data_dir: Path, *, timeout: float) -> SrResult:
    started = time.monotonic()
    pm = get_preset_meta(config.preset)
    tool = pm.tool
    log = logger.bind(preset=config.preset, tool=tool, input=str(input), output=str(output))

    input_size = input.stat().st_size if input.is_file() else 0

    mid: Path | None = None
    try:
        # 确保二进制可用
        binary_path = await ensure_binary(tool, data_dir)
        log.debug("sr binary ready", path=str(binary_path))

        # 生成参数: 工具写 PNG 中间件, 之后由 finalize_output 落成最终文件
        if input.is_file():
            mid = output.with_name(f"{output.stem}.{uuid4().hex}.srmid.png")
        args = build_args(input, mid or output, config)
        log.debug("sr args", args=args)

        # 确保输出目录存在
        if input.is_file():
            output.parent.mkdir(parents=True, exist_ok=True)
        else:
            output.mkdir(parents=True, exist_ok=True)

        # realesrgan 从 CWD 解析模型路径
        log.info("sr process starting")
        proc = await run_process([binary_path, *args], cwd=binary_path.parent, timeout=timeout)
        duration = (time.monotonic() - started) * 1000
        if proc.timed_out:
            log.error("sr process timeout", timeout=timeout)
            return SrResult(False, error=f"进程超时 ({timeout=}s)", duration_ms=duration)

        stdout = proc.stdout.decode(errors="replace")
        stderr = proc.stderr.decode(errors="replace")

        if proc.returncode != 0:
            log.error("sr process failed", returncode=proc.returncode, stderr=stderr)
            return SrResult(
                False,
                error=f"非零返回值 {proc.returncode}: {stderr[:200]}",
                duration_ms=duration,
                stdout=stdout,
                stderr=stderr,
            )

        # 校验输出; 先落成目标倍数与质量, 体积与日志以最终产物为准
        if mid is not None:
            if not mid.is_file():
                return SrResult(
                    False, error="进程正常退出但无输出文件", duration_ms=duration, stdout=stdout, stderr=stderr
                )
            await asyncio.to_thread(
                finalize_output,
                input,
                mid,
                output,
                outscale=config.outscale,
                output_format=config.output_format,
                jpeg_quality=config.jpeg_quality,
            )
        output_size = output.stat().st_size if output.is_file() else 0
        if output.is_file() or (output.is_dir() and any(output.iterdir())):
            if input_size and output_size:
                log.info(
                    "sr completed",
                    input_size=_fmt_size(input_size),
                    output_size=_fmt_size(output_size),
                    ratio=f"{output_size / input_size:.1f}x",
                    duration_ms=round(duration),
                )
            else:
                log.info("sr completed", duration_ms=round(duration))
            return SrResult(
                True, output, duration_ms=duration, input_size=input_size, output_size=output_size, stdout=stdout
            )
        return SrResult(False, error="进程正常退出但无输出文件", duration_ms=duration, stdout=stdout, stderr=stderr)

    except ValueError as e:
        duration = (time.monotonic() - started) * 1000
        log.error("sr config error", error=str(e))
        return SrResult(False, error=str(e), duration_ms=duration)

    except FileNotFoundError as e:
        duration = (time.monotonic() - started) * 1000
        log.error("sr binary not found", error=str(e))
        return SrResult(False, error=f"二进制不存在: {e}", duration_ms=duration)

    except OSError as e:
        duration = (time.monotonic() - started) * 1000
        log.error("sr io error", error=str(e))
        return SrResult(False, error=str(e), duration_ms=duration)

    except Exception as e:
        duration = (time.monotonic() - started) * 1000
        log.error("sr unexpected error", error=str(e), exc_info=True)
        return SrResult(False, error=str(e), duration_ms=duration)

    finally:
        if mid is not None:
            mid.unlink(missing_ok=True)


def _fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB"):
        if n < 1024:
            return f"{n}{unit}"
        n //= 1024
    return f"{n}GB"
