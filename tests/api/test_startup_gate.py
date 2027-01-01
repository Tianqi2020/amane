"""(fork, Q605) 启动补做在后台跑: 页面和只读接口马上可用, 写请求等补做做完."""

import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from amane.app import bootstrap

from .conftest import API_PREFIX, ui_headers


def _client(app: FastAPI, headers: dict[str, str]) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url=f"http://test{API_PREFIX}/", headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_writes_wait_for_catch_up(app: FastAPI, monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    monkeypatch.setattr("amane.api.app.BACKGROUND_STARTUP", True)
    entered, release = asyncio.Event(), asyncio.Event()
    real = bootstrap.align_site_backfill_priority

    async def slow_step(repo) -> None:
        entered.set()
        await release.wait()
        if fails:
            raise RuntimeError("boom")
        await real(repo)

    monkeypatch.setattr(bootstrap, "align_site_backfill_priority", slow_step)
    ctx = app.router.lifespan_context(app)
    await asyncio.wait_for(ctx.__aenter__(), timeout=60)
    try:
        await asyncio.wait_for(entered.wait(), timeout=60)
        async with _client(app, await ui_headers(app)) as client:
            assert (await client.get("health")).status_code == 200
            assert (await client.get("tasks")).status_code == 200
            write = asyncio.create_task(client.post("tasks/worker/pause"))
            resume = asyncio.create_task(client.get("tasks/resume"))
            done, _ = await asyncio.wait((write, resume), timeout=0.5)
            assert not done
            release.set()
            assert (await asyncio.wait_for(resume, timeout=30)).status_code == 200
            assert (await asyncio.wait_for(write, timeout=30)).status_code == (503 if fails else 200)
            alerts = (await client.get("system/alerts")).text
            assert ("startup:catch_up" in alerts) is fails
    finally:
        release.set()
        await ctx.__aexit__(None, None, None)
