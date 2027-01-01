"""(fork, Q425) 启动时把片库读写时限接到设置上."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.concurrency import stall
from amane.config import HotSettings

if TYPE_CHECKING:
    from fastapi import FastAPI


@pytest.mark.asyncio
async def test_startup_takes_the_library_io_timeout_from_settings(app: FastAPI) -> None:
    assert HotSettings().worker.library_io_timeout_seconds == 30
    for bad in (0, 601):
        with pytest.raises(ValueError):
            HotSettings.model_validate({"worker": {"library_io_timeout_seconds": bad}})
    async with app.router.lifespan_context(app):
        assert stall.limit() == 30
        app.state.runtime.config.update({"worker": {"library_io_timeout_seconds": 7}})
        assert stall.limit() == 7
