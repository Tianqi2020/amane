"""(fork) 项目层面的限速桶: 无账号站的默认出口、账号站只用一个出口、Cloudflare 质询暂停出口并换、限速桶统计.

见 ``net/proxy_pool.py`` (``ExitRouter.from_config`` / ``ExitLease.failed``)、``net/bucket_stats.py`` 与 ``docs/dev/proxy-pool.md``.
代理地址全是假的.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import structlog.testing

from amane.config import HotSettings
from amane.net.bucket_stats import BucketRow, BucketStats
from amane.net.errors import RequestError
from amane.net.http import RateLimiters, WebClient
from amane.net.proxy_pool import BLOCK_LADDER, ExitHealth, ExitRouter
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse, _StubSession

JP1 = "http://user:FAKE-PW-1@jp1.exit.test:1001"
JP2 = "http://jp2.exit.test:1002"
OTHER = "http://other.exit.test:1003"
_THREE = {
    "jp1": {"url": JP1, "region": "jp"},
    "jp2": {"url": JP2, "region": "jp"},
    "nonjp": {"url": OTHER, "region": "other"},
}
SITES = {
    "dmm": ["https://dmm.test/"],
    "javdb": ["https://javdb.test/"],
    "avwiki": ["https://avwiki.test/"],  # 站点默认 use_proxy = False
}
CHALLENGE = {"cf-mitigated": "challenge"}


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _hot(default_exits: list[str], sites: dict[str, Any] | None = None) -> HotSettings:
    return HotSettings.model_validate(
        {
            "network": {"proxy_exits": _THREE, "default_exits": default_exits},
            "scraping": {"site_config": sites or {}},
        }
    )


def _router(
    hot: HotSettings, urls: dict[str, list[str]] | None = None, clock: FakeClock | None = None
) -> ExitRouter | None:
    return ExitRouter.from_config(hot, urls or SITES, {}, ExitHealth(clock or FakeClock()), RateLimiters(100))


def _exits(router: ExitRouter | None, host: str) -> list[str] | None:
    plan = router.plan_for(host) if router is not None else None
    return None if plan is None else [s.name for s in plan.exits]


# ---- 无账号站的默认出口 ----


@pytest.mark.parametrize(
    ("sites", "host", "expected"),
    [
        ({}, "dmm.test", ["jp1", "jp2"]),  # 原本走全局代理的无账号站: 改走默认出口
        ({"dmm": {"cookie": {"sid": "x"}}}, "dmm.test", None),  # 配了 cookie: 登录态可能绑 IP, 不动
        ({"dmm": {"proxy": "http://site.exit.test:9"}}, "dmm.test", None),  # 填了专用代理: 照旧
        ({"dmm": {"use_proxy": False}}, "dmm.test", None),  # 直连的站: 照旧
        ({}, "avwiki.test", None),  # 站点默认就直连
        ({}, "javdb.test", None),  # 账号站永远不用默认出口
        ({"dmm": {"proxy_exits": ["nonjp"]}}, "dmm.test", ["nonjp"]),  # 站点自己选了出口: 以站点为准
        ({"dmm": {"exit_region": "non_jp"}}, "dmm.test", None),  # 默认出口都不符地区: 不建计划
        ({"dmm": {"exit_region": "jp"}}, "dmm.test", ["jp1", "jp2"]),
    ],
)
def test_default_exits_apply_only_to_sites_without_account_or_own_route(
    sites: dict[str, Any], host: str, expected: list[str] | None
) -> None:
    assert _exits(_router(_hot(["jp1", "jp2"], sites)), host) == expected


def test_empty_default_exits_changes_nothing() -> None:
    assert _router(_hot([])) is None


def test_default_exit_plan_is_per_exit_and_not_sticky() -> None:
    """每个出口各一份限速与并发名额, 请求交给在途最少的出口; 不粘性, 被限速 (429) 时立刻换."""
    router = _router(_hot(["jp1", "jp2", "@pool"]))
    assert router is not None
    plan = router.plan_for("dmm.test")
    assert plan is not None and plan.scope == "exit" and plan.sticky is False
    assert [s.name for s in plan.exits] == ["jp1", "jp2", "nonjp"]  # @pool 去重后补上剩下的


@pytest.mark.asyncio
async def test_default_exits_spread_requests_over_exits_with_separate_limiters() -> None:
    router = _router(_hot(["jp1", "jp2"]))
    assert router is not None
    first = await router.begin("dmm.test")
    second = await router.begin("dmm.test")
    assert first is not None and second is not None
    assert {first.name, second.name} == {"jp1", "jp2"}
    assert router.limiter(first) is not router.limiter(second)
    first.release()
    second.release()


def test_host_shared_with_a_site_that_keeps_its_route_gets_no_default_exits() -> None:
    """两个站共用一个 host, 其中一个配了 cookie: 这个 host 不加默认出口, 免得带 cookie 的请求换了 IP."""
    urls = {"dmm": ["https://shared.test/a", "https://dmm.test/"], "mgstage": ["https://shared.test/b"]}
    router = _router(_hot(["jp1", "jp2"], {"mgstage": {"cookie": {"adc": "1"}}}), urls)
    assert _exits(router, "shared.test") is None
    assert _exits(router, "dmm.test") == ["jp1", "jp2"]


# ---- 账号站只用一个出口 ----


@pytest.mark.parametrize(
    ("tokens", "expected"),
    [
        (["jp2", "jp1"], ["jp2"]),
        (["@pool"], ["jp1"]),  # 池里的第一个 (设置里的顺序)
        (["nonjp"], ["nonjp"]),
    ],
)
def test_account_site_uses_only_the_first_exit(tokens: list[str], expected: list[str]) -> None:
    with structlog.testing.capture_logs() as logs:
        router = _router(_hot([], {"javdb": {"proxy_exits": tokens}}))
    assert _exits(router, "javdb.test") == expected
    warned = [e for e in logs if e["event"] == "proxy exit account site single"]
    assert bool(warned) == (len(tokens) > 1 or tokens == ["@pool"])
    assert "exit.test" not in str(logs) and "FAKE-PW" not in str(logs)


# ---- Cloudflare 质询: 暂停该出口在该站并换出口 ----


def _client(
    monkeypatch: pytest.MonkeyPatch, hot: HotSettings, session: _StubSession, *, clock: FakeClock | None = None
) -> tuple[WebClient, ExitHealth, BucketStats]:
    health = ExitHealth(clock or FakeClock())
    limiters = RateLimiters(default_rate=1000)
    router = ExitRouter.from_config(hot, SITES, {}, health, limiters)
    stats = BucketStats(clock or FakeClock())
    client = WebClient(limiters=limiters, exit_router=router, bucket_stats=stats, max_retries=0, challenge_rotations=0)
    stub_web_session(monkeypatch, client, session)

    async def no_sleep(_seconds: float, *_a: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    return client, health, stats


@pytest.mark.asyncio
async def test_challenge_pauses_exit_for_an_hour_and_fails_over(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _StubSession(_StubResponse(status=403, headers=CHALLENGE), _StubResponse())
    client, health, _ = _client(monkeypatch, _hot(["jp1", "jp2"]), session)
    with structlog.testing.capture_logs() as logs:
        resp = await client.request("GET", "https://dmm.test/x")
    assert resp.status_code == 200
    assert [c["proxy"] for c in session.calls] == [JP1, JP2]
    row = next(r for r in health.snapshot() if r["name"] == "jp1")
    assert row["cooling"] == {"dmm.test": BLOCK_LADDER[0]} and row["note"] == "challenge @ dmm.test"
    assert any(e["event"] == "proxy exit challenged" and e["exit"] == "jp1" for e in logs)
    assert "FAKE-PW" not in str(logs)


@pytest.mark.asyncio
async def test_challenge_with_fails_fast_still_tries_the_other_exit_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """调用方要求质询立即失败 (转浏览器) 时, 还有别的出口就先换出口重发; 全部出口都被质询才交回."""
    session = _StubSession(_StubResponse(status=403, headers=CHALLENGE))
    client, health, _ = _client(monkeypatch, _hot(["jp1", "jp2"]), session)
    with pytest.raises(RequestError):
        await client.request("GET", "https://dmm.test/x", challenge_fails_fast=True)
    assert [c["proxy"] for c in session.calls] == [JP1, JP2]
    assert {r["name"] for r in health.snapshot() if r["cooling"]} == {"jp1", "jp2"}


@pytest.mark.asyncio
async def test_challenge_pause_climbs_the_ladder_per_exit() -> None:
    """同一出口在同一 host 上连续被质询: 1 小时 → 2 小时 → 4 小时, 到头沿用最后一档; 两个出口各算各的."""
    clock = FakeClock()
    router = _router(_hot(["jp1", "jp2"]), clock=clock)
    assert router is not None
    seen: list[tuple[str, float]] = []
    for _ in range(7):
        lease = await router.begin("dmm.test")
        assert lease is not None
        assert lease.failed(status=403, challenged=True) is True
        seen.append((lease.name, router.health.ready_in(lease.spec.group, "dmm.test")))
        lease.release()
        clock.now += BLOCK_LADDER[-1] + 1  # 等暂停过去, 两个出口都能再被选中
    hour = 3600.0
    assert seen == [
        ("jp1", hour),
        ("jp2", hour),
        ("jp1", 2 * hour),
        ("jp2", 2 * hour),
        ("jp1", 4 * hour),
        ("jp2", 4 * hour),
        ("jp1", 4 * hour),
    ]


@pytest.mark.parametrize(
    ("sites", "default_exits"),
    [
        ({"dmm": {"proxy_exits": ["jp1", "jp2"], "sticky_exit": True}}, []),  # 粘性: 登录态 / 会话绑 IP, 不暂停不换
        ({"dmm": {"proxy_exits": ["jp1"]}}, []),  # 单出口: 无处可换
        ({"javdb": {"proxy_exits": ["jp1"]}}, []),  # 账号站
    ],
)
@pytest.mark.asyncio
async def test_challenge_on_sticky_or_single_exit_does_not_pause(
    monkeypatch: pytest.MonkeyPatch, sites: dict[str, Any], default_exits: list[str]
) -> None:
    session = _StubSession(_StubResponse(status=403, headers=CHALLENGE))
    client, health, _ = _client(monkeypatch, _hot(default_exits, sites), session)
    host = "javdb.test" if "javdb" in sites else "dmm.test"
    with structlog.testing.capture_logs() as logs, pytest.raises(RequestError):
        await client.request("GET", f"https://{host}/x")
    assert {c["proxy"] for c in session.calls} == {JP1}  # 换指纹重发照旧, 出口不换
    assert not [e for e in logs if e["event"] in {"proxy exit failover", "proxy exit challenged"}]
    assert all(not r["cooling"] for r in health.snapshot())


@pytest.mark.asyncio
async def test_plain_403_is_the_sites_business_not_the_exits(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _StubSession(_StubResponse(status=403))
    client, health, _ = _client(monkeypatch, _hot(["jp1", "jp2"]), session)
    with structlog.testing.capture_logs() as logs, pytest.raises(RequestError):
        await client.request("GET", "https://dmm.test/x")
    # 会换一个出口核对一次, 两个都被拒: 谁都不暂停
    assert [e["event"] for e in logs if e["event"].startswith("proxy exit ")].count("proxy exit failover") == 1
    assert not [e for e in logs if e["event"] in {"proxy exit challenged", "proxy exit rejected"}]
    assert all(not r["cooling"] for r in health.snapshot())


# ---- 限速桶统计 ----


def test_bucket_stats_counts_waiting_and_rolling_windows() -> None:
    clock = FakeClock(0.0)
    stats = BucketStats(clock)
    stats.enter_wait("javdb.test", "site")
    stats.exit_wait("javdb.test", "site")
    stats.exit_wait("javdb.test", "site")  # 多撤一次也不会变成负数
    stats.exit_wait("never.test", "direct")  # 没见过的桶: 什么都不做
    stats.sent("javdb.test", "site")
    clock.now = 30 * 60
    stats.sent("javdb.test", "site")
    assert stats.snapshot() == [BucketRow("javdb.test", "site", 0, 2, 2)]
    clock.now = 75 * 60  # 第一个已出 1 小时窗口, 仍在 24 小时内
    assert stats.snapshot() == [BucketRow("javdb.test", "site", 0, 1, 2)]
    clock.now = 25 * 3600  # 都出了 24 小时窗口, 也没人排队: 不再列出
    assert stats.snapshot() == []


def test_bucket_stats_orders_by_waiting_then_recent_use() -> None:
    stats = BucketStats(FakeClock())
    for _ in range(3):
        stats.sent("busy.test", "jp1")
    stats.sent("quiet.test", "jp2")
    stats.enter_wait("javdb.test", "site")
    assert [(r.host, r.exit) for r in stats.snapshot()] == [
        ("javdb.test", "site"),
        ("busy.test", "jp1"),
        ("quiet.test", "jp2"),
    ]


def test_bucket_stats_keeps_at_most_a_day_of_minutes() -> None:
    clock = FakeClock(0.0)
    stats = BucketStats(clock)
    for minute in range(24 * 60 + 30):
        clock.now = minute * 60.0
        stats.sent("cdn.test", "jp1")
    [row] = stats.snapshot()
    assert row.sent_24h == 24 * 60 and row.sent_1h == 60


class _SlowSession(_StubSession):
    def __init__(self, gate: asyncio.Event) -> None:
        super().__init__(_StubResponse())
        self.gate = gate

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        await self.gate.wait()
        return _StubResponse()


@pytest.mark.asyncio
async def test_webclient_reports_queue_and_sent_per_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一主机同时只能 1 个在途: 第二个请求在桶前排队时计 1, 发出后计入发出数; 中途取消的排队也撤掉."""
    limiters = RateLimiters(default_rate=1000)
    limiters.set_max_concurrency("slow.test", 1)
    stats = BucketStats(FakeClock())
    client = WebClient(limiters=limiters, bucket_stats=stats, proxy="http://global.exit.test:9")
    gate = asyncio.Event()
    stub_web_session(monkeypatch, client, _SlowSession(gate))
    first = asyncio.create_task(client.request("GET", "https://slow.test/a"))
    second = asyncio.create_task(client.request("GET", "https://slow.test/b"))
    third = asyncio.create_task(client.request("GET", "https://slow.test/c"))
    for _ in range(20):
        await asyncio.sleep(0)
    assert stats.snapshot() == [BucketRow("slow.test", "global", 2, 1, 1)]
    third.cancel()
    with pytest.raises(asyncio.CancelledError):
        await third
    assert stats.snapshot() == [BucketRow("slow.test", "global", 1, 1, 1)]
    gate.set()
    await asyncio.gather(first, second)
    assert stats.snapshot() == [BucketRow("slow.test", "global", 0, 2, 2)]
