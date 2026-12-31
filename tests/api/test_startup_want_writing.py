"""(fork, Q541) 被强杀后停在 ``writing`` 的「我想要」: 启动时按写入意图退回待办, 不用等别的片排上同步任务."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.api.app import create_app
from amane.db.repos.downloads import DownloadRow

if TYPE_CHECKING:
    from fastapi import FastAPI


@pytest.mark.asyncio(loop_scope="function")
async def test_startup_releases_rows_left_in_writing(app: FastAPI) -> None:
    async with app.router.lifespan_context(app):
        row = DownloadRow(number="ABC-001", status="active", jl_state="writing", jl_intent="add_sent")
        await app.state.runtime.repo.download_save(row, datetime.now(UTC))
    again = create_app()
    async with again.router.lifespan_context(again):
        kept = await again.state.runtime.repo.download_get("ABC-001")
    assert kept is not None
    assert kept.jl_state != "writing"
