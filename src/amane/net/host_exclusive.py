"""(fork) 同一主机的「独占段」: 一段连续的请求 (例如 JavLibrary 的「打开详情页 → 立即写入」) 进行时, 别的请求不能插进来.

用户在浏览器上观察到 (12-18): 同一个 JavLibrary 账号先开页面 A 再开页面 B, A 上的「喜欢 / 拥有 / 看过」按钮就点不了 —— 站点把写入权限绑在
最近打开的那一页上. 同步任务先取详情页拿 ``ajax_id``、过一会儿再写入, 这中间刮削 / 搜索 / 列表的请求一插进来, 写入就失效. 站点的这条行为没法在
本机实测, 依据是上面的观察; 做法是让写入紧跟自己打开的那一页, 中间不放别的请求.

两种进入方式:

- ``shared(host)``: 普通请求. 没有独占段在进行 (也没有人排队等独占) 就放行并计数, 否则等到独占段结束. 同一个任务里已经持有该主机共享名额时
  (请求套请求, 如渲染里再走直连) 直接放行, 不重复占, 免得独占者排队时把自己人挡在外面.
- ``exclusive(host)``: 独占段. 等已在途的普通请求结束 (新来的普通请求排在后面, 独占者不会被饿死), 之后只有本段 (同一任务及其子任务, 经
  ``ContextVar`` 认) 的请求可以发出. 同一主机的独占段一个一个来.

按主机算; 一台机器上一个站点只有一个账号、一个出口 (账号站固定出口, 见 ``docs/dev/proxy-pool.md``「限速桶」), 所以主机就是 站点 × 账号 × 出口.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..concurrency.net_activity import net_waiting

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_held: ContextVar[frozenset[str]] = ContextVar("host_exclusive_held", default=frozenset())
"""当前任务已持有 (共享或独占) 的主机."""


@dataclass(slots=True)
class _Gate:
    inflight: int = 0
    waiting: int = 0
    """排队等独占的个数."""
    held: bool = False
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)
    queue: asyncio.Lock = field(default_factory=asyncio.Lock)
    """独占段一个一个来."""


class HostExclusive:
    def __init__(self) -> None:
        self._gates: dict[str, _Gate] = {}

    def _gate(self, host: str) -> _Gate:
        gate = self._gates.get(host)
        if gate is None:
            gate = self._gates[host] = _Gate()
        return gate

    def active(self, host: str) -> bool:
        """现在是不是有独占段在进行或排队 (测试 / 观测用)."""
        gate = self._gates.get(host)
        return gate is not None and (gate.held or gate.waiting > 0)

    @asynccontextmanager
    async def shared(self, host: str | None) -> AsyncGenerator[None]:
        if not host or host in _held.get():
            yield
            return
        gate = self._gate(host)
        with net_waiting():  # 任务层让位: 等独占段结束也是在站点门前排队
            async with gate.cond:
                await gate.cond.wait_for(lambda: not gate.held and gate.waiting == 0)
                gate.inflight += 1
        token = _held.set(_held.get() | {host})
        try:
            yield
        finally:
            _held.reset(token)
            async with gate.cond:
                gate.inflight -= 1
                gate.cond.notify_all()

    @asynccontextmanager
    async def exclusive(self, host: str) -> AsyncGenerator[None]:
        gate = self._gate(host)
        with net_waiting():  # 任务层让位: 等别的独占段、等在途请求做完
            await gate.queue.acquire()
            try:
                async with gate.cond:
                    gate.waiting += 1
                    try:
                        await gate.cond.wait_for(lambda: gate.inflight == 0 and not gate.held)
                    finally:
                        gate.waiting -= 1
                    gate.held = True
            except BaseException:
                gate.queue.release()
                raise
        try:
            token = _held.set(_held.get() | {host})
            try:
                yield
            finally:
                _held.reset(token)
                async with gate.cond:
                    gate.held = False
                    gate.cond.notify_all()
        finally:
            gate.queue.release()
