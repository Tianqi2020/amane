"""取消后迟迟做不完的写盘要在日志里看得见."""

import asyncio

import pytest
from structlog.testing import capture_logs

from amane.utils import settle as settle_module


@pytest.mark.asyncio(loop_scope="function")
async def test_a_write_that_outlives_its_cancel_is_logged_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settle_module, "_SLOW_AFTER_S", 0.02, raising=False)
    write = asyncio.get_running_loop().create_future()

    with capture_logs() as logs:
        waiting = asyncio.create_task(settle_module.settle(write, what="架空写盘"))
        await asyncio.sleep(0)
        waiting.cancel()
        await asyncio.sleep(0.1)
        waiting.cancel()
        await asyncio.sleep(0.1)
        assert not waiting.done()  # 仍然接着等
        write.set_result(None)
        with pytest.raises(asyncio.CancelledError):
            await waiting

    [entry] = [e for e in logs if e["log_level"] == "warning"]
    assert entry["what"] == "架空写盘"
