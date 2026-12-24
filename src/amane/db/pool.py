"""(fork) 主库连接池: 按并发给够大小, 等连接超过几秒就告警 (带当时占着连接的是谁、几个在等).

2026 年一次整机变慢时, 一百多个任务同时占着连接, 默认池 (5 + 10) 之外的请求等满 30 秒直接报错, 任务被记成失败.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog
from sqlalchemy import event
from sqlalchemy.pool import AsyncAdaptedQueuePool

logger = structlog.get_logger()

POOL_SIZE = 10
"""常驻连接数."""
MIN_OVERFLOW = 40
"""高峰时最多再开这么多 (用完即关); 并发设得更大时按并发的两倍给."""
WAIT_WARN_S = 5.0
WARN_INTERVAL_S = 30.0
_HOLDER_LIMIT = 30
_KEY = "amane_holder"


def pool_limits(concurrency: int, max_parked: int) -> tuple[int, int]:
    """``(pool_size, max_overflow)``: 一个任务同时最多用两个连接 (读 + 写), 让位中的任务也可能拿着; 页面请求与后台循环靠常驻连接与下限."""
    return POOL_SIZE, max(MIN_OVERFLOW, 2 * (concurrency + max_parked))


def _holder_label() -> str:
    bound = structlog.contextvars.get_contextvars()
    if bound.get("task_id") is not None:
        return f"task {bound['task_id']} {bound.get('task_type', '')}".strip()
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    return current.get_name() if current is not None else "unknown"


class WatchedQueuePool(AsyncAdaptedQueuePool):
    warn_after: float = WAIT_WARN_S

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.holders: dict[int, tuple[str, float]] = {}
        self.waiting = 0
        self._last_warn = float("-inf")

    def connect(self) -> Any:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return super().connect()
        started = time.monotonic()
        label = _holder_label()
        self.waiting += 1
        timer = loop.call_later(self.warn_after, self._warn, label, started)
        try:
            return super().connect()
        finally:
            timer.cancel()
            self.waiting -= 1

    def _warn(self, label: str, started: float) -> None:
        now = time.monotonic()
        if now - self._last_warn < WARN_INTERVAL_S:
            return
        self._last_warn = now
        held = sorted(self.holders.values(), key=lambda item: item[1])
        logger.warning(
            "waiting for a database connection",
            waiter=label,
            waited_s=round(now - started, 1),
            waiting=self.waiting,
            in_use=len(held),
            holders=[f"{name} ({now - since:.0f}s)" for name, since in held[:_HOLDER_LIMIT]],
        )


def watch_holders(sync_engine: Any) -> None:
    """记下每个借出中的连接是谁借的. 事件挂在 engine 上, 池重建 (dispose) 后仍有效."""

    @event.listens_for(sync_engine, "checkout")
    def _checkout(dbapi_conn: Any, record: Any, proxy: Any) -> None:
        pool = sync_engine.pool
        if isinstance(pool, WatchedQueuePool):
            record.info[_KEY] = id(record)
            pool.holders[id(record)] = (_holder_label(), time.monotonic())

    @event.listens_for(sync_engine, "checkin")
    def _checkin(dbapi_conn: Any, record: Any) -> None:
        pool = sync_engine.pool
        if isinstance(pool, WatchedQueuePool):
            pool.holders.pop(id(record), None)
