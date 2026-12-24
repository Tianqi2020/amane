"""(fork) 启动步骤出错: 不向外抛, 告警带「再试一次」, 做成后撤告警."""

import pytest

from amane.app.alerts import AlertBoard
from amane.app.startup_steps import StartupSteps


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_step_is_alerted_and_can_be_retried() -> None:
    board = AlertBoard()
    steps = StartupSteps(board)
    state = {"broken": True}

    async def step() -> int:
        if state["broken"]:
            raise OSError("database is locked")
        return 7

    assert await steps.run("priorities", "启动时任务优先级没对齐", step, 0) == 0
    [alert] = board.items()
    assert alert.params["retry"] == "priorities" and alert.params["title"] == "启动时任务优先级没对齐"
    state["broken"] = False
    await steps.retry("priorities")
    assert not board.items() and not steps.failed


@pytest.mark.asyncio(loop_scope="function")
async def test_ok_step_leaves_no_alert() -> None:
    board = AlertBoard()

    async def step() -> int:
        return 3

    assert await StartupSteps(board).run("x", "y", step, 0) == 3
    assert not board.items()
