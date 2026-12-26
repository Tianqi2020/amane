"""存档门的多出口版 (``crawlers/archive_pool.py``): 429 立刻换出口、冷却递增、全部冷却的等待门槛、排队上限、各出口节奏. 地址是假的."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.config import HotSettings
from amane.crawlers import archive, archive_pool
from amane.crawlers.archive import Snapshot, fetch_snapshot_html, find_snapshot
from amane.crawlers.http import HttpClient
from amane.crawlers.queue_clock import QueueClock, bind_queue_clock
from amane.media.archive_still import SnapshotDownloader
from amane.net.errors import FailureKind, RequestError, RequestFailure, SourceError
from amane.net.http import RateLimiters
from amane.net.proxy_pool import ExitHealth, ExitRouter, pinned_exit
from tests.helpers import LOAD_TOLERANT_TIMEOUT

URL = "https://www.dmm.co.jp/digital/videoa/-/detail/=/cid=tst00123/"
FOUND = {"archived_snapshots": {"closest": {"available": True, "status": "200", "timestamp": "20190608123456"}}}
SITE_URLS = {"wayback_dmm": ["https://archive.org/wayback/available", "https://web.archive.org/web"]}
EXITS = {
    "a": {"url": "http://a.pool.test:1", "region": "jp"},
    "b": {"url": "http://b.pool.test:2", "region": "jp"},
    "c": {"url": "http://c.pool.test:3", "region": "other"},
}


def _429(retry_after: float | None = None) -> RequestError:
    failure = RequestFailure(kind=FailureKind.HTTP_STATUS, status=429, message="HTTP 429", retry_after=retry_after)
    return RequestError("https://archive.org/x", failure)


class Clock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


class FakeWeb:
    """按出口回应: ``plan[出口名]`` 是该出口依次要给的结果 (异常抛出, 其余返回); 记录 (出口名, 主机) 的调用序列."""

    def __init__(
        self, router: ExitRouter | None, plan: dict[str, list[Any]] | None = None, *, hold: float = 0.0
    ) -> None:
        self.exit_router = router
        self.plan = {name: list(items) for name, items in (plan or {}).items()}
        self.calls: list[tuple[str, str, float]] = []
        self.hold = hold

    async def _answer(self, url: str, default: Any, kwargs: dict[str, Any]) -> Any:
        assert kwargs["fail_fast_statuses"] == frozenset({429})
        spec = pinned_exit()
        name = spec.name if spec is not None else "?"
        self.calls.append((name, url.split("/")[2], time.monotonic()))
        if self.hold:
            await asyncio.sleep(self.hold)
        queue = self.plan.get(name)
        item = queue.pop(0) if queue else default
        if isinstance(item, Exception):
            raise item
        return item

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        return await self._answer(url, FOUND, kwargs)

    async def get_bytes(self, url: str, **kwargs: Any) -> bytes:
        return await self._answer(url, b"<html>ok</html>", kwargs)


def _setup(
    *,
    exits: dict[str, dict[str, Any]] | None = None,
    plan: dict[str, list[Any]] | None = None,
    site: dict[str, Any] | None = None,
    hold: float = 0.0,
    clock: Clock | None = None,
) -> tuple[HttpClient, FakeWeb, ExitHealth]:
    hot = HotSettings.model_validate(
        {
            "network": {"proxy_exits": exits if exits is not None else EXITS},
            "scraping": {
                "site_config": {"wayback_dmm": {"proxy_exits": ["@pool"], "sticky_exit": False, **(site or {})}}
            },
        }
    )
    health = ExitHealth(clock or Clock())
    router = ExitRouter.from_config(hot, SITE_URLS, {}, health, RateLimiters(default_rate=100))
    web = FakeWeb(router, plan, hold=hold)
    return HttpClient(web=web), web, health  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """去掉最小间隔; 门里的睡眠只记录 (并推进假时钟), 不真睡."""
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(archive, "_sleep", fake_sleep)
    return slept


class TestFailover:
    @pytest.mark.asyncio
    async def test_429_goes_to_the_next_exit_at_once_without_sleeping(self, _fast: list[float]) -> None:
        client, web, health = _setup(plan={"a": [_429(None)]})
        assert await find_snapshot(client, URL) == Snapshot(URL, "20190608123456")
        assert [c[0] for c in web.calls] == ["a", "b"]
        assert _fast == []  # 不持门干等
        assert health.snapshot()[0]["cooling"] == {"archive.org": 30.0}

    @pytest.mark.asyncio
    async def test_429_cooling_is_per_host_so_the_other_archive_host_keeps_using_the_exit(self) -> None:
        client, web, _ = _setup(plan={"a": [_429(None)]})
        await find_snapshot(client, URL)  # archive.org 上 a 冷却, 换 b
        await fetch_snapshot_html(client, Snapshot(URL, "20190608123456"))  # web.archive.org 上 a 没冷却
        assert [(c[0], c[1]) for c in web.calls] == [
            ("a", "archive.org"),
            ("b", "archive.org"),
            ("a", "web.archive.org"),
        ]

    @pytest.mark.asyncio
    async def test_all_exits_429_fails_with_the_last_429_after_at_most_three_tries(self) -> None:
        many = {f"e{i}": {"url": f"http://e{i}.pool.test:1"} for i in range(5)}
        client, web, _ = _setup(exits=many, plan={name: [_429(None)] for name in many})
        with pytest.raises(RequestError) as err:
            await find_snapshot(client, URL)
        assert err.value.http_status == 429 and len(web.calls) == 3

    @pytest.mark.asyncio
    async def test_non_429_errors_are_not_failed_over(self) -> None:
        boom = RequestError(
            "https://archive.org/x", RequestFailure(kind=FailureKind.HTTP_STATUS, status=500, message="HTTP 500")
        )
        client, web, _ = _setup(plan={"a": [boom]})
        with pytest.raises(RequestError):
            await find_snapshot(client, URL)
        assert len(web.calls) == 1

    @pytest.mark.asyncio
    async def test_network_error_without_http_status_fails_over_to_the_next_exit(self) -> None:
        # 例: TLS 被对端中途断开 (curl 35): 只是这个出口的问题, 不能让整次请求失败
        closed = RequestError(
            "https://web.archive.org/x",
            RequestFailure(kind=FailureKind.CURL, message="curl error: SSL_connect: Connection closed abruptly"),
        )
        client, web, _ = _setup(plan={"a": [closed]})
        assert await fetch_snapshot_html(client, Snapshot(URL, "20190608123456")) == "<html>ok</html>"
        assert [c[0] for c in web.calls] == ["a", "b"]

    @pytest.mark.asyncio
    async def test_429_then_network_error_still_reaches_the_third_exit(self) -> None:
        # ABP-696 的实况: 直连 429 -> 另一个出口 TLS 断开 -> 再换一个出口取到
        closed = RequestError(
            "https://web.archive.org/x", RequestFailure(kind=FailureKind.CURL, message="curl error: Connection closed")
        )
        three = {f"e{i}": {"url": f"http://e{i}.pool.test:1"} for i in range(3)}
        client, web, _ = _setup(exits=three, plan={"e0": [_429(None)], "e1": [closed]})
        assert await fetch_snapshot_html(client, Snapshot(URL, "20190608123456")) == "<html>ok</html>"
        assert [c[0] for c in web.calls] == ["e0", "e1", "e2"]

    @pytest.mark.parametrize(
        ("retry_after", "ladder"),
        [(None, [30.0, 60.0, 120.0, 120.0]), (45.0, [45.0, 45.0, 45.0, 45.0]), (9999.0, [600.0] * 4)],
    )
    @pytest.mark.asyncio
    async def test_cooling_ladder_per_exit_and_host(self, retry_after: float | None, ladder: list[float]) -> None:
        clock = Clock()
        client, _, health = _setup(exits={"a": EXITS["a"], "b": EXITS["b"]}, clock=clock)
        assert client.web_client.exit_router is not None
        spec = client.web_client.exit_router.plan_for("archive.org").exits[0]  # type: ignore[union-attr]
        got = []
        for _ in ladder:
            got.append(
                health.cool(
                    spec,
                    "archive.org",
                    retry_after,
                    ladder=archive_pool.EXIT_COOL_LADDER,
                    cap=archive_pool.EXIT_COOL_CAP,
                )
            )
            clock.now += 10_000
        assert got == ladder

    @pytest.mark.asyncio
    async def test_success_clears_the_consecutive_count_and_abort(self) -> None:
        client, _, health = _setup(plan={"a": [_429(None)]})
        clock = QueueClock()
        clock.abort = "cooldown"
        with bind_queue_clock(clock):
            await find_snapshot(client, URL)
        assert clock.abort is None
        spec = client.web_client.exit_router.plan_for("archive.org").exits[1]  # type: ignore[union-attr]
        assert (
            health.cool(spec, "archive.org", None, ladder=archive_pool.EXIT_COOL_LADDER) == 30.0
        )  # b 成功过: 重新从 30 起


class TestAllCooling:
    @pytest.mark.asyncio
    async def test_waits_when_the_earliest_recovery_is_within_the_threshold(
        self, _fast: list[float], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = Clock()
        client, web, health = _setup(clock=clock)
        plan = client.web_client.exit_router.plan_for("archive.org")  # type: ignore[union-attr]
        for spec, secs in zip(plan.exits, (50, 55, 58), strict=True):  # type: ignore[union-attr]
            health.cool(spec, "archive.org", secs)

        async def advancing_sleep(seconds: float) -> None:
            _fast.append(seconds)
            clock.now += seconds

        monkeypatch.setattr(archive, "_sleep", advancing_sleep)
        await find_snapshot(client, URL)
        assert _fast == [50.0] and web.calls[0][0] == "a"

    @pytest.mark.asyncio
    async def test_gives_up_with_cooldown_when_recovery_is_beyond_the_threshold(self) -> None:
        client, web, health = _setup()
        plan = client.web_client.exit_router.plan_for("archive.org")  # type: ignore[union-attr]
        for spec in plan.exits:  # type: ignore[union-attr]
            health.cool(spec, "archive.org", archive_pool.ALL_COOLING_WAIT_MAX + 1)
        clock = QueueClock()
        with bind_queue_clock(clock), pytest.raises(SourceError) as err:
            await find_snapshot(client, URL)
        assert err.value.detail == "cooldown" and clock.abort == "cooldown" and web.calls == []

    @pytest.mark.asyncio
    async def test_waits_only_as_long_as_the_queue_limit_allows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, _, health = _setup()
        plan = client.web_client.exit_router.plan_for("archive.org")  # type: ignore[union-attr]
        for spec in plan.exits:  # type: ignore[union-attr]
            health.cool(spec, "archive.org", 40)
        monkeypatch.setattr(archive, "GATE_QUEUE_LIMIT", 5.0)
        with pytest.raises(SourceError) as err:
            await find_snapshot(client, URL)
        assert err.value.detail == "cooldown"


class TestRecoveryWait:
    """``archive.recovery_wait``: 存档剧照兜底据此决定等出口恢复还是停."""

    @pytest.mark.asyncio
    async def test_pooled_is_the_earliest_exit_recovery_and_zero_when_one_is_free(self) -> None:
        client, _, health = _setup()
        plan = client.web_client.exit_router.plan_for("archive.org")  # type: ignore[union-attr]
        assert archive.recovery_wait(client, URL.replace("www.dmm.co.jp", "archive.org")) == 0.0
        for spec, secs in zip(plan.exits[:2], (50, 80), strict=True):  # type: ignore[union-attr]
            health.cool(spec, "archive.org", secs)
        assert archive.recovery_wait(client, "https://archive.org/x") == 0.0  # 还剩一个没冷却
        health.cool(plan.exits[2], "archive.org", 65)  # type: ignore[union-attr]
        assert archive.recovery_wait(client, "https://archive.org/x") == 50.0

    @pytest.mark.asyncio
    async def test_single_gate_is_the_remaining_cooldown(self) -> None:
        client, _, _ = _setup(exits={})
        assert archive.recovery_wait(client, "https://archive.org/x") == 0.0
        archive._gate_for(client).cool_down(40.0)
        assert 38.0 < archive.recovery_wait(client, "https://archive.org/x") <= 40.0


class TestQueueAndPace:
    @pytest.mark.asyncio
    async def test_queue_timeout_when_every_exit_is_busy(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, web, _ = _setup(exits={"a": EXITS["a"], "b": EXITS["b"]}, hold=0.4)
        monkeypatch.setattr(archive, "GATE_QUEUE_LIMIT", 0.1)
        running = [asyncio.create_task(find_snapshot(client, URL)) for _ in range(2)]
        await asyncio.sleep(0.05)
        clock = QueueClock()
        with bind_queue_clock(clock), pytest.raises(SourceError) as err:
            await find_snapshot(client, URL)
        assert err.value.detail == "queue_timeout" and clock.abort == "queue_timeout"
        assert clock.waited() >= 0.08
        await asyncio.gather(*running)
        assert len(web.calls) == 2  # 超时放弃的那次一个请求也没发

    @pytest.mark.asyncio
    async def test_each_exit_keeps_its_own_interval_and_uses_free_exits_in_parallel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.2)
        monkeypatch.setattr(archive, "_sleep", asyncio.sleep)  # 这里要真等
        client, web, _ = _setup(exits={"a": EXITS["a"], "b": EXITS["b"]})
        await asyncio.gather(*(find_snapshot(client, URL) for _ in range(4)))
        by_exit: dict[str, list[float]] = {}
        for name, _, at in web.calls:
            by_exit.setdefault(name, []).append(at)
        assert {k: len(v) for k, v in by_exit.items()} == {"a": 2, "b": 2}  # 轮转: 两个出口各得一半
        for times in by_exit.values():
            assert times[1] - times[0] >= 0.18  # 同一出口相邻请求间隔不小于 4 秒的缩放值
        first_two = sorted(t for ts in by_exit.values() for t in ts)[:2]
        assert first_two[1] - first_two[0] < 0.1  # 两个出口的头一个请求不互相等

    @pytest.mark.asyncio
    async def test_one_in_flight_per_exit_and_host(self) -> None:
        client, _, _ = _setup(exits={"a": EXITS["a"], "b": EXITS["b"]}, hold=0.05)
        running = 0
        peak = 0
        original = FakeWeb._answer

        async def tracked(self: FakeWeb, url: str, default: Any, kwargs: dict[str, Any]) -> Any:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                return await original(self, url, default, kwargs)
            finally:
                running -= 1

        FakeWeb._answer = tracked  # type: ignore[method-assign]
        try:
            await asyncio.gather(*(find_snapshot(client, URL) for _ in range(6)))
        finally:
            FakeWeb._answer = original  # type: ignore[method-assign]
        assert peak == 2  # 两个出口, 每个出口同一时刻只有一个


class TestFallbackToLegacyGate:
    @pytest.mark.asyncio
    async def test_single_exit_keeps_the_old_in_gate_backoff(self, _fast: list[float]) -> None:
        """只有一个出口: 整条走旧门 (持门按 Retry-After 等一次再重试), 不冷却出口、不换."""
        client, web, health = _setup(exits={"a": EXITS["a"]}, plan={"?": [_429(12.0)]})  # 旧门不 pin 出口, 桩里记为 "?"
        await find_snapshot(client, URL)
        assert _fast == [12.0] and [c[0] for c in web.calls] == ["?", "?"]
        assert health.snapshot()[0]["cooling"] == {}

    @pytest.mark.asyncio
    async def test_no_router_or_mock_web_uses_the_old_gate(self, _fast: list[float]) -> None:
        web = AsyncMock()
        web.get_json.side_effect = [_429(12.0), FOUND]
        await find_snapshot(HttpClient(web=web), URL)
        assert _fast == [12.0]

    def test_pool_state_lives_on_exit_health_and_survives_rebuilds(self) -> None:
        client, _, health = _setup()
        router = client.web_client.exit_router
        assert router is not None
        first = router.health.extra("archive_gates", archive_pool.ArchiveGatePool)
        hot = HotSettings.model_validate({"network": {"proxy_exits": EXITS}})
        rebuilt = ExitRouter.from_config(hot, SITE_URLS, {}, health, RateLimiters())
        assert rebuilt is not None and rebuilt is not router
        assert rebuilt.health.extra("archive_gates", archive_pool.ArchiveGatePool) is first

    @pytest.mark.asyncio
    async def test_snapshot_download_is_pinned_to_the_claimed_exit(self) -> None:
        seen: list[str] = []

        class Downloader(FakeWeb):
            async def download(self, url: str, dest: Any, **kwargs: Any) -> bool:
                spec = pinned_exit()
                seen.append(spec.name if spec else "?")
                if len(seen) == 1:
                    kwargs["status_out"].append(429)
                    kwargs["retry_after_out"].append(20.0)
                    return False
                return True

        client, _, health = _setup()
        web = Downloader(client.web_client.exit_router)
        raw_url = "https://web.archive.org/web/20190608123456id_/" + URL
        downloader = SnapshotDownloader(web, HttpClient(web=web), raw_url)  # type: ignore[arg-type]
        assert await downloader.download("key", "dest") is True  # type: ignore[arg-type]
        assert seen == ["a", "b"]
        assert health.snapshot()[0]["cooling"] == {"web.archive.org": 20.0}


class TestReleaseAndConnectFailover:
    @pytest.mark.asyncio
    async def test_cancel_at_release_still_frees_the_gate_and_wakes_waiters(self) -> None:
        pool = archive_pool.ArchiveGatePool()
        key = ("g", "archive.org")
        pool._busy.add(key)  # pyright: ignore[reportPrivateUsage]
        woke = asyncio.Event()

        async def waiter() -> None:
            async with pool._cond:  # pyright: ignore[reportPrivateUsage]
                await pool._cond.wait()  # pyright: ignore[reportPrivateUsage]
                woke.set()

        wait_task = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        await pool._cond.acquire()  # pyright: ignore[reportPrivateUsage]  # 让 release 的通知卡在拿锁上
        release_task = asyncio.create_task(pool._release(key))  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0)
        release_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await release_task
        assert key not in pool._busy  # pyright: ignore[reportPrivateUsage]
        pool._cond.release()  # pyright: ignore[reportPrivateUsage]
        await asyncio.wait_for(woke.wait(), LOAD_TOLERANT_TIMEOUT)
        await wait_task

    @pytest.mark.asyncio
    async def test_pinned_connect_failure_moves_on_to_the_next_exit(self) -> None:
        down = RequestError(
            "https://archive.org/x", RequestFailure(kind=FailureKind.CURL, message="curl error: Failed to connect")
        )
        client, web, health = _setup(plan={"a": [down]})

        original = web.get_json

        async def marking(url: str, **kwargs: Any) -> Any:
            spec = pinned_exit()
            try:
                return await original(url, **kwargs)
            except RequestError:
                assert spec is not None
                health.mark_down(spec, "archive.org")  # WebClient 对钉住的出口只标记, 不换
                raise

        web.get_json = marking  # type: ignore[method-assign]
        assert await find_snapshot(client, URL) == Snapshot(URL, "20190608123456")
        assert [c[0] for c in web.calls] == ["a", "b"]
