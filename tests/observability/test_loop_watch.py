"""事件循环停住时日志里要有停住的那个函数; 不停时不记."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import pytest
import structlog
from structlog.dev import ConsoleRenderer
from structlog.testing import capture_logs

from amane.observability.loop_watch import watch_event_loop
from tests.helpers import wait_until

if TYPE_CHECKING:
    from collections.abc import Callable


def _hog(seconds: float) -> None:
    time.sleep(seconds)


async def _watched(work: Callable[[], None]) -> list[dict[str, Any]]:
    with capture_logs() as logs:
        task = asyncio.create_task(watch_event_loop(beat=0.02, stall=0.2, sample_after=0.1))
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
    assert blocked[0]["where"][-1].endswith(" _hog") and "observability/test_loop_watch.py" in blocked[0]["where"][-1]
    [resumed] = [log for log in logs if log["event"] == "event loop resumed"]
    assert resumed["blocked_s"] >= 0.9
    for log in logs:  # 控制台也写得出来
        assert log["event"] in str(ConsoleRenderer(colors=False)(None, "warning", dict(log)))


def _first(seconds: float) -> None:
    time.sleep(seconds)


def _second(seconds: float) -> None:
    time.sleep(seconds)


@pytest.mark.asyncio
async def test_samples_tell_which_part_of_the_stall_took_the_time() -> None:
    """第一次报出时的栈是先跑的那个; 次数表里后面占得更久的排第一."""

    def work() -> None:
        _first(0.6)
        _second(2)

    logs = await _watched(work)
    blocked = next(log for log in logs if log["event"] == "event loop blocked")
    assert blocked["where"][-1].endswith(" _first")
    [resumed] = [log for log in logs if log["event"] == "event loop resumed"]
    samples = resumed["samples"]
    assert next(iter(samples)).endswith(" _second")
    assert {place.rsplit(" ", 1)[-1] for place in samples} >= {"_first", "_second"}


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
    await wait_until(lambda: "loop-watch" not in {thread.name for thread in threading.enumerate()})


@pytest.mark.asyncio
async def test_the_blocked_line_renders_for_console_and_json() -> None:
    logs = await _watched(lambda: _hog(0.5))
    blocked = next(log for log in logs if log["event"] == "event loop blocked")
    blocked.pop("log_level")
    for renderer in (structlog.dev.ConsoleRenderer(colors=False), structlog.processors.JSONRenderer()):
        line = str(renderer(None, "warning", dict(blocked)))
        assert "event loop blocked" in line and " _hog" in line
    assert json.loads(str(structlog.processors.JSONRenderer()(None, "warning", dict(blocked))))["where"]
