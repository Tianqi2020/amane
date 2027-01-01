"""(fork) 看守翻译后端: 等条件满足再重试 (用户 12-20 定).

翻译请求连不上、或 404 模型不存在时, 翻译器把闸合上 (``availability``) 并唤醒这里; 看守按缺的条件做事, 直到条件满足、开闸:

- 服务没起 (本机、已交给软件管理): 由软件起, 等 ``/api/tags`` 能答;
- 服务在跑但模型不在列表里: 软件管理的服务先核对启动环境 (模型目录 ``OLLAMA_MODELS``); 服务是在缺模型目录时起的、而现在有了, 就按正确环境重启一次,
  等 ``/api/tags`` 列出该模型; 重启过仍没有, 说明模型确实不在: 只定时看 ``/api/tags``, 不再重启 (模型出现自动恢复);
- 模型确实不在期间: 自动重译与纯翻译任务留队不跑 (不丢、不白跑), 状态接口报出原因 (``local_service.ServiceStatus.translation_pause``);
- 服务不在本机 / 没交给软件管理: 不起不重启. 本机的照样能看: 服务在跑且模型在列表里就开闸 (开了马上又合上说明这样看不准,
  退回按间隔试); 看不到的 (远程) 按间隔放一次请求去试 (开闸, 失败了翻译器再合上);
- 任何一种: 合闸期间翻译的地址或模型设置改过了就开闸, 按新设置试 (E-15 模型起来就重试).

没有失败就不轮询: 平时只等唤醒.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import structlog

from .. import failures  # (fork)
from .availability import Pause, TranslationGate, translation_gate

if TYPE_CHECKING:
    from collections.abc import Callable

logger = structlog.get_logger()

__all__ = ["BackendProbe", "TranslationBackend", "TranslationServiceGuard"]

POLL_SECONDS = 30.0
"""条件没满足时多久看一次."""
UNMANAGED_RETRY_SECONDS = 600.0
"""管不了的服务 (远程 / 没交给软件管理): 合闸这么久后放一次请求去试."""


@dataclass(frozen=True, slots=True)
class BackendProbe:
    active: bool
    """翻译已启用 (``llm.enabled`` 且配了密钥)."""
    local: bool
    """翻译服务在本机."""
    managed: bool
    """已交给软件管理 (``llm.local_service.enabled``) 且在本机: 才允许软件起 / 重启."""
    running: bool
    listed: bool | None
    """配置的模型在 ``/api/tags`` 里吗 (服务没在运行或取不到列表为 None)."""
    models_dir: str | None
    """起服务时会带上的模型目录; 没有为 None."""
    config: str = ""
    """翻译用的地址与模型 (只用来看设置改没改)."""


class TranslationBackend(Protocol):
    async def probe(self) -> BackendProbe: ...

    async def start(self) -> bool:
        """起服务并等它能答 ``/api/version``; 成功 (含已在运行) 返回 True."""
        ...

    async def restart(self) -> bool:
        """按当前环境重启服务 (先中止再起); 成功返回 True."""
        ...


class TranslationServiceGuard:
    def __init__(
        self,
        backend: TranslationBackend,
        gate: TranslationGate | None = None,
        *,
        poll_seconds: float = POLL_SECONDS,
        unmanaged_retry_seconds: float = UNMANAGED_RETRY_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backend = backend
        self._gate = gate or translation_gate()
        self._poll = poll_seconds
        self._unmanaged_retry = unmanaged_retry_seconds
        self._clock = clock
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._restarted = False
        """本轮等待里已按正确环境重启过一次 (重启过仍没有 = 模型确实不在, 之后只等; 开闸后清零)."""
        self._blocked_at: float | None = None
        self._blocked_config = ""
        """合闸时的 ``BackendProbe.config``."""
        self._opened_on_probe = float("-inf")
        """没交给软件管理的服务上次凭探测开闸的时刻."""
        self._probe_misleads = False
        """凭探测开闸后马上又合上过: 探测说不准, 只按间隔试; 设置改过或按间隔试过一次后清掉."""
        self._failed_starts = 0
        """连续起了几次都没起来."""
        self._next_attempt = float("-inf")
        """起不来时下一次允许起进程的时刻: 间隔逐次加倍, 最长 ``unmanaged_retry_seconds``; 探测照常."""

    def start(self) -> None:
        if self._task is None:
            self._gate.supervised = True
            self._gate.add_listener(self._wake.set)
            self._task = asyncio.create_task(self._loop(), name="translation-service-guard")

    async def aclose(self) -> None:
        task, self._task = self._task, None
        self._gate.supervised = False
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            if self._gate.reason is None:
                self._blocked_at = None
                self._wake.clear()
                await self._wake.wait()  # 没有失败就不轮询
            try:
                await self.check()
                failures.ok("translation_guard")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.note("translation_guard", "翻译服务守护检查一直失败, 翻译任务可能停在原状态", exc)
                logger.warning("translation service guard check failed", exc_info=True)
            if self._gate.reason is not None:
                await asyncio.sleep(self._poll)

    async def check(self) -> None:
        """看一遍缺的条件并尽量补上; 条件满足就开闸."""
        gate = self._gate
        if gate.reason is None:
            return
        now = self._clock()
        first = self._blocked_at is None
        if self._blocked_at is None:
            self._blocked_at = now
            if now - self._opened_on_probe <= 2 * self._poll:
                self._probe_misleads = True
            logger.info("translation backend paused", reason=str(gate.reason))
        probe = await self._backend.probe()
        if not probe.active:
            self._open("translation disabled")
            return
        if first:
            self._blocked_config = probe.config
        elif probe.config != self._blocked_config:
            self._probe_misleads = False
            self._open("translation settings changed")
            return
        if not probe.managed:
            # 管不了起停: 本机看得到模型在列表里就开闸; 否则放一次请求去试 (翻译器遇到同样的失败会再合上)
            if probe.local and probe.running and probe.listed and not self._probe_misleads:
                self._opened_on_probe = now
                self._open("unmanaged backend lists the model")
            elif now - self._blocked_at >= self._unmanaged_retry:
                self._probe_misleads = False
                self._open("unmanaged backend, retrying")
            return
        if not probe.running:
            gate.set(Pause.SERVICE_DOWN)
            if self._clock() < self._next_attempt:
                return
            ok = await self._backend.start()
            logger.info("translation service start requested", ok=ok)
            if probe.models_dir:
                self._restarted = True  # 刚带着模型目录起的: 模型不在列表里不是环境的问题, 不必再重启一次
            probe = await self._backend.probe()
            if not probe.running:
                self._failed_starts += 1
                # 指数封顶 16: 间隔早已到上限, 不让它无限长大
                delay = self._poll * 2 ** min(self._failed_starts - 1, 16)
                self._next_attempt = self._clock() + min(delay, max(self._unmanaged_retry, self._poll))
                return
        self._failed_starts, self._next_attempt = 0, float("-inf")
        if probe.listed:
            self._open("model listed")
            return
        gate.set(Pause.MODEL_MISSING)
        if probe.models_dir and not self._restarted:
            self._restarted = True
            ok = await self._backend.restart()
            logger.info("translation service restarted with models directory", ok=ok)
            probe = await self._backend.probe()
            if probe.running and probe.listed:
                self._open("model listed after restart")

    def _open(self, why: str) -> None:
        if self._gate.clear():
            waited = None if self._blocked_at is None else round(self._clock() - self._blocked_at, 1)
            logger.info("translation backend ready", why=why, paused_seconds=waited)
        self._blocked_at = None
        self._restarted = False
