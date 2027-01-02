"""(fork, Q541) 被强杀后停在 ``writing`` 的「我想要」: 启动时按写入意图退回待办, 不用等别的片排上同步任务."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from amane.api.app import create_app
from amane.app import startup_steps
from amane.app.runtime import AppRuntime
from amane.db.repos.downloads import DownloadRow, DownloadsRepoMixin

if TYPE_CHECKING:
    from fastapi import FastAPI


@pytest.mark.parametrize(
    ("status", "intent", "state", "resumed"),
    [
        ("active", "add_sent", "pending_add", "add_resume"),
        ("canceled", "add_sent", "pending_remove", None),
        ("canceled", None, "none", None),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_startup_releases_rows_left_in_writing(
    app: FastAPI, status: str, intent: str | None, state: str, resumed: str | None
) -> None:
    async with app.router.lifespan_context(app):
        row = DownloadRow(number="ABC-001", status=status, jl_state="writing", jl_intent=intent)
        await app.state.runtime.repo.download_save(row, datetime.now(UTC))
    again = create_app()
    async with again.router.lifespan_context(again):
        kept = await again.state.runtime.repo.download_get("ABC-001")
    assert kept is not None
    assert (kept.jl_state, kept.jl_intent) == (state, resumed)


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_is_refused_while_a_task_runs(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """告警栏「再试一次」时有任务在跑: 这一步抛错, 正在写的行不动."""

    async def broken(*_args: object) -> int:
        raise OSError("database is locked")

    with monkeypatch.context() as at_start:
        at_start.setattr(DownloadsRepoMixin, "download_jl_reset_writing", broken)
        async with app.router.lifespan_context(app):
            steps = startup_steps._current
            assert steps is not None
            row = DownloadRow(number="ABC-001", status="active", jl_state="writing", jl_intent="add_sent")
            await app.state.runtime.repo.download_save(row, datetime.now(UTC))
            at_start.undo()
            monkeypatch.setattr(AppRuntime, "running_task_count", property(lambda _self: 1))

            with pytest.raises(RuntimeError):
                await steps.retry("want_writing")

            kept = await app.state.runtime.repo.download_get("ABC-001")
            assert kept is not None
            assert kept.jl_state == "writing"
