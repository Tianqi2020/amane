"""主机门按出口各算间隔 (``proxy_pool.EXIT_PACED_HOSTS``): 没有账号的站按 IP 限速, 几个出口能用就几个请求同时进行."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import defaultdict
from typing import Any

import pytest

from amane.config import HotSettings
from amane.crawlers import host_gate
from amane.crawlers.http import HttpClient
from amane.net import proxy_pool
from amane.net.http import RateLimiters, WebClient
from amane.net.proxy_pool import ExitHealth, ExitRouter
from tests.helpers import stub_web_session
from tests.net.test_http import _StubResponse

HOST, OTHER = "paced.test", "other.test"
JP1, JP2 = "http://jp1.exit.test:1", "http://jp2.exit.test:2"
GAP = 0.2


class _Site:
    def __init__(self) -> None:
        self.sent: list[tuple[str | None, float]] = []

    async def request(self, _method: str, _url: str, **kwargs: Any) -> _StubResponse:
        self.sent.append((kwargs.get("proxy"), time.monotonic()))
        await asyncio.sleep(GAP / 2)
        return _StubResponse(content=b"<html>ok</html>")


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> tuple[HttpClient, ExitRouter, _Site]:
    for module in (proxy_pool, host_gate):
        monkeypatch.setattr(module, "EXIT_PACED_HOSTS", {HOST: GAP})
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    hot = HotSettings.model_validate(
        {
            "network": {
                "proxy_exits": {"jp1": {"url": JP1, "region": "jp"}, "jp2": {"url": JP2, "region": "jp"}},
                "default_exits": ["jp1", "jp2"],
            },
            "scraping": {"site_config": {"minnano": {"rate_limit": 100}}},
        }
    )
    limiters = RateLimiters(1000)
    urls = {"minnano": [f"https://{HOST}/"], "avbase": [f"https://{OTHER}/"]}
    router = ExitRouter.from_config(hot, urls, {}, ExitHealth(), limiters)
    assert router is not None
    web = WebClient(limiters=limiters, exit_router=router, max_retries=0)
    site = _Site()
    stub_web_session(monkeypatch, web, site)
    return HttpClient(web), router, site


async def _fetch(client: HttpClient, count: int) -> None:
    async def one(index: int) -> None:
        await host_gate.paced(client, HOST, GAP, lambda: client.get_bytes(f"https://{HOST}/{index}"))

    await asyncio.gather(*(one(i) for i in range(count)))


def _gaps(site: _Site) -> dict[str | None, list[float]]:
    times: dict[str | None, list[float]] = defaultdict(list)
    for proxy, at in site.sent:
        times[proxy].append(at)
    return {proxy: [b - a for a, b in itertools.pairwise(t)] for proxy, t in times.items()}


@pytest.mark.asyncio
async def test_each_exit_keeps_its_own_interval(rig: tuple[HttpClient, ExitRouter, _Site]) -> None:
    client, router, site = rig
    plan = router.plan_for(OTHER)
    assert plan is not None
    router._occupy(plan.exits[0])  # 别的站正占着 jp1: 不能因此都挤到 jp2
    await _fetch(client, 6)
    assert router.lanes(HOST) == 2
    assert [proxy for proxy, _ in site.sent].count(JP1) == 3
    for gaps in _gaps(site).values():
        assert len(gaps) == 2 and min(gaps) >= GAP * 0.9


@pytest.mark.asyncio
async def test_a_cooling_exit_leaves_the_other_at_its_own_pace(rig: tuple[HttpClient, ExitRouter, _Site]) -> None:
    client, router, site = rig
    plan = router.plan_for(HOST)
    assert plan is not None
    router.health.cool(plan.exits[0], HOST, 600)
    await _fetch(client, 3)
    assert router.lanes(HOST) == 1
    assert {proxy for proxy, _ in site.sent} == {JP2}
    gaps = _gaps(site)[JP2]
    assert min(gaps) >= GAP * 0.9
    assert min(gaps) < GAP * 1.45  # 从发出时刻算: 不是响应 (半个间隔) 结束后再等一个间隔


def test_other_hosts_still_go_one_at_a_time(rig: tuple[HttpClient, ExitRouter, _Site]) -> None:
    _client, router, _site = rig
    assert router.plan_for(OTHER) is not None and router.lanes(OTHER) == 1
