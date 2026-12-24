"""(fork) 只读请求重发时告诉正在跑的任务「第几次、几秒后再试」, 免得任务页只显示运行中."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar

type Report = Callable[[int, int, str], Awaitable[None]]

_report: ContextVar[Report | None] = ContextVar("cloud115_retry_report", default=None)


@contextmanager
def reporting(report: Report) -> Generator[None]:
    token = _report.set(report)
    try:
        yield
    finally:
        _report.reset(token)


async def retrying(attempt: int, attempts: int, wait: float) -> None:
    if (report := _report.get()) is not None:
        await report(0, 0, f"连不上 115, 第 {attempt}/{attempts} 次重发, {wait:g} 秒后再试")
