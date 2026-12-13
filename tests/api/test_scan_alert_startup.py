"""启动补算只扫描库同番号告警: 放后台, 不阻塞启动; 关闭时取消."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.app import bootstrap

if TYPE_CHECKING:
    from fastapi import FastAPI


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_does_not_wait_for_alert_rebuild_and_close_cancels_it(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    tasks: list[asyncio.Task[object]] = []

    async def hang(*_: object, **__: object) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.append(task)
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(bootstrap, "_rebuild_scan_alerts", hang)
    ctx = app.router.lifespan_context(app)

    # 补算永远不结束时启动照样完成: 把 create_task 换成 await 这里会超时.
    await asyncio.wait_for(ctx.__aenter__(), 60)
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert not tasks[0].done()
    finally:
        closing = asyncio.ensure_future(ctx.__aexit__(None, None, None))
        done, _ = await asyncio.wait({closing}, timeout=30)  # 关闭时不取消补算任务会一直等它
        assert done, "aclose 没有取消补算任务"
        await closing

    assert tasks[0].cancelled()
