"""(fork) 115 搬运 / 换包: 暂时错误先退避; 只读请求重发时写进进度."""

import pytest

from amane.cloud115 import retry_notice
from amane.cloud115.api import Rejected, Throttled, Unreachable
from amane.cloud115.backoff import Backoff


def test_transient_errors_back_off_then_give_up() -> None:
    backoff = Backoff((1.0, 2.0))
    assert [backoff.next_wait(TimeoutError()), backoff.next_wait(Unreachable("x"))] == [1.0, 2.0]
    assert backoff.next_wait(TimeoutError()) is None
    backoff.reset()
    assert backoff.next_wait(TimeoutError()) == 1.0


@pytest.mark.parametrize("error", [Rejected("no"), Throttled("busy"), ValueError("bad")])
def test_other_errors_stop_at_once(error: Exception) -> None:
    assert Backoff().next_wait(error) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_retry_is_reported_to_the_running_task() -> None:
    seen: list[str] = []

    async def report(current: int, total: int, message: str) -> None:
        seen.append(message)

    with retry_notice.reporting(report):
        await retry_notice.retrying(2, 6, 15.0)
    await retry_notice.retrying(3, 6, 45.0)
    assert seen == ["连不上 115, 第 2/6 次重发, 15 秒后再试"]
