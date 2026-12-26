"""存档门: 门内按 Retry-After 退避重试一次、排队时间计量与排队上限."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from amane.crawlers import archive
from amane.crawlers.archive import ArchiveGate, Snapshot, fetch_snapshot_html, find_snapshot, rate_limit_wait
from amane.crawlers.host_gate import paced
from amane.crawlers.http import HttpClient
from amane.crawlers.queue_clock import QueueClock, bind_queue_clock
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure, SourceError
from tests.helpers import LOAD_TOLERANT_TIMEOUT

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
    async def test_retry_after_60_still_waits_then_retries(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_json.side_effect = [_429(60.0), FOUND]
        await find_snapshot(HttpClient(web=web), URL)
        assert _fast == [60.0]

    @pytest.mark.asyncio
    async def test_retry_after_beyond_cap_trips_cooldown_without_retry(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_json.side_effect = [_429(900.0), FOUND]
        client = HttpClient(web=web)
        with pytest.raises(RequestError) as exc_info:
            await find_snapshot(client, URL)
        assert exc_info.value.reason is FailureReason.RATE_LIMITED
        assert _fast == [] and web.get_json.await_count == 1
        # 冷却中: 新来的存档请求 (查询与取页) 不再发出.
        with pytest.raises(SourceError) as cooled:
            await find_snapshot(client, URL + "2")
        assert cooled.value.reason is FailureReason.RATE_LIMITED and cooled.value.detail == "cooldown"
        with pytest.raises(SourceError):
            await fetch_snapshot_html(client, Snapshot(URL, "20190608123456"))
        assert web.get_json.await_count == 1 and web.get_bytes.await_count == 0

    @pytest.mark.asyncio
    async def test_second_429_is_rate_limited_and_not_retried_again(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_json.side_effect = [_429(5.0), _429(5.0), FOUND]
        with pytest.raises(RequestError) as exc_info:
            await find_snapshot(HttpClient(web=web), URL)
        assert exc_info.value.reason is FailureReason.RATE_LIMITED
        assert web.get_json.await_count == 2
        assert _fast == [5.0]
        # 二次 429 也熔断: 门进入冷却 (取第二次的 Retry-After).
        with pytest.raises(SourceError) as cooled:
            await find_snapshot(HttpClient(web=web), URL)
        assert cooled.value.detail == "cooldown" and web.get_json.await_count == 2

    @pytest.mark.asyncio
    async def test_second_429_without_retry_after_cools_down_60s(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorded: list[float] = []
        original = ArchiveGate.cool_down
        monkeypatch.setattr(
            ArchiveGate, "cool_down", lambda self, seconds: (recorded.append(seconds), original(self, seconds))[1]
        )
        web = AsyncMock()
        web.get_json.side_effect = [_429(None), _429(None)]
        with pytest.raises(RequestError):
            await find_snapshot(HttpClient(web=web), URL)
        assert recorded == [60.0]

    @pytest.mark.asyncio
    async def test_queued_requests_fail_fast_when_gate_cools_down(self) -> None:
        web = AsyncMock()
        calls = 0

        async def get_json(url: str, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            raise _429(900.0)

        web.get_json.side_effect = get_json
        client = HttpClient(web=web)
        first = asyncio.create_task(find_snapshot(client, URL))
        await asyncio.sleep(0.01)
        clock = QueueClock()
        with bind_queue_clock(clock):
            queued = asyncio.create_task(find_snapshot(client, URL + "2"))
        results = await asyncio.gather(first, queued, return_exceptions=True)
        assert isinstance(results[0], RequestError)
        assert isinstance(results[1], SourceError) and results[1].detail == "cooldown"
        assert calls == 1 and clock.abort == "cooldown"

    @pytest.mark.asyncio
    async def test_other_errors_are_not_retried_here(self, _fast: list[float]) -> None:
        web = AsyncMock()
        failure = RequestFailure(kind=FailureKind.HTTP_STATUS, status=500, message="HTTP 500")
        web.get_json.side_effect = RequestError("u", failure)
        with pytest.raises(RequestError):
            await find_snapshot(HttpClient(web=web), URL)
        assert web.get_json.await_count == 1 and _fast == []

    @pytest.mark.asyncio
    async def test_gate_is_held_during_backoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """退避期间别的存档请求不能插队: 第二个请求要等第一个 (含重试) 结束才发."""
        events: list[str] = []
        release = asyncio.Event()

        async def slow_sleep(seconds: float) -> None:
            events.append("backoff")
            await release.wait()

        monkeypatch.setattr(archive, "_sleep", slow_sleep)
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
        assert clock.abort is None

    @pytest.mark.asyncio
    async def test_queue_limit_gives_up_without_calling(self) -> None:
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
            await asyncio.wait_for(gate.run(0.0, call, queue_limit=0.1), LOAD_TOLERANT_TIMEOUT)
        assert exc_info.value.reason is FailureReason.TIMEOUT and exc_info.value.detail == "queue_timeout"
        assert 0.09 <= time.monotonic() - t0 < LOAD_TOLERANT_TIMEOUT
        assert clock.abort == "queue_timeout" and 0.09 <= clock.waited() < LOAD_TOLERANT_TIMEOUT
        call.assert_not_awaited()
        release.set()
        await holder
        # 超时没有把锁弄坏: 之后还能正常用.
        assert await gate.run(0.0, AsyncMock(return_value=7)) == 7

    @pytest.mark.asyncio
    async def test_paced_gates_are_not_limited(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``host_gate.paced`` 不传上限: 再久的排队也不抛 queue_timeout, 也不受存档的 GATE_QUEUE_LIMIT 影响."""
        monkeypatch.setattr(archive, "GATE_QUEUE_LIMIT", 0.05)
        monkeypatch.setattr(archive, "QUEUE_TOTAL_LIMIT", 0.05)
        web = AsyncMock()
        client = HttpClient(web=web)

        async def hold() -> str:
            await asyncio.sleep(0.2)
            return "first"

        first = asyncio.create_task(paced(client, "seesaawiki.jp", 0.0, hold))
        await asyncio.sleep(0.01)
        assert await paced(client, "seesaawiki.jp", 0.0, AsyncMock(return_value="second")) == "second"
        assert await first == "first"

    @pytest.mark.asyncio
    async def test_total_queue_limit_accumulates_across_entries(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(archive, "GATE_QUEUE_LIMIT", 5.0)
        monkeypatch.setattr(archive, "QUEUE_TOTAL_LIMIT", 0.25)
        web = AsyncMock()
        web.get_json.return_value = {}
        client = HttpClient(web=web)
        gate = archive._gate_for(client)

        async def occupy(seconds: float) -> asyncio.Task[None]:
            started = asyncio.Event()

            async def hold() -> None:
                started.set()
                await asyncio.sleep(seconds)

            task = asyncio.create_task(gate.run(0.0, hold))
            await started.wait()
            return task

        clock = QueueClock()
        with bind_queue_clock(clock):
            holder = await occupy(0.15)
            await find_snapshot(client, URL)  # 排了约 0.15 秒
            first_wait = clock.waited()
            assert 0.1 <= first_wait < 0.25
            holder2 = await occupy(0.5)
            with pytest.raises(SourceError) as exc_info:
                await find_snapshot(client, URL)  # 累计额度只剩约 0.1 秒
        assert exc_info.value.detail == "queue_timeout"
        assert 0.2 <= clock.waited() < 0.45  # 两次叠加, 没超过 0.25 太多
        await asyncio.gather(holder, holder2)

    @pytest.mark.asyncio
    async def test_abort_cleared_by_later_success(self) -> None:
        gate = ArchiveGate()
        clock = QueueClock()
        clock.abort = "queue_timeout"
        with bind_queue_clock(clock):
            await gate.run(0.0, AsyncMock(return_value=1))
        assert clock.abort is None


class TestCancellation:
    @pytest.mark.asyncio
    async def test_cancel_during_backoff_releases_the_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sleeping = asyncio.Event()

        async def blocked_sleep(seconds: float) -> None:
            sleeping.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(archive, "_sleep", blocked_sleep)
        web = AsyncMock()
        web.get_json.side_effect = [_429(5.0), FOUND]
        client = HttpClient(web=web)
        task = asyncio.create_task(find_snapshot(client, URL))
        await sleeping.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # 锁已放: 之后的请求照常进门 (不是永远排队).
        web.get_json.side_effect = [FOUND]
        monkeypatch.setattr(archive, "_sleep", asyncio.sleep)
        assert await asyncio.wait_for(find_snapshot(client, URL), 2) is not None
