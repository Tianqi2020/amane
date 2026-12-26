"""(fork) 启动时把图片资源的每日维护接进每日循环."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from amane.media.daily_upkeep import DailyImageUpkeep

if TYPE_CHECKING:
    from fastapi import FastAPI


@pytest.mark.asyncio
async def test_startup_hands_the_image_upkeep_to_the_daily_loop(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    handed: list[tuple[Any, ...]] = []

    async def loop(*args: Any) -> None:
        handed.append(args)

    monkeypatch.setattr("amane.app.bootstrap.run_backup_cleanup_daily", loop)
    async with app.router.lifespan_context(app):
        pass
    assert len(handed) == 1 and any(isinstance(arg, DailyImageUpkeep) for arg in handed[0])
