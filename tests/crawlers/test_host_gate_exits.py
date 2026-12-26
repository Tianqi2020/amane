"""主机门按出口各算间隔 (``proxy_pool.EXIT_PACED_HOSTS``): 没有账号的站按 IP 限速, 几个出口能用就几个请求同时进行."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import defaultdict
from dataclasses import replace
from typing import Any

import pytest

from amane.config import HotSettings
from amane.crawlers import host_gate
from amane.crawlers.http import HttpClient
from amane.net import proxy_pool
from amane.net.errors import RequestError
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
        self.delay = GAP / 2

    async def request(self, _method: str, _url: str, **kwargs: Any) -> _StubResponse:
        self.sent.append((kwargs.get("proxy"), time.monotonic()))
        await asyncio.sleep(self.delay)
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


def _offsets(site: _Site, begin: float) -> dict[str | None, list[float]]:
    """各出口每次发出时刻距 ``begin`` (开始调用) 多久. 相邻两次的间隔会因前一次醒得晚而变短, 这个偏移只会变大."""
    times: dict[str | None, list[float]] = defaultdict(list)
    for proxy, at in site.sent:
        times[proxy].append(at - begin)
    return times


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
    begin = time.monotonic()
    await _fetch(client, 6)
    assert router.lanes(HOST) == 2
    assert [proxy for proxy, _ in site.sent].count(JP1) == 3
    for sent in _offsets(site, begin).values():
        assert len(sent) == 3 and all(at >= i * GAP * 0.9 for i, at in enumerate(sent)), sent


@pytest.mark.asyncio
async def test_a_cooling_exit_leaves_the_other_at_its_own_pace(rig: tuple[HttpClient, ExitRouter, _Site]) -> None:
    client, router, site = rig
    plan = router.plan_for(HOST)
    assert plan is not None
    router.health.cool(plan.exits[0], HOST, 600)
    site.delay = GAP * 0.9  # 响应慢到接近间隔: 按响应结束算起的话每次要隔 1.9 个间隔, 与下面的上限拉得开
    begin = time.monotonic()
    await _fetch(client, 3)
    assert router.lanes(HOST) == 1
    assert {proxy for proxy, _ in site.sent} == {JP2}
    sent = _offsets(site, begin)[JP2]
    assert all(at >= i * GAP * 0.9 for i, at in enumerate(sent)), sent
    assert min(_gaps(site)[JP2]) < GAP * 1.7  # 从发出时刻算: 不是响应结束后再等一个间隔


def test_other_hosts_still_go_one_at_a_time(rig: tuple[HttpClient, ExitRouter, _Site]) -> None:
    _client, router, _site = rig
    assert router.plan_for(OTHER) is not None and router.lanes(OTHER) == 1


WIKI = "seesaawiki.jp"


class _WikiSite:
    """记每个出口的发出时刻与同时在途数; ``statuses`` 按出口指定状态码."""

    def __init__(self) -> None:
        self.sent: list[tuple[str | None, float]] = []
        self.delay = 0.0
        self.statuses: dict[str | None, int] = {}
        self.active: dict[str | None, int] = defaultdict(int)
        self.peak: dict[str | None, int] = defaultdict(int)
        self.total_peak = 0

    async def request(self, _method: str, _url: str, **kwargs: Any) -> _StubResponse:
        proxy = kwargs["proxy"]
        self.sent.append((proxy, time.monotonic()))
        self.active[proxy] += 1
        self.peak[proxy] = max(self.peak[proxy], self.active[proxy])
        self.total_peak = max(self.total_peak, sum(self.active.values()))
        await asyncio.sleep(self.delay)
        self.active[proxy] -= 1
        status = self.statuses.get(proxy, 200)
        headers = {"Retry-After": "900"} if status == 429 else {}
        return _StubResponse(status=status, headers=headers, content=b"<html>ok</html>")


def _wiki_rig(monkeypatch: pytest.MonkeyPatch) -> tuple[HttpClient, ExitRouter, _WikiSite]:
    monkeypatch.setattr(proxy_pool, "EXIT_PACED_HOSTS", {WIKI: GAP})
    monkeypatch.setattr(host_gate, "EXIT_PACED_HOSTS", {WIKI: GAP})
    monkeypatch.setattr(host_gate, "SLOT_PACED_HOSTS", {WIKI: GAP})
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    wikis = ("sougouwiki", "sougouwiki_film", "avwiki_perfect")
    hot = HotSettings.model_validate(
        {
            "network": {"proxy_exits": {"jp1": {"url": JP1, "region": "jp"}}, "default_exits": ["jp1"]},
            "scraping": {"site_config": {site: {"rate_limit": 100} for site in wikis}},
        }
    )
    limiters = RateLimiters(1000)
    urls = {site: [f"https://{WIKI}"] for site in wikis}
    router = ExitRouter.from_config(hot, urls, {}, ExitHealth(), limiters)
    assert router is not None
    web = WebClient(limiters=limiters, exit_router=router, max_retries=0)
    site = _WikiSite()
    stub_web_session(monkeypatch, web, site)
    return HttpClient(web), router, site


async def _wiki_fetch(client: HttpClient, index: int) -> None:
    await host_gate.paced(client, WIKI, GAP, lambda: client.get_bytes(f"https://{WIKI}/{index}"))


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [GAP / 4, GAP * 1.6], ids=["响应快", "响应比间隔慢"])
async def test_wiki_runs_one_request_per_ip_at_its_own_interval(monkeypatch: pytest.MonkeyPatch, delay: float) -> None:
    client, router, site = _wiki_rig(monkeypatch)
    site.delay = delay
    begin = time.monotonic()
    await asyncio.gather(*(_wiki_fetch(client, i) for i in range(6)))
    assert router.lanes(WIKI) == 2
    assert dict(site.peak) == {None: 1, JP1: 1}  # 两个 IP 都用上, 同一个 IP 不重叠
    if delay > GAP:
        assert site.total_peak == 2
    for sent in _offsets(site, begin).values():  # type: ignore[arg-type]
        assert all(at >= i * GAP * 0.9 for i, at in enumerate(sent)), sent


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_all", [True, False], ids=["整站暂停", "只冷却门"])
async def test_wiki_gate_rests_only_when_every_ip_is_limited(monkeypatch: pytest.MonkeyPatch, pause_all: bool) -> None:
    limits = replace(proxy_pool.HOST_LIMITS[WIKI], pause_all=pause_all)
    monkeypatch.setitem(proxy_pool.HOST_LIMITS, WIKI, limits)
    client, router, site = _wiki_rig(monkeypatch)
    gate = host_gate.gate_for(client, WIKI)
    site.statuses = {None: 429}
    await _wiki_fetch(client, 1)
    assert gate.cooldown_remaining() == 0
    site.statuses = {None: 429, JP1: 429}
    with pytest.raises(RequestError):
        await _wiki_fetch(client, 2)
    if pause_all:  # 整站暂停由路由记着, 门不另外冷却
        assert gate.cooldown_remaining() == 0 and 800 < router.health.paused_in(WIKI) <= 900
    else:
        assert 800 < gate.cooldown_remaining() <= 900
