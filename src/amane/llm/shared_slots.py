"""(fork) 跨进程共用的模型并发名额: 允许调模型的离线重算分给子进程算时, 各子进程的模型请求合起来仍不超过整个应用的一份名额.

翻译器 (``LLMTranslator._slots``) 与本机 CLI 客户端 (``ClaudeCliClient._semaphore``) 的并发上限是进程内的 asyncio 信号量, 几个子进程各一份就会成倍放大,
本机模型的显存与槽位 (``OLLAMA_NUM_PARALLEL``)、订阅账号的并发都按整个应用算. 父进程 (``handlers/recompute.py``) 用 spawn 上下文建两个有界信号量,
随启动参数交给子进程 (``handlers/recompute_pool.py::WorkerJob``); 子进程把它挂在模型闸门上 (``offline.OfflineGate.slots``), 各调用点经 ``offline.shared_slot``
在发请求前先拿一个名额. 没有闸门或闸门不带名额时 (普通刮削、本进程重算) 什么也不做.

拿名额用非阻塞尝试加短暂休眠轮询, 不在线程里阻塞等待: 被取消时不会留下一个之后才拿到、没人释放的名额.
"""

from __future__ import annotations

import asyncio
import multiprocessing
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from multiprocessing.synchronize import Semaphore
from typing import Literal

__all__ = ["POLL_SECONDS", "SharedModelSlots", "SlotKind", "hold"]

POLL_SECONDS = 0.02
"""名额被占满时隔这么久再试一次; 一次模型请求要几秒, 这点延迟可以忽略."""

type SlotKind = Literal["llm", "cli"]
"""``llm``: 经 ``model_request`` 发出的请求 (翻译与各类判定); ``cli``: 本机 Claude CLI."""


@dataclass(frozen=True, slots=True)
class SharedModelSlots:
    """两份跨进程名额. 只能在启动子进程时随参数交过去 (multiprocessing 的同步原语不能经管道发送)."""

    llm: Semaphore
    cli: Semaphore

    @classmethod
    def create(cls, *, llm: int, cli: int) -> SharedModelSlots:
        ctx = multiprocessing.get_context("spawn")
        return cls(llm=ctx.BoundedSemaphore(max(1, llm)), cli=ctx.BoundedSemaphore(max(1, cli)))

    def of(self, kind: SlotKind) -> Semaphore:
        return self.llm if kind == "llm" else self.cli


@asynccontextmanager
async def hold(semaphore: Semaphore) -> AsyncGenerator[None]:
    """拿一个名额, 退出时归还."""
    while not semaphore.acquire(block=False):
        await asyncio.sleep(POLL_SECONDS)
    try:
        yield
    finally:
        semaphore.release()
