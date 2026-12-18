"""按站点响应头限速 (``net/rate_headers.py``): 解析、记录、放慢、叫停、封顶、没给头的站不受影响."""

from __future__ import annotations

import asyncio

import pytest

from amane.config.manager import NetworkConfig
from amane.net.rate_headers import RateHeaderTracker, apply_rate_settings, parse_rate_headers

NOW = 1_800_000_000.0


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _tracker(**kw: object) -> tuple[RateHeaderTracker, _Clock]:
    clock = _Clock()
    return RateHeaderTracker(clock=clock, sleep=clock.sleep, **kw), clock  # type: ignore[arg-type]


def test_parse_variants() -> None:
    info = parse_rate_headers(
        {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "7", "X-RateLimit-Reset": str(int(NOW) + 30)},
        now_epoch=NOW,
    )
    assert info is not None
    assert (info.limit, info.remaining) == (100, 7)
    assert info.reset_in == pytest.approx(30)
    # 标准写法 + 秒数 + 时长
    std = parse_rate_headers(
        {"RateLimit-Limit": "10", "RateLimit-Remaining": "0", "RateLimit-Reset": "12"}, now_epoch=NOW
    )
    assert std is not None
    assert (std.limit, std.remaining, std.reset_in) == (10, 0, 12)
    dur = parse_rate_headers({"x-ratelimit-reset-requests": "1m30s", "x-ratelimit-remaining-requests": "5"})
    assert dur is not None
    assert dur.reset_in == 90
    structured = parse_rate_headers({"RateLimit": "limit=50, remaining=4, reset=20"})
    assert structured is not None
    assert (structured.limit, structured.remaining, structured.reset_in) == (50, 4, 20)
    retry = parse_rate_headers({"Retry-After": "17"})
    assert retry is not None
    assert retry.retry_after == 17
    assert parse_rate_headers({"Content-Type": "text/html"}) is None


def test_site_without_headers_is_untouched() -> None:
    tracker, _ = _tracker()
    assert tracker.observe("plain.example", "direct", 200, {"Content-Type": "text/html"}) is None
    assert tracker.wait_seconds("plain.example", "direct") == 0
    assert tracker.snapshot() == []


@pytest.mark.asyncio
async def test_low_remaining_spreads_over_reset_window() -> None:
    tracker, clock = _tracker()
    tracker.observe(
        "a.example",
        "direct",
        200,
        {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "10", "X-RateLimit-Reset": "50"},
    )
    # 10/100 = 0.1 <= 0.2: 把剩下的额度摊到 reset 前, 间隔 50 / (10 + 1)
    assert await tracker.pause("a.example", "direct") == pytest.approx(50 / 11)
    assert clock.slept == [pytest.approx(50 / 11)]


@pytest.mark.asyncio
async def test_plenty_of_quota_does_not_wait() -> None:
    tracker, clock = _tracker()
    tracker.observe(
        "a.example",
        "direct",
        200,
        {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "90", "X-RateLimit-Reset": "50"},
    )
    assert await tracker.pause("a.example", "direct") == 0
    assert clock.slept == []


@pytest.mark.asyncio
async def test_exhausted_waits_until_reset() -> None:
    tracker, clock = _tracker()
    tracker.observe(
        "a.example",
        "direct",
        200,
        {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "42"},
    )
    assert await tracker.pause("a.example", "direct") == 42
    assert clock.slept == [42]
    assert tracker.wait_seconds("a.example", "direct") == 0  # 重置后不再等


@pytest.mark.asyncio
async def test_retry_after_on_429_blocks_every_request_of_the_bucket() -> None:
    tracker, clock = _tracker()
    tracker.observe("a.example", "exit1", 429, {"Retry-After": "25"})
    # 别的出口 (别的桶) 不受影响
    assert tracker.wait_seconds("a.example", "exit2") == 0
    waits = await asyncio.gather(tracker.pause("a.example", "exit1"), tracker.pause("a.example", "exit1"))
    assert sorted(waits) == [0, 25]  # 排队的第二个醒来时叫停已过
    assert clock.slept == [25]


@pytest.mark.asyncio
async def test_503_retry_after_is_capped() -> None:
    tracker, clock = _tracker(max_wait=60.0)
    tracker.observe("a.example", "direct", 503, {"Retry-After": "3600"})
    assert await tracker.pause("a.example", "direct") == 60
    assert clock.slept == [60]


@pytest.mark.asyncio
async def test_adaptive_pause_is_serialised_so_waiters_do_not_fire_together() -> None:
    tracker, clock = _tracker()
    tracker.observe(
        "a.example", "direct", 200, {"X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "1", "X-RateLimit-Reset": "20"}
    )
    await asyncio.gather(*(tracker.pause("a.example", "direct") for _ in range(2)))
    # 第一个等 20 / (1 + 1) = 10 秒后发出, 额度用到 0; 第二个排在后面, 额度用完要等到重置 (还剩 10 秒), 两个不会同时发
    assert clock.slept == [10, 10]
    assert tracker.snapshot()[0].throttled == 2


def test_snapshot_reports_latest_values() -> None:
    tracker, clock = _tracker()
    tracker.observe(
        "b.example",
        "direct",
        200,
        {"X-RateLimit-Limit": "60", "X-RateLimit-Remaining": "30", "X-RateLimit-Reset": "10"},
    )
    clock.now += 4
    row = tracker.snapshot()[0]
    assert (row.host, row.exit, row.limit, row.remaining) == ("b.example", "direct", 60, 30)
    assert row.reset_in_s == pytest.approx(6)
    assert row.last_seen_ago_s == pytest.approx(4)


def test_log_is_aggregated_not_per_response(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker, clock = _tracker(log_interval=300.0)
    calls: list[dict[str, object]] = []
    import amane.net.rate_headers as module

    monkeypatch.setattr(module.logger, "info", lambda event, **kw: calls.append({"event": event, **kw}))
    headers = {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "50", "X-RateLimit-Reset": "60"}
    for _ in range(50):
        tracker.observe("c.example", "direct", 200, headers)
    assert len(calls) == 1  # 第一次见到记一条, 之后每 300 秒汇总
    clock.now += 301
    tracker.observe("c.example", "direct", 200, headers)
    assert len(calls) == 2
    assert calls[1]["seen"] == 50


def _net(**kw: object) -> NetworkConfig:
    return NetworkConfig(**kw)  # type: ignore[arg-type]


def test_setting_adapt_switches_waiting() -> None:
    for adapt, expected in ((True, 42.0), (False, 0.0)):
        tracker, _ = _tracker()
        apply_rate_settings(tracker, _net(rate_header_adapt=adapt))
        tracker.observe(
            "a.example",
            "direct",
            200,
            {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "42"},
        )
        assert tracker.wait_seconds("a.example", "direct") == expected


def test_setting_slow_fraction_moves_threshold() -> None:
    results = []
    for fraction in (0.05, 0.5):
        tracker, _ = _tracker()
        apply_rate_settings(tracker, _net(rate_header_slow_fraction=fraction))
        tracker.observe(
            "a.example",
            "direct",
            200,
            {"X-RateLimit-Limit": "100", "X-RateLimit-Remaining": "30", "X-RateLimit-Reset": "31"},
        )
        results.append(tracker.wait_seconds("a.example", "direct"))
    assert results == [0.0, pytest.approx(1.0)]


def test_setting_max_wait_caps_waiting() -> None:
    results = []
    for cap in (10.0, 100.0):
        tracker, _ = _tracker()
        apply_rate_settings(tracker, _net(rate_header_max_wait_seconds=cap))
        tracker.observe("a.example", "direct", 429, {"Retry-After": "90"})
        results.append(tracker.wait_seconds("a.example", "direct"))
    assert results == [10.0, 90.0]


# ---- 接进 WebClient: 记录响应头、429 的 Retry-After 让同一个桶的下一个请求等 ----


class _Resp:
    def __init__(self, status: int, headers: dict[str, str]) -> None:
        self.status_code = status
        self.headers = headers
        self.content = b""
        self.text = ""
        self.cookies: dict[str, str] = {}
        self.quit_now = None

    async def aclose(self) -> None:
        return


class _Session:
    def __init__(self, *responses: _Resp) -> None:
        self._responses = list(responses)
        self.calls = 0

    async def request(self, method: str, url: str, **kwargs: object) -> _Resp:
        self.calls += 1
        return self._responses[min(self.calls - 1, len(self._responses) - 1)]


@pytest.mark.asyncio
async def test_web_client_records_headers_and_waits_after_429(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.net.http import RateLimiters, WebClient
    from tests.helpers import stub_web_session

    tracker, clock = _tracker()
    client = WebClient(max_retries=1, limiters=RateLimiters(default_rate=100), rate_headers=tracker)
    session = _Session(
        _Resp(429, {"Retry-After": "30", "X-RateLimit-Remaining": "0", "X-RateLimit-Limit": "60"}),
        _Resp(200, {"X-RateLimit-Remaining": "59", "X-RateLimit-Limit": "60", "X-RateLimit-Reset": "60"}),
    )
    stub_web_session(monkeypatch, client, session)

    async def no_sleep(_seconds: float) -> None:  # 通用重试间隔不真等
        return

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    await client.request("GET", "https://api.example.com/x")
    assert session.calls == 2
    assert clock.slept == [30]  # 重试前按 Retry-After 等 (而不是通用的 2 秒退避)
    [row] = tracker.snapshot()
    assert (row.host, row.limit, row.remaining, row.last_status) == ("api.example.com", 60, 59, 200)
    await client.close()


@pytest.mark.asyncio
async def test_web_client_without_rate_headers_never_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    from amane.net.http import RateLimiters, WebClient
    from tests.helpers import stub_web_session

    tracker, clock = _tracker()
    client = WebClient(max_retries=0, limiters=RateLimiters(default_rate=100), rate_headers=tracker)
    stub_web_session(monkeypatch, client, _Session(_Resp(200, {"Content-Type": "text/html"})))
    await client.request("GET", "https://plain.example/x")
    assert clock.slept == []
    assert tracker.snapshot() == []
    await client.close()
