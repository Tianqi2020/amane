"""存档门: 门内按 Retry-After 退避重试一次、排队时间计量与排队上限."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from amane.crawlers import archive
from amane.crawlers.archive import ArchiveGate, Snapshot, fetch_snapshot_html, find_snapshot, rate_limit_wait
from amane.crawlers.http import HttpClient
from amane.crawlers.queue_clock import QueueClock, bind_queue_clock
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError

URL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=tst00123/"
FOUND = {"archived_snapshots": {"closest": {"available": True, "status": "200", "timestamp": "20190608123456"}}}


def _429(retry_after: float | None) -> RequestError:
    failure = RequestFailure(kind=FailureKind.HTTP_STATUS, status=429, message="HTTP 429", retry_after=retry_after)
    return RequestError("https://archive.org/x", failure)


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """去掉最小间隔; 假时钟: 门内的等待只记录、不真睡."""
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(archive, "_sleep", fake_sleep)
    return slept


class TestRateLimitWait:
    @pytest.mark.parametrize(
        ("retry_after", "expected"),
        [(12.0, 12.0), (None, 30.0), (0.0, 30.0), (60.0, 60.0), (3600.0, 60.0)],
    )
    def test_default_and_cap(self, retry_after: float | None, expected: float) -> None:
        assert rate_limit_wait(retry_after) == expected


class TestBackoffInGate:
    @pytest.mark.asyncio
    async def test_retry_after_honoured_then_succeeds(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_json.side_effect = [_429(12.0), FOUND]
        snapshot = await find_snapshot(HttpClient(web=web), URL)
        assert snapshot == Snapshot(URL, "20190608123456")
        assert _fast == [12.0]
        assert web.get_json.await_count == 2
        # 429 不交给 WebClient 的通用重试.
        assert all(call.kwargs["fail_fast_statuses"] == frozenset({429}) for call in web.get_json.await_args_list)

    @pytest.mark.asyncio
    async def test_no_retry_after_waits_30(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_bytes.side_effect = [_429(None), b"<html>x</html>"]
        html = await fetch_snapshot_html(HttpClient(web=web), Snapshot(URL, "20190608123456"))
        assert "x" in html
        assert _fast == [30.0]

    @pytest.mark.asyncio
    async def test_wait_is_capped_at_60(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_json.side_effect = [_429(900.0), FOUND]
        await find_snapshot(HttpClient(web=web), URL)
        assert _fast == [60.0]

    @pytest.mark.asyncio
    async def test_second_429_is_rate_limited_and_not_retried_again(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_json.side_effect = [_429(5.0), _429(5.0), FOUND]
        with pytest.raises(RequestError) as exc_info:
            await find_snapshot(HttpClient(web=web), URL)
        assert exc_info.value.reason is FailureReason.RATE_LIMITED
        assert web.get_json.await_count == 2
        assert _fast == [5.0]

    @pytest.mark.asyncio
    async def test_other_errors_are_not_retried_here(self, _fast: list[float]) -> None:
        web = AsyncMock()
        failure = RequestFailure(kind=FailureKind.HTTP_STATUS, status=500, message="HTTP 500")
        web.get_json.side_effect = RequestError("u", failure)
        with pytest.raises(RequestError):
            await find_snapshot(HttpClient(web=web), URL)
        assert web.get_json.await_count == 1 and _fast == []

    @pytest.mark.asyncio
    async def test_gate_is_held_during_backoff(self) -> None:
        """退避期间别的存档请求不能插队: 第二个请求要等第一个 (含重试) 结束才发."""
        events: list[str] = []
        release = asyncio.Event()

        async def slow_sleep(seconds: float) -> None:
            events.append("backoff")
            await release.wait()

        archive._sleep = slow_sleep  # fixture 已在测试后还原
        web = AsyncMock()
        calls = iter([_429(1.0), FOUND, FOUND])

        async def get_json(url: str, **kwargs: object) -> object:
            events.append("call")
            value = next(calls)
            if isinstance(value, Exception):
                raise value
            return value

        web.get_json.side_effect = get_json
        client = HttpClient(web=web)
        first = asyncio.create_task(find_snapshot(client, URL))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(find_snapshot(client, URL + "2"))
        await asyncio.sleep(0.05)
        assert events == ["call", "backoff"]  # 第二个还在排队
        release.set()
        await asyncio.gather(first, second)
        assert events == ["call", "backoff", "call", "call"]


class TestQueueClockAndLimit:
    @pytest.mark.asyncio
    async def test_queue_wait_is_recorded(self) -> None:
        gate = ArchiveGate()
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            started.set()
            await release.wait()

        holder = asyncio.create_task(gate.run(0.0, hold))
        await started.wait()
        clock = QueueClock()
        with bind_queue_clock(clock):
            waiter = asyncio.create_task(gate.run(0.0, AsyncMock(return_value=1)))
        await asyncio.sleep(0.1)
        assert clock.waited() >= 0.09  # 正在排队也算
        release.set()
        await asyncio.gather(holder, waiter)
        waited = clock.waited()
        assert 0.09 <= waited < 1.0
        await asyncio.sleep(0.05)
        assert clock.waited() == waited  # 排完不再增长
        assert not clock.timed_out

    @pytest.mark.asyncio
    async def test_queue_limit_gives_up_without_calling(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(archive, "GATE_QUEUE_LIMIT", 0.1)
        gate = ArchiveGate()
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold() -> None:
            started.set()
            await release.wait()

        holder = asyncio.create_task(gate.run(0.0, hold))
        await started.wait()
        clock = QueueClock()
        call = AsyncMock()
        t0 = time.monotonic()
        with bind_queue_clock(clock), pytest.raises(SourceError) as exc_info:
            await gate.run(0.0, call)
        assert exc_info.value.reason is FailureReason.TIMEOUT and exc_info.value.detail == "queue_timeout"
        assert 0.09 <= time.monotonic() - t0 < 1.0
        assert clock.timed_out and 0.09 <= clock.waited() < 1.0
        call.assert_not_awaited()
        release.set()
        await holder
        # 超时没有把锁弄坏: 之后还能正常用.
        assert await gate.run(0.0, AsyncMock(return_value=7)) == 7
