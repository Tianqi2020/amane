"""启动时建的 worker 就带站点总闸 (不用等改设置重建), 且匿名登录墙冷却中的站也算发不出请求."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.config.manager import WorkerConfig
from amane.net.anon_wall import anon_walls
from tests.api.conftest import make_app

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_worker_gets_unavailable_sites_including_anon_wall(tmp_path: Path) -> None:
    app = make_app(
        HotSettings(worker=WorkerConfig(shutdown_timeout=0)), tmp_path / "data", tmp_path / "logs", tmp_path / "files"
    )
    anon_walls().reset()
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        worker = app.state.runtime.worker
        assert worker._unavailable_sites is not None, "启动路径没有把 unavailable_sites 传给 worker"
        assert "javdb" not in worker._unavailable_sites()
        anon_walls().configure(1, 30)
        anon_walls().note_wall("javdb")  # 阈值 1: 一次撞墙就暂停
        assert "javdb" in worker._unavailable_sites()
        assert "javdb" in app.state.runtime._unavailable_sites()  # 重建路径同一个构造
    finally:
        anon_walls().reset()
        anon_walls().configure(3, 30)
        await ctx.__aexit__(None, None, None)
