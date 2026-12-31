"""(fork) 存档门的多出口版: 每个 (出口组, 存档主机) 一道子门, 请求落在空闲且未冷却的出口上, 429 时立刻换出口.

只在代理池给存档主机配了不止一个出口时启用 (``archive._gated`` 判断); 单出口与没有池时仍走 ``archive.ArchiveGate`` 的原路径.
契约见 ``docs/dev/proxy-pool.md``. 每个出口 (公网 IP) 的节奏不变: 相邻请求间隔 ``ARCHIVE_MIN_INTERVAL``、同一时刻只有一个在途.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx2 as httpx

from ..concurrency.net_activity import net_waiting
from ..live_setting import live
from ..net.errors import FailureReason, RequestError, SourceError
from ..net.proxy_pool import ExitRouter, ExitSpec, SitePlan, pin_exit
from .queue_clock import QueueClock, current_queue_clock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from .http import HttpClient

GATE_PER_HOST = True
"""子门按 (出口组, 主机) 分: ``archive.org`` (查可用性) 与 ``web.archive.org`` (取页) 的限速各自独立, 一边冷却不挡另一边.
改成 ``False`` 退回每出口一道门 (两个主机共用)."""
ALL_COOLING_WAIT_MAX = 60.0
"""全部出口都在冷却时, 最早恢复在这么多秒内就等, 否则放弃 (``SourceError(RATE_LIMITED, detail="cooldown")``)."""
EXIT_COOL_LADDER: tuple[float, ...] = (30.0, 60.0, 120.0)
"""429 没带 ``Retry-After`` 时, 出口 × 主机的冷却秒数, 连续 429 依次递增."""
EXIT_COOL_CAP = 600.0
MAX_EXIT_TRIES = 3
"""一次请求最多试几个出口 (都 429 才按 ``rate_limited`` 失败; 网络错误也换出口, 用完才失败)."""


def _cool_ladder() -> tuple[float, ...]:
    """(fork) 单个出口连续受限时依次休息的秒数: 设置的首次值, 之后 2 倍、4 倍."""
    first = live("network.archive_exit_cooldown_seconds", EXIT_COOL_LADDER[0])
    return (first, first * 2, first * 4)


type _GateKey = tuple[str, str]


def pooled_plan(client: HttpClient, url: str) -> tuple[ExitRouter, SitePlan, str] | None:
    """URL 的主机在代理池里有不止一个出口时返回 (路由, 出口用法, 主机), 否则 ``None`` (走旧门)."""
    router = client.web_client.exit_router
    if not isinstance(router, ExitRouter):
        return None
    host = httpx.URL(url).host
    plan = router.plan_for(host)
    if plan is None or len(plan.exits) <= 1 or not host:
        return None
    return router, plan, host


class ArchiveGatePool:
    """各 (出口组, 主机) 子门的占用与上次结束时间. 挂在 ``ExitHealth`` 上, 热重载重建网络栈后不丢 (旧门与新门不会并行)."""

    def __init__(self) -> None:
        self._busy: set[_GateKey] = set()
        self._last: dict[_GateKey, float] = {}
        self._cond = asyncio.Condition()

    @staticmethod
    def _key(spec: ExitSpec, host: str) -> _GateKey:
        return (spec.group, host if GATE_PER_HOST else "")

    async def run[T](
        self,
        router: ExitRouter,
        plan: SitePlan,
        host: str,
        call: Callable[[], Awaitable[T]],
        *,
        interval: float,
        queue_limit: float,
        sleep: Callable[[float], Awaitable[None]],
    ) -> T:
        """在某个空闲出口上执行 ``call``. 等空闲出口的时间记进 ``QueueClock``, 最长 ``queue_limit`` 秒
        (``SourceError(TIMEOUT, detail="queue_timeout")``); 全部出口冷却且等不起时 ``SourceError(RATE_LIMITED, detail="cooldown")``;
        一个出口 429 就冷却它 (整站已暂停时直接抛出; 按 ``Retry-After``, 否则 30 / 60 / 120 秒递增, 封顶 600 秒) 并换下一个, 都 429 抛最后一个 429; 没拿到 HTTP 回应的网络错误 (TLS 中途断开、连不上、超时) 同样换下一个出口, 用完 ``MAX_EXIT_TRIES`` 个才抛最后一个错误."""
        health = router.health
        clock = current_queue_clock()
        last_error: RequestError | None = None
        tried = 0
        limit = min(len(plan.exits), live("network.archive_max_exit_tries", MAX_EXIT_TRIES))
        while tried < limit:
            with net_waiting():  # (fork) 任务层让位: 等空闲出口也是排队
                spec = await self._claim(router, plan, host, queue_limit, sleep, clock)
            tried += 1
            key = self._key(spec, host)
            try:
                wait = self._last.get(key, float("-inf")) + interval - time.monotonic()
                if wait > 0:
                    await sleep(wait)  # 补间隔: 这是本出口的节奏, 不算排队
                try:
                    with pin_exit(spec):
                        result = await call()
                except RequestError as exc:
                    if spec.node is not None:  # 离开 Surfshark 节点后只走原线路, 不换别的节点
                        plan = replace(plan, exits=tuple(e for e in plan.exits if e.node is None))
                    if exc.http_status is None:
                        # 没拿到 HTTP 回应 (出口连不上, 或 TLS 被对端中途断开 / 超时等): 这是这个出口的问题, 不是网页的问题, 换下一个出口重试.
                        # 连不上的出口 WebClient 已标不可达; 其余情形不标, 轮转到下一个出口即可 (最多 MAX_EXIT_TRIES 个).
                        last_error = exc
                        continue
                    if exc.http_status != 429:
                        raise
                    retry_after = exc.failure.retry_after if exc.failure else None
                    if health.paused_in(host) > 0:  # 使用 Surfshark 节点的网站可能已整站暂停: 不换出口
                        raise
                    health.cool(
                        spec,
                        host,
                        retry_after,
                        ladder=_cool_ladder(),
                        cap=live("network.archive_exit_cooldown_max_seconds", EXIT_COOL_CAP),
                    )
                    last_error = exc
                    continue
                health.succeed(spec, host)
                if clock is not None:
                    clock.abort = None
                return result
            finally:
                await self._release(key)
        assert last_error is not None
        raise last_error

    async def _release(self, key: _GateKey) -> None:
        # 先同步放门 (不会被取消打断), 再用 shield 通知等门的人: 在这里被取消也不会留下永远占用的子门或漏掉的唤醒.
        self._last[key] = time.monotonic()
        self._busy.discard(key)
        await asyncio.shield(self._notify())

    async def _notify(self) -> None:
        async with self._cond:
            self._cond.notify_all()

    async def _claim(
        self,
        router: ExitRouter,
        plan: SitePlan,
        host: str,
        queue_limit: float,
        sleep: Callable[[float], Awaitable[None]],
        clock: QueueClock | None,
    ) -> ExitSpec:
        """认领一个未不可达、未冷却且子门空闲的出口 (上次结束最早的优先, 即轮转); 认领后该子门记为占用."""
        health = router.health
        start = time.monotonic()
        if clock is not None:
            clock.begin()
        try:
            async with asyncio.timeout(max(0.0, queue_limit)):
                while True:
                    cooling_wait: float | None = None
                    async with self._cond:
                        free: list[ExitSpec] = []
                        busy_ready = False
                        waits: list[float] = []
                        for spec in plan.exits:
                            wait = health.available_in(spec, host)
                            if wait > 0:
                                waits.append(wait)
                            elif self._key(spec, host) in self._busy:
                                busy_ready = True
                            else:
                                free.append(spec)
                        if free:
                            chosen = min(free, key=lambda s: self._last.get(self._key(s, host), float("-inf")))
                            self._busy.add(self._key(chosen, host))
                            return chosen
                        if busy_ready:
                            # 可用的出口都在忙: 等它们放门 (最早冷却的出口恢复也会让我们重新看一遍)
                            timeout = min(waits) if waits else None
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(self._cond.wait(), timeout)
                            continue
                        cooling_wait = min(waits)
                    remaining = queue_limit - (time.monotonic() - start)
                    if (
                        cooling_wait > live("network.archive_all_cooling_wait_seconds", ALL_COOLING_WAIT_MAX)
                        or cooling_wait > remaining
                    ):
                        if clock is not None:
                            clock.abort = "cooldown"
                        raise SourceError(FailureReason.RATE_LIMITED, detail="cooldown")
                    await sleep(cooling_wait)
        except TimeoutError:
            if clock is not None:
                clock.abort = "queue_timeout"
            raise SourceError(FailureReason.TIMEOUT, detail="queue_timeout") from None
        finally:
            if clock is not None:
                clock.end()
