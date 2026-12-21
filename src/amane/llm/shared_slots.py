"""(fork) 跨进程共用的模型请求状态: 允许调模型的离线重算分给子进程算时, 各子进程合起来仍按整个应用的一份并发名额、发起间隔与额度冷却.

翻译器 (``LLMTranslator._slots`` / ``_limiter``)、各判定客户端的 ``_limiter`` 与本机 CLI 客户端 (``ClaudeCliClient._semaphore`` / 额度冷却)
都是进程内状态, 几个子进程各一份就会成倍放大: 本机模型的显存与槽位 (``OLLAMA_NUM_PARALLEL``)、接口的限速、订阅账号的并发与额度都按整个应用算.
父进程 (``handlers/recompute.py``) 用 spawn 上下文建齐这些共享对象, 随启动参数交给子进程 (``handlers/recompute_pool.py::WorkerJob``);
子进程把它挂在模型闸门上 (``offline.OfflineGate.slots``), 各调用点经 ``offline`` 的接入点使用. 没有闸门或闸门不带它时 (普通刮削、本进程重算) 什么也不做.

拿名额用非阻塞尝试加短暂休眠轮询, 不在线程里阻塞等待: 被取消时不会留下一个之后才拿到、没人释放的名额.
各进程内的译文合并 (``TranslationCoalescer``) 不跨进程: 两个子进程同一时刻翻同一段原文时各发一次, 很少见, 不共享.
"""

from __future__ import annotations

import asyncio
import hashlib
import multiprocessing
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from multiprocessing.sharedctypes import Synchronized
from multiprocessing.synchronize import Lock, Semaphore
from typing import Literal, get_args

__all__ = ["POLL_SECONDS", "PaceKey", "SharedModelSlots", "SlotKind", "hold"]

POLL_SECONDS = 0.02
"""名额被占满时隔这么久再试一次; 一次模型请求要几秒, 这点延迟可以忽略."""

ONCE_STRIPES = 16
"""「只该问一次」的锁分几条: 同一个键总落在同一条上 (各进程排队), 不同的键多半落在不同条上 (可以同时问)."""

type SlotKind = Literal["llm", "cli"]
"""``llm``: 经 ``model_request`` 发出的请求 (翻译与各类判定); ``cli``: 本机 Claude CLI."""

PaceKey = Literal["translate", "adjudicate", "series_kind", "genre_judge", "facet_dedup"]
"""各自带进程内限速器 (``AsyncLimiter``) 的模型客户端; 跨进程的发起间隔按客户端分开算, 与进程内一样."""


@dataclass(frozen=True, slots=True)
class SharedModelSlots:
    """只能在启动子进程时随参数交过去 (multiprocessing 的同步原语与共享值不能经管道发送)."""

    llm: Semaphore
    cli: Semaphore
    paces: Mapping[PaceKey, Synchronized[float]]
    """各客户端下一次最早可以发起的时刻 (``time.monotonic``, 各进程同一个时钟)."""
    cli_cooldown: Synchronized[float]
    """CLI 额度冷却的结束时刻 (Unix 时间戳); 0 = 没有. 一个子进程撞上限额, 其余子进程不再去撞."""
    once: tuple[Lock, ...]
    """只该问一次的请求 (全库同一打码的整词裁决) 按键分条排队 (``once_lock``): 拿到锁后先看留存里有没有, 没有才问."""

    @classmethod
    def create(cls, *, llm: int, cli: int) -> SharedModelSlots:
        ctx = multiprocessing.get_context("spawn")
        return cls(
            llm=ctx.BoundedSemaphore(max(1, llm)),
            cli=ctx.BoundedSemaphore(max(1, cli)),
            paces={key: ctx.Value("d", 0.0) for key in get_args(PaceKey)},
            cli_cooldown=ctx.Value("d", 0.0),
            once=tuple(ctx.Lock() for _ in range(ONCE_STRIPES)),
        )

    def once_lock(self, key: str) -> Lock:
        """键所在的那条锁 (按键的 sha256 分条, 各进程一致; 不用 ``hash``: 它每个进程不一样)."""
        digest = hashlib.sha256(key.encode("utf-8")).digest()
        return self.once[int.from_bytes(digest[:4], "big") % len(self.once)]

    def of(self, kind: SlotKind) -> Semaphore:
        return self.llm if kind == "llm" else self.cli

    async def pace(self, key: PaceKey, interval: float) -> None:
        """同一客户端相邻两次发起至少隔 ``interval`` 秒 (各进程合计); 先占下自己的时刻再等, 等待时被取消只空出这一格."""
        if interval <= 0:
            return
        value = self.paces[key]
        with value.get_lock():  # 临界区只有几次读写, 不会卡住事件循环
            now = time.monotonic()
            start = max(now, value.value)
            value.value = start + interval
        if start > now:
            await asyncio.sleep(start - now)

    def cooldown_until(self) -> datetime | None:
        """别的子进程登记的 CLI 额度冷却结束时刻 (含时区); 没有或已过时为 None."""
        until = self.cli_cooldown.value
        return datetime.fromtimestamp(until).astimezone() if until > time.time() else None

    def publish_cooldown(self, until: datetime) -> None:
        with self.cli_cooldown.get_lock():
            self.cli_cooldown.value = max(self.cli_cooldown.value, until.timestamp())


@asynccontextmanager
async def hold(semaphore: Semaphore | Lock) -> AsyncGenerator[None]:
    """拿一个名额 (或锁), 退出时归还."""
    while not semaphore.acquire(block=False):
        await asyncio.sleep(POLL_SECONDS)
    try:
        yield
    finally:
        semaphore.release()
