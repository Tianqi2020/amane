"""(Q610) 不可打断的最后一段做完了, 期间来的取消作罢."""

import asyncio

import pytest
from structlog.testing import capture_logs

from amane.utils.settle import finish_despite_cancel


@pytest.mark.asyncio
async def test_cancel_during_the_last_step_keeps_the_result() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def write() -> str:
        started.set()
        await release.wait()
        return "done"

    dropped: list[bool] = []

    async def run() -> str:
        result = await finish_despite_cancel(write(), on_dropped=lambda: dropped.append(True))
        await asyncio.sleep(0)  # 取消已作罢, 之后的等待不再抛
        return result

    task = asyncio.create_task(run())
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()

    assert await task == "done"
    assert dropped == [True]


@pytest.mark.asyncio
async def test_cancel_still_raises_when_the_last_step_fails() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def write() -> str:
        started.set()
        await release.wait()
        raise OSError("boom")

    task = asyncio.create_task(finish_despite_cancel(write()))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()

    with capture_logs() as logs, pytest.raises(asyncio.CancelledError):
        await task
    # 任务记的是取消, 写入自己的错只剩日志里看得到
    assert [e["event"] for e in logs] == ["write failed after cancel"]
