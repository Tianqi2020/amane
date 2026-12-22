"""事件循环停住时日志里要有停住的那个函数; 不停时不记."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import pytest
from structlog.testing import capture_logs

from amane.observability.loop_watch import watch_event_loop

if TYPE_CHECKING:
    from collections.abc import Callable


def _hog(seconds: float) -> None:
    time.sleep(seconds)


async def _watched(work: Callable[[], None]) -> list[dict[str, Any]]:
    with capture_logs() as logs:
        task = asyncio.create_task(watch_event_loop(beat=0.02, stall=0.2))
        await asyncio.sleep(0.1)
        work()
        await asyncio.sleep(0.1)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    return [dict(log) for log in logs]


@pytest.mark.asyncio
async def test_stall_names_the_blocking_code() -> None:
    logs = await _watched(lambda: _hog(1.0))
    blocked = [log for log in logs if log["event"] == "event loop blocked"]
    assert 1 <= len(blocked) <= 3  # 0.2, 0.4, 0.8 秒各一次, 不是每 0.02 秒一次
    assert blocked[0]["stack"][-1].endswith(" _hog") and "observability/test_loop_watch.py" in blocked[0]["stack"][-1]
    [resumed] = [log for log in logs if log["event"] == "event loop resumed"]
    assert resumed["blocked_s"] >= 0.9


@pytest.mark.asyncio
async def test_other_busy_thread_is_listed() -> None:
    done = threading.Event()

    def spin() -> None:
        while not done.is_set():
            pass

    worker = threading.Thread(target=spin, name="忙线程", daemon=True)
    worker.start()
    try:
        logs = await _watched(lambda: _hog(0.5))
    finally:
        done.set()
        worker.join()
    busy = next(log for log in logs if log["event"] == "event loop blocked")["busy_threads"]
    assert any(item.startswith("忙线程: ") for item in busy)


@pytest.mark.asyncio
async def test_quiet_when_nothing_blocks_and_thread_ends() -> None:
    assert await _watched(lambda: None) == []
    await asyncio.sleep(0.1)
    assert "loop-watch" not in {thread.name for thread in threading.enumerate()}
