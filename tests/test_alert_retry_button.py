"""(fork) 重算没做成的告警带「再试一次」, 做成即撤."""

import pytest

from amane import failures
from amane.app.alerts import AlertBoard


@pytest.mark.asyncio(loop_scope="function")
async def test_failed_recompute_offers_retry_until_it_succeeds() -> None:
    board = AlertBoard()
    failures.bind(board)
    broken = True

    async def recompute() -> None:
        with failures.watch("rating_recompute", "重算没做成", threshold=1, retry=recompute):
            if broken:
                raise OSError("database is locked")

    try:
        with pytest.raises(OSError):
            await recompute()
        assert board.items()[0].params["retry"] == "rating_recompute"
        broken = False
        action = failures.retry_action("rating_recompute")
        assert action is not None
        await action()
        assert not board.items() and failures.retry_action("rating_recompute") is None
    finally:
        failures.bind(None)
