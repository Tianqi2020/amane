"""(fork) 一个任务里出站请求的状态: 正在限速门前排队的个数与正在发送的个数, 工作位软让位据此让出 / 收回.

限速放在项目层面 (每个限速桶按站点、账号、出口各算一份, 跨任务共享), 任务层不再限速: 任务的请求全都在桶前排队时它什么也做不了,
不该占着 worker 的工作位挡住别的任务. 判据只看网络:

- 排队 (``waiting``): 等限速许可、等站点 / 出口的并发名额、等主机门的间隔、等出口冷却结束 (``queue_clock.queue_wait`` 与
  ``WebClient`` 的排队段都记在这里);
- 发送 (``sending``): 已拿到许可、请求在途.

排队数 > 0 且发送数 = 0 连续满 ``park_after`` 秒就调 ``on_idle`` (让位); 一有请求开始发送、或不再有请求排队就调 ``on_busy`` (收回).
``on_idle`` 返回 ``False`` (让位名额满) 时每 ``park_after`` 秒重试一次. 收回不阻塞 (它发生在限速门里).

任务内 ``asyncio.create_task`` 出来的子任务复制上下文, 用的是同一个对象, 计数合在一起. worker 在任务结束时 ``close``: 之后的回调全部不做.
与具体调度无关, 不导入 amane 的其它模块 (``net`` 与 ``crawlers`` 都从这里导入, 不能有包级循环).
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

logger = structlog.get_logger()

PARK_AFTER_SECONDS = 3.0
"""请求全在排队满这么久才让位 (短暂排队不让位, 免得来回切换)."""


class NetActivity:
    """一个任务的出站请求计数与让位判定. 只在事件循环线程里调用."""

    def __init__(
        self,
        on_idle: Callable[[], bool],
        on_busy: Callable[[], None],
        *,
        park_after: float | None = None,
    ) -> None:
        self._on_idle = on_idle
        self._on_busy = on_busy
        self._park_after = PARK_AFTER_SECONDS if park_after is None else park_after
        self.waiting = 0
        self.sending = 0
        self._idle = False
        self._timer: asyncio.TimerHandle | None = None
        self._closed = False

    @property
    def stalled(self) -> bool:
        """请求全在排队: 有排队的, 没有在途的."""
        return self.waiting > 0 and self.sending == 0

    def enter_wait(self) -> None:
        self.waiting += 1
        self._changed()

    def exit_wait(self) -> None:
        self.waiting = max(0, self.waiting - 1)
        self._changed()

    def enter_send(self) -> None:
        self.sending += 1
        self._changed()

    def exit_send(self) -> None:
        self.sending = max(0, self.sending - 1)
        self._changed()

    def close(self) -> None:
        """任务结束: 取消计时, 让位中的收回; 之后的计数变化不再触发任何回调."""
        if self._closed:
            return
        self._cancel_timer()
        self._busy()
        self._closed = True

    def _changed(self) -> None:
        if self._closed:
            return
        try:
            if self.stalled:
                if self._timer is None and not self._idle:
                    self._timer = asyncio.get_running_loop().call_later(self._park_after, self._fire)
            else:
                self._cancel_timer()
                self._busy()
        except Exception:  # 让位出错不能连累请求: 记日志后吞掉
            logger.exception("net activity callback failed")

    def _fire(self) -> None:
        self._timer = None
        if self._closed or not self.stalled or self._idle:
            return
        try:
            accepted = self._on_idle()
        except Exception:
            logger.exception("net activity park failed")
            accepted = False
        if accepted:
            self._idle = True
        else:  # 让位名额满: 过一阵再试 (别的任务收回后名额会空出来), 一直排队就不会有别的事件提醒它
            self._timer = asyncio.get_running_loop().call_later(self._park_after, self._fire)

    def _busy(self) -> None:
        if self._idle:
            self._idle = False
            self._on_busy()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


_ACTIVITY: ContextVar[NetActivity | None] = ContextVar("amane_net_activity", default=None)


def current_activity() -> NetActivity | None:
    return _ACTIVITY.get()


@contextmanager
def bind_activity(activity: NetActivity | None) -> Generator[NetActivity | None]:
    """块内 (含其中创建的子任务) 的请求计入 ``activity``."""
    token = _ACTIVITY.set(activity)
    try:
        yield activity
    finally:
        _ACTIVITY.reset(token)


@contextmanager
def net_waiting() -> Generator[None]:
    """块内在限速门 / 并发名额 / 出口冷却前排队 (只包等待, 不包持有). 没绑定时什么都不做."""
    activity = _ACTIVITY.get()
    if activity is None:
        yield
        return
    activity.enter_wait()
    try:
        yield
    finally:
        activity.exit_wait()


@contextmanager
def net_sending() -> Generator[None]:
    """块内请求在途 (已拿到许可). 没绑定时什么都不做."""
    activity = _ACTIVITY.get()
    if activity is None:
        yield
        return
    activity.enter_send()
    try:
        yield
    finally:
        activity.exit_send()
