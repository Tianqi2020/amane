"""(fork) 使用 Surfshark 节点的网站: 请求怎么分配、被拦时停用节点还是整站暂停、合计限速, 以及没启用时不改变原来的线路."""

from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from curl_cffi import CurlError
from pydantic import ValidationError
from structlog.testing import capture_logs

from amane.app.runtime import unavailable_sites_of
from amane.concurrency.priority import bind_task_priority
from amane.config import HotSettings
from amane.crawlers import archive, host_gate
from amane.crawlers.actor.sites import av_league
from amane.crawlers.actor.sites.av_league import AvLeagueActorCrawler
from amane.crawlers.archive import find_snapshot, find_snapshots_cdx
from amane.crawlers.http import HttpClient
from amane.net import proxy_pool, surfshark_line
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.net.exit_errors import ExitsUnavailable
from amane.net.http import RateLimiters, SpacedLimiter, WebClient, site_proxy_overrides
from amane.net.proxy_pool import (
    BLOCK_LADDER,
    COOL_LADDER,
    PAUSE_FORGET_S,
    PAUSE_LADDER,
    REJECT_THRESHOLD,
    ExitHealth,
    ExitRouter,
)
from amane.net.surfshark import NodeCatalog
from amane.net.surfshark_exits import NODE_REST_LADDER, NodeExitRouter, build_exit_router, line_settings
from amane.net.surfshark_line import (
    EMPTY_SWAP_S,
    LOST_AFTER,
    SWAP_S,
    TRIAL_PASSES,
    NodeLine,
    attach_node_line,
)
from tests.helpers import LOAD_TOLERANT_TIMEOUT, stub_web_session
from tests.net.surfshark_fakes import CODES, PRIVATE_KEY, Clock, FakeMihomo, server_list
from tests.net.test_http import _StubResponse, _StubSession

HOST = "www.av-league.com"
URL = f"https://{HOST}/actress/1.html"
ARCHIVE_URLS = ["https://archive.org/wayback/available", "https://web.archive.org/web"]
MINNANO = "www.minnano-av.com"
MINNANO_URL = f"https://{MINNANO}/actress1.html"
SITE_URLS = {
    "av_league": [f"https://{HOST}"],
    "wayback_dmm": ARCHIVE_URLS,
    "wayback_official": ARCHIVE_URLS,
    "minnano": [f"https://{MINNANO}"],
    "minnano_film": [f"https://{MINNANO}"],
}
GLOBAL = "http://global.exit.test:9"
AA, BB, CC = (FakeMihomo.url(code) for code in ("aa-one", "bb-two", "cc-tri"))
CHALLENGE = {"cf-mitigated": "challenge"}


async def _until(check: Callable[[], object]) -> None:
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while not check():
            await asyncio.sleep(0.001)


class Page(_StubResponse):
    def __init__(self, text: str = '<html><div id="contents"></div></html>') -> None:  # 认得出的 av_league 页
        super().__init__(content=text.encode())
        self.text = text


ACTOR_PAGE = Page()


class ByProxy(_StubSession):
    """每个出口按给出的应答依次回应, 用完后都是 200; 异常照样抛出."""

    def __init__(self, replies: dict[str | None, list[_StubResponse | Exception]] | None = None) -> None:
        super().__init__()
        self.replies = replies or {}

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        queue = self.replies.get(kwargs["proxy"])
        item = queue.pop(0) if queue else Page()
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def proxies(self) -> list[str | None]:
        return [call["proxy"] for call in self.calls]


class Rig:
    """接好节点的 ``WebClient``: 真的路由与 ``NodeLine``, 假的 mihomo 与网站."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.clock = Clock()
        self.health = ExitHealth(self.clock)
        self.mihomo = FakeMihomo()
        self._monkeypatch = monkeypatch

        async def download() -> bytes:
            return server_list()

        async def program() -> Path:
            return Path("mihomo")

        self.line = NodeLine(
            tmp_path / "home",
            NodeCatalog(tmp_path / "servers.json", download),
            program,
            clock=self.clock,
            open_exits=self.mihomo,
            address=self.mihomo.address,
        )
        attach_node_line(self.health, self.line)

    def hot(
        self,
        *,
        surfshark: dict[str, Any] | None = None,
        site: dict[str, Any] | None = None,
        network: dict[str, Any] | None = None,
        cloud115: dict[str, Any] | None = None,
    ) -> HotSettings:
        nodes = {"enabled": True, "private_key": PRIVATE_KEY, "node_count": 2}
        fast = {"rate_limit": 100, "jitter_seconds": 0, "max_concurrency": 0}
        return HotSettings.model_validate(
            {
                "network": {"proxy": GLOBAL, "surfshark": {**nodes, **(surfshark or {})}, **(network or {})},
                "scraping": {"site_config": {"av_league": {**fast, **(site or {})}, "wayback_dmm": fast}},
                "cloud115": cloud115 or {},
            }
        )

    def router(self, hot: HotSettings) -> ExitRouter | None:
        overrides = site_proxy_overrides(hot.scraping.site_config, SITE_URLS)
        return build_exit_router(hot, SITE_URLS, {}, self.health, RateLimiters(default_rate=1000), overrides)

    def unconnected(self, session: _StubSession, hot: HotSettings | None = None) -> WebClient:
        hot = hot or self.hot()
        client = WebClient(
            proxy=hot.network.proxy,
            limiters=RateLimiters(default_rate=1000),
            exit_router=self.router(hot),
            max_retries=0,
        )
        stub_web_session(self._monkeypatch, client, session)
        return client

    async def client(self, session: _StubSession, hot: HotSettings | None = None, site: str = "av_league") -> WebClient:
        client = self.unconnected(session, hot)
        self.line.exits(site)
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while self.line.status().state != "running":
                await asyncio.sleep(0.001)
        return client

    async def revive(self) -> None:
        """等第一次连接失败完再让节点能用: 还没失败完时, 之后的请求不会再开始一次连接."""
        await _until(lambda: self.line.status().state == "failed")
        self.mihomo.dead = set()
        self.clock.now += 3600  # 连接失败后隔一段时间才再试

    def prove(self, *codes: str) -> None:
        for code in codes * TRIAL_PASSES:
            self.line.answered("av_league", code)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    monkeypatch.setattr(surfshark_line, "CHECK_S", 0.001)
    return Rig(tmp_path, monkeypatch)


def _barred(rig: Rig) -> dict[str, list[str]]:
    return {n.code: n.barred_sites for n in rig.line.status().nodes if n.barred_sites}


@pytest.mark.asyncio
class TestRouting:
    async def test_requests_take_turns_on_the_original_route_and_the_nodes(self, rig: Rig) -> None:
        session = ByProxy()
        client = await rig.client(session)
        for _ in range(6):
            await client.request("GET", URL)
            rig.clock.now += 1
        assert Counter(session.proxies) == {GLOBAL: 2, AA: 2, BB: 2}
        await client.request("GET", "https://elsewhere.example.test/x")
        assert session.proxies[-1] == GLOBAL

    async def test_requests_wait_for_the_nodes_once_the_original_route_was_refused(self, rig: Rig) -> None:
        """原线路刚被拒绝过 (还没到冷却的次数), 节点正在连接: 后来的请求等节点, 不再到原线路上失败."""
        jp = ["http://jp1.test:1", "http://jp2.test:1"]
        hot = rig.hot(
            network={"proxy_exits": {f"jp{i}": {"url": url} for i, url in enumerate(jp, 1)}},
            site={"proxy_exits": ["@pool"], "sticky_exit": False, "rate_limit_scope": "exit"},
        )
        rig.mihomo.ready.clear()
        session = ByProxy({url: [_StubResponse(status=403)] * 20 for url in jp})
        client = rig.unconnected(session, hot)
        with pytest.raises(RequestError):
            await client.request("GET", URL)
        refused = len(session.proxies)
        waiting = asyncio.create_task(client.request("GET", URL))
        await _until(lambda: rig.line.changing)
        await asyncio.sleep(0.02)
        assert rig.line.changing and len(session.proxies) == refused
        rig.mihomo.ready.set()
        assert (await waiting).status_code == 200 and session.proxies[refused:] in ([AA], [BB])

    async def test_batch_requests_wait_for_the_first_connection(self, rig: Rig) -> None:
        """重启后的第一批补抓等节点接通, 不先到原线路上请求; 用户手动点的不等."""
        rig.mihomo.ready.clear()
        session = ByProxy({})
        client = rig.unconnected(session, rig.hot())
        with bind_task_priority(-2):
            waiting = asyncio.create_task(client.request("GET", URL))
        await _until(lambda: rig.line.changing)
        await asyncio.sleep(0.02)
        assert rig.line.changing and session.proxies == []
        assert (await client.request("GET", URL)).status_code == 200 and session.proxies == [GLOBAL]
        rig.mihomo.ready.set()
        assert (await waiting).status_code == 200 and session.proxies[1:] in ([AA], [BB])

    async def test_original_route_is_used_until_the_nodes_are_connected(self, rig: Rig) -> None:
        rig.mihomo.dead = set(CODES)
        session = ByProxy()
        client = rig.unconnected(session)
        for _ in range(3):
            await client.request("GET", URL)
            await asyncio.sleep(0.01)
        assert session.proxies == [GLOBAL] * 3
        await _until(lambda: rig.line.status().state == "failed")

    @pytest.mark.parametrize(
        ("site", "network", "original"),
        [
            pytest.param({}, {}, GLOBAL, id="全局代理"),
            pytest.param({"use_proxy": False}, {}, None, id="直连"),
            pytest.param({"proxy": "http://site.test:1"}, {}, "http://site.test:1", id="站点代理"),
            pytest.param(
                {"proxy_exits": ["jp"]},
                {"proxy_exits": {"jp": {"url": "http://jp.test:1"}}},
                "http://jp.test:1",
                id="代理池",
            ),
        ],
    )
    async def test_original_route_follows_the_site_settings(
        self, rig: Rig, site: dict[str, Any], network: dict[str, Any], original: str | None
    ) -> None:
        router = rig.router(rig.hot(site=site, network=network))
        assert isinstance(router, NodeExitRouter)
        plan = router.plan_for(HOST)
        assert plan is not None and [e.proxy for e in plan.exits] == [original]

    async def test_host_gate_lets_every_ip_request_at_the_same_time(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """节点连上之前整站一个一个来, 间隔 6 秒; 连上后三个 IP 同时请求, 间隔按每个 IP 算."""
        waits: list[float] = []

        async def no_sleep(seconds: float) -> None:
            waits.append(round(seconds, 1))

        monkeypatch.setattr(archive, "_sleep", no_sleep)
        monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
        active = peak = 0

        async def call() -> None:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

        async def batch(client: WebClient) -> tuple[int, list[float]]:
            nonlocal peak
            waits.clear()
            peak = 0
            await asyncio.gather(*[host_gate.paced(HttpClient(web=client), HOST, 6.0, call) for _ in range(4)])
            return peak, waits.copy()

        client = rig.unconnected(ByProxy())
        rig.mihomo.dead = set(CODES)
        assert await batch(client) == (1, [6.0, 6.0, 6.0])
        await rig.revive()
        client = await rig.client(ByProxy())
        assert await batch(client) == (3, [2.0, 4.0, 6.0])
        other = await asyncio.gather(
            *[host_gate.paced(HttpClient(web=client), "elsewhere.example.test", 6.0, call) for _ in range(2)]
        )
        assert other == [None, None] and waits[-1] == 6.0

    async def test_a_single_reload_keeps_connection_and_pause(self, rig: Rig) -> None:
        await rig.client(ByProxy())
        router = rig.router(rig.hot())
        assert isinstance(router, NodeExitRouter)
        router.pause_site(HOST, 900, exit_name="x", reason="http_429")
        assert rig.health.paused_sites() == {"av_league"} == unavailable_sites_of(None, None, rig.health)
        again = rig.router(rig.hot())
        assert again is not None and rig.mihomo.running == 1
        with pytest.raises(ExitsUnavailable):
            await again.begin(HOST)


@pytest.mark.asyncio
class TestBlocked:
    @pytest.mark.parametrize(
        "reply",
        [
            pytest.param(_StubResponse(status=403), id="403"),
            pytest.param(_StubResponse(status=429, headers={"Retry-After": "900"}), id="429"),
            pytest.param(_StubResponse(status=403, headers=CHALLENGE), id="人机验证"),
        ],
    )
    async def test_node_blocked_during_trial_is_dropped_and_original_route_answers(
        self, rig: Rig, reply: _StubResponse
    ) -> None:
        session = ByProxy({AA: [reply]})
        client = await rig.client(session)
        await client.request("GET", URL)
        rig.clock.now += 1
        response = await client.request("GET", URL)
        assert response.status_code == 200
        assert session.proxies == [GLOBAL, AA, GLOBAL]  # 不换到别的节点
        assert len({call["impersonate"] for call in session.calls}) == 1  # 也不靠换指纹再试
        assert _barred(rig) == {"aa-one": ["av_league"]}
        assert rig.health.paused_hosts() == {}

    @pytest.mark.parametrize("headers", [CHALLENGE, {}], ids=["人机验证", "403"])
    async def test_proven_node_that_is_blocked_is_dropped_without_pausing(
        self, rig: Rig, headers: dict[str, str]
    ) -> None:
        client = await rig.client(ByProxy({AA: [_StubResponse(status=403, headers=headers)]}))
        rig.prove("aa-one")
        for _ in range(3):
            await client.request("GET", URL)
            rig.clock.now += 1
        assert _barred(rig) == {"aa-one": ["av_league"]} and rig.health.paused_hosts() == {}

    @pytest.mark.parametrize("proven", [True, False], ids=["试用通过", "试用期内"])
    @pytest.mark.parametrize(
        ("headers", "cooled", "replaced"),
        [
            pytest.param({}, NODE_REST_LADDER[0], True, id="没有给时间"),
            pytest.param({"Retry-After": "1800"}, 1800, True, id="按站点给的时间"),
            pytest.param({"Retry-After": "90"}, 90, False, id="换节点之前已经恢复"),
        ],
    )
    async def test_limited_node_is_replaced_while_the_others_keep_working(
        self, rig: Rig, headers: dict[str, str], cooled: float, replaced: bool, proven: bool
    ) -> None:
        session = ByProxy({AA: [_StubResponse(status=429, headers=headers)]})
        client = await rig.client(session)
        router = client.exit_router
        assert router is not None
        if proven:
            rig.prove("aa-one")
        for _ in range(9):
            assert (await client.request("GET", URL)).status_code == 200  # 当次请求回到原线路
            rig.clock.now += 0.1
        assert session.proxies.count(AA) == 1 and router.lanes(HOST) == 2
        assert rig.health.paused_hosts() == {} and _barred(rig) == {"aa-one": ["av_league"]}
        assert rig.line.free_in("av_league") == pytest.approx(cooled, abs=1)
        rig.clock.now += SWAP_S
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            while (CC if replaced else AA) not in session.proxies[9:]:
                await client.request("GET", URL)
                await asyncio.sleep(0.001)
        assert router.lanes(HOST) == 3
        assert rig.mihomo.opened == [["aa-one", "bb-two"], *([["bb-two", "cc-tri"]] if replaced else [])]

    @pytest.mark.parametrize("others", [True, False], ids=["有节点可换", "没有节点可换"])
    async def test_new_nodes_take_over_when_every_ip_is_limited(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch, others: bool
    ) -> None:
        """排队的请求等新节点; 没有节点可换时整站暂停, 到最早恢复的一个为止."""
        monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)

        def limited(seconds: int) -> list[_StubResponse | Exception]:
            return [_StubResponse(status=429, headers={"Retry-After": str(seconds)})]

        session = ByProxy({GLOBAL: limited(1200), AA: limited(900), BB: limited(300)})
        client = await rig.client(session, rig.hot(surfshark={"skip_nodes": [] if others else CODES[2:]}))
        rig.prove("aa-one", "bb-two")
        with pytest.raises(RequestError):
            await client.request("GET", URL)
        for _ in range(2):  # 当次请求只能回到原线路, 而它也被限速
            with pytest.raises(RequestError):
                await client.request("GET", URL)
        assert sorted(session.proxies, key=str) == sorted([GLOBAL, AA, BB]) and rig.health.paused_hosts() == {}
        queued = asyncio.create_task(client.request("GET", URL))
        await asyncio.sleep(0.02)
        assert not queued.done()
        rig.clock.now += EMPTY_SWAP_S
        if others:
            assert (await asyncio.wait_for(queued, 5)).status_code == 200 and session.proxies[-1] == CC
            assert rig.health.paused_hosts() == {}
            return
        with pytest.raises(ExitsUnavailable):
            await asyncio.wait_for(queued, 5)
        left = pytest.approx(300 - EMPTY_SWAP_S, abs=1)
        assert rig.health.paused_hosts() == {HOST: left} and rig.health.paused_sites() == {"av_league"}
        crawler = AvLeagueActorCrawler(HttpClient(web=client))
        with pytest.raises(ExitsUnavailable) as err:
            await crawler.fetch("葵つかさ")
        assert err.value.failure is not None and err.value.failure.retry_after == left
        rig.clock.now += 300
        session.replies[BB] = [ACTOR_PAGE]
        assert await crawler.fetch("葵つかさ") is None and session.proxies[-1] == BB  # 主机门不按原线路的时间冷却

    async def test_challenge_page_on_the_original_route_rests_only_that_ip(self, rig: Rig) -> None:
        """(fork, Q374) 原线路回质询页 (200): 只让这个出口休息, 主机门不冷却, 节点照常."""
        challenge = _StubResponse(content=b"<title>One moment, please...</title>")
        session = ByProxy({GLOBAL: [challenge], AA: [ACTOR_PAGE] * 3, BB: [ACTOR_PAGE] * 3})
        client = await rig.client(session)
        crawler = AvLeagueActorCrawler(HttpClient(web=client))
        with pytest.raises(SourceError):
            await crawler._get(URL)
        assert session.proxies == [GLOBAL]
        assert host_gate.gate_for(HttpClient(web=client), HOST).cooldown_remaining() == 0
        rig.clock.now += 1
        assert await crawler._get(URL) is not None
        assert session.proxies[-1] in {AA, BB}

    @pytest.mark.parametrize("pooled", [False, True], ids=["一个原线路", "两个原线路"])
    @pytest.mark.parametrize(
        ("reply", "refusals", "cooled"),
        [
            pytest.param(_StubResponse(status=429), 1, COOL_LADDER[0], id="429"),
            pytest.param(_StubResponse(status=429, headers={"Retry-After": "900"}), 1, 900, id="按站点给的时间"),
            pytest.param(_StubResponse(status=403), REJECT_THRESHOLD, BLOCK_LADDER[0], id="连续403"),
        ],
    )
    async def test_refused_original_route_rests_while_nodes_keep_working(
        self, rig: Rig, pooled: bool, reply: _StubResponse, refusals: int, cooled: float
    ) -> None:
        """原线路的每个出口各自冷却, 冷却期间只用节点, 主机门也只按节点数放行; 到时间后恢复使用."""
        originals = ["http://jp1.test:1", "http://jp2.test:1"] if pooled else [GLOBAL]
        exits = {f"jp{i}": {"url": url} for i, url in enumerate(originals, 1)}
        hot = rig.hot(
            network={"proxy_exits": exits} if pooled else {},
            site={"proxy_exits": ["@pool"], "sticky_exit": False, "rate_limit_scope": "exit"} if pooled else {},
        )
        session = ByProxy({url: [reply] * 50 for url in originals})
        client = await rig.client(session, hot)
        router = client.exit_router
        assert router is not None and router.lanes(HOST) == len(originals) + 2
        for _ in range(30):
            with contextlib.suppress(RequestError):
                await client.request("GET", URL)
            rig.clock.now += 0.1
            if router.lanes(HOST) == 2:
                break
        assert [session.proxies.count(url) for url in originals] == [refusals] * len(originals)
        for url in originals:
            session.replies[url] = []
        sent = len(session.calls)
        for _ in range(6):
            assert (await client.request("GET", URL)).status_code == 200
            rig.clock.now += 0.1
        assert Counter(session.proxies[sent:]) == {AA: 3, BB: 3}
        assert rig.health.paused_hosts() == {} and _barred(rig) == {}
        rig.clock.now += cooled
        assert router.lanes(HOST) == len(originals) + 2
        for _ in range(len(originals) + 2):
            await client.request("GET", URL)
            rig.clock.now += 0.1
        assert set(originals) <= set(session.proxies[sent + 6 :])

    async def test_node_sites_skip_the_recheck_on_another_exit(self, rig: Rig) -> None:
        """使用节点的网站对 403 另有规则, 不换出口核对; 同一个路由里别的网站照常核对."""
        jp = ["http://jp1.test:1", "http://jp2.test:1"]
        hot = rig.hot(
            surfshark={"sites": ["av_league"]},
            network={"proxy_exits": {f"jp{i}": {"url": url} for i, url in enumerate(jp, 1)}},
            site={"proxy_exits": ["@pool"], "sticky_exit": False, "rate_limit_scope": "exit"},
        )
        del hot.scraping.site_config["wayback_official"]  # 同一主机, 默认固定出口, 合并后不核对
        wayback = hot.scraping.site_config["wayback_dmm"]
        wayback.proxy_exits, wayback.sticky_exit, wayback.rate_limit_scope = ["@pool"], False, "exit"
        rig.mihomo.dead = set(CODES)
        session = ByProxy({jp[0]: [_StubResponse(status=403)]})
        client = rig.unconnected(session, hot)
        response = await client.request("GET", "https://web.archive.org/web/x", rotate_on_block=False)
        assert response.status_code == 200 and session.proxies == jp  # 别的网站: 换出口核对
        rig.clock.now += 1
        session.replies[jp[0]] = [_StubResponse(status=403)]
        with pytest.raises(RequestError):
            await client.request("GET", URL, rotate_on_block=False)
        assert session.proxies[2:] == [jp[0]]  # 使用节点的网站: 不重发

    async def test_refused_request_is_not_sent_again_through_a_node(self, rig: Rig) -> None:
        session = ByProxy({GLOBAL: [_StubResponse(status=429, headers={"Retry-After": "900"})]})
        client = await rig.client(session)
        with pytest.raises(RequestError) as err:
            await client.request("GET", URL)
        assert err.value.http_status == 429 and session.proxies == [GLOBAL]

    @pytest.mark.parametrize("connected", [True, False], ids=["节点已连接", "节点正在连接"])
    async def test_queued_actors_go_on_through_nodes_when_the_original_route_is_limited(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch, connected: bool
    ) -> None:
        """原线路被限速只使那一位演员失败: 主机门不冷却, 节点还在连接时等它连接好."""
        monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
        limited = _StubResponse(status=429, headers={"Retry-After": "900"})
        session = ByProxy({GLOBAL: [limited], AA: [ACTOR_PAGE] * 9, BB: [ACTOR_PAGE] * 9})
        client = await rig.client(session) if connected else rig.unconnected(session)
        crawler = AvLeagueActorCrawler(HttpClient(web=client))

        async def look_up() -> str:
            async with crawler.visit():
                try:
                    await crawler.fetch("葵つかさ")
                except SourceError as exc:
                    return str(exc.reason)
            return "ok"

        assert Counter(await asyncio.gather(*[look_up() for _ in range(6)])) == {"ok": 5, "rate_limited": 1}
        assert session.proxies.count(GLOBAL) == 1 and rig.health.paused_hosts() == {} and _barred(rig) == {}

    async def test_without_nodes_the_gate_rests_after_a_limit(self, rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
        session = ByProxy({GLOBAL: [_StubResponse(status=429, headers={"Retry-After": "900"})]})
        client = rig.unconnected(session, rig.hot(surfshark={"enabled": False}))
        crawler = AvLeagueActorCrawler(HttpClient(web=client))
        for _ in range(3):
            with pytest.raises(SourceError):
                await crawler.fetch("葵つかさ")
        assert len(session.calls) == 1

    async def test_actors_are_looked_up_one_after_another_per_ip(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """节点连接之前一位一位来; 连接之后同时查询的演员数等于 IP 数, 排队的随即补上."""
        monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
        rig.mihomo.dead = set(CODES)
        client = rig.unconnected(ByProxy())
        crawler = AvLeagueActorCrawler(HttpClient(web=client))
        inside = 0
        seen: list[int] = []
        leave = asyncio.Semaphore(0)

        async def look_up() -> None:
            nonlocal inside
            async with crawler.visit():
                inside += 1
                seen.append(inside)
                await leave.acquire()
                inside -= 1

        async with asyncio.TaskGroup() as tasks:
            for _ in range(8):
                tasks.create_task(look_up())
            await _until(lambda: inside >= 1)
            await asyncio.sleep(0.02)
            assert inside == 1
            await rig.revive()
            rig.line.exits("av_league")
            async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
                while rig.line.status().state != "running":
                    await asyncio.sleep(0.001)
            leave.release()
            await _until(lambda: len(seen) >= 4 and inside == 3)
            await asyncio.sleep(0.02)
            assert inside == 3
            for _ in range(7):
                leave.release()
        assert max(seen) == 3 and len(seen) == 8

    async def test_site_pauses_when_every_original_exit_needs_verification(self, rig: Rig) -> None:
        jp = ["http://jp1.test:1", "http://jp2.test:1"]
        hot = rig.hot(
            network={"proxy_exits": {f"jp{i}": {"url": url} for i, url in enumerate(jp, 1)}},
            site={"proxy_exits": ["@pool"], "sticky_exit": False, "rate_limit_scope": "exit"},
        )
        session = ByProxy({url: [_StubResponse(status=403, headers=CHALLENGE)] * 20 for url in jp})
        client = await rig.client(session, hot)
        with pytest.raises(RequestError):
            await client.request("GET", URL)
        assert set(session.proxies) == set(jp)
        assert rig.health.paused_hosts() == {HOST: BLOCK_LADDER[0]}
        sent = len(session.calls)
        with pytest.raises(ExitsUnavailable):
            await client.request("GET", URL)
        assert len(session.calls) == sent

    async def test_unreachable_node_falls_back_and_is_dropped(self, rig: Rig) -> None:
        broken: list[_StubResponse | Exception] = [CurlError("CONNECT tunnel failed, response 502", 56)] * LOST_AFTER
        session = ByProxy({AA: broken})
        client = await rig.client(session)
        for _ in range(12):
            assert (await client.request("GET", URL)).status_code == 200
            rig.clock.now += 1
        assert session.proxies.count(AA) == LOST_AFTER
        for index, proxy in enumerate(session.proxies):
            if proxy == AA:
                assert session.proxies[index + 1] == GLOBAL

    @pytest.mark.parametrize("text", ["<title>One moment, please...</title>", "<title>Checking</title>"])
    async def test_unusable_page_with_status_200_is_retried_on_the_original_route(
        self, rig: Rig, monkeypatch: pytest.MonkeyPatch, text: str
    ) -> None:
        monkeypatch.setattr(av_league, "MIN_INTERVAL", 0)
        page = Page(text)
        session = ByProxy({AA: [page]})
        client = await rig.client(session)
        crawler = AvLeagueActorCrawler(HttpClient(web=client))
        assert await crawler.fetch("葵つかさ") is None
        rig.clock.now += 1
        assert await crawler.fetch("葵つかさ") is None
        assert session.proxies == [GLOBAL, AA, GLOBAL] and _barred(rig) == {"aa-one": ["av_league"]}
        session.replies[GLOBAL] = [Page("<title>One moment, please...</title>")]
        session.replies[BB] = [page]
        rig.clock.now += 1
        with pytest.raises(SourceError):  # 原线路也要验证: 按原来的办法处理, 不再换节点
            await crawler.fetch("葵つかさ")
        assert session.proxies[-2:] == [BB, GLOBAL]


@pytest.mark.asyncio
async def test_archive_429_pauses_both_archive_hosts_without_switching(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    session = ByProxy({None: [_StubResponse(status=429)], GLOBAL: [_StubResponse(status=429)]})
    client = await rig.client(session, rig.hot(surfshark={"sites": ["archive"]}), site="archive")
    http = HttpClient(web=client)
    with pytest.raises(RequestError) as err:
        await find_snapshot(http, "https://www.example.com/a")
    assert err.value.http_status == 429 and len(session.calls) == 1
    assert rig.health.paused_hosts() == dict.fromkeys(("archive.org", "web.archive.org"), PAUSE_LADDER[0])
    with pytest.raises(SourceError):
        await find_snapshot(http, "https://www.example.com/b")
    assert len(session.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("passed", [False, True], ids=["试用期内", "试用通过后"])
async def test_archive_429_on_a_node_drops_the_node(rig: Rig, monkeypatch: pytest.MonkeyPatch, passed: bool) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    session = ByProxy({AA: [_StubResponse(status=429)]})
    client = await rig.client(session, rig.hot(surfshark={"sites": ["archive"]}), site="archive")
    for _ in range(TRIAL_PASSES if passed else 0):
        rig.line.answered("archive", "aa-one")
    archived = HttpClient(web=client)
    while AA not in session.proxies:
        with pytest.raises(SourceError) as failed:  # (fork) 桩应答不是快照清单, 这里只看出口怎么换
            await find_snapshots_cdx(archived, "https://www.example.com/a")
        assert failed.value.reason is FailureReason.SERVER_ERROR
    assert _barred(rig) == {"aa-one": ["archive"]}  # 这次改走原线路, 不换别的节点
    assert session.proxies[-2] == AA and session.proxies[-1] in {None, GLOBAL}
    assert rig.health.paused_hosts() == {}


@pytest.mark.parametrize(
    ("surfshark", "site"),
    [
        pytest.param({"enabled": False}, {}, id="没启用"),
        pytest.param({"sites": []}, {}, id="没选网站"),
        pytest.param({"sites": ["archive"]}, {}, id="没选这个网站"),
        pytest.param({"private_key": " "}, {}, id="没填私钥"),
        pytest.param({}, {"cookie": {"sid": "x"}}, id="填了cookie"),
        pytest.param({}, {"exit_region": "jp"}, id="限定日本出口"),
    ],
)
def test_original_route_is_untouched(rig: Rig, surfshark: dict[str, Any], site: dict[str, Any]) -> None:
    router = rig.router(rig.hot(surfshark=surfshark, site=site))
    assert router is None or router.plan_for(HOST) is None


def test_missing_key_is_reported(rig: Rig) -> None:
    rig.router(rig.hot(surfshark={"private_key": ""}))
    assert rig.line.status().problem == "没有填写 Surfshark 的 WireGuard 私钥"
    rig.router(rig.hot(surfshark={"enabled": False}))
    assert rig.line.status().problem is None


def test_process_without_a_line_never_uses_nodes(rig: Rig) -> None:
    rig.health = ExitHealth(rig.clock)
    assert rig.router(rig.hot()) is None


def test_settings_reach_the_line(rig: Rig) -> None:
    hot = rig.hot(
        surfshark={
            "address": "10.9.9.9",
            "node_count": 5,
            "max_barred": 30,
            "nodes": [" US-NYC ", "us-nyc"],
            "skip_nodes": ["ca-tor"],
            "in_use_urls": [" http://127.0.0.1:9/proxies/a ", ""],
            "idle_minutes": 3,
        },
        cloud115={"repack_line_city": "US-BOS"},
    )
    settings, problem = line_settings(hot)
    assert settings is not None and problem is None
    assert (settings.private_key, settings.address) == (PRIVATE_KEY, "10.9.9.9")
    assert PRIVATE_KEY not in repr(settings)
    assert (settings.count, settings.prefer, settings.skip, settings.idle_s) == (
        5,
        ("us-nyc",),
        {"ca-tor", "us-bos"},
        180,
    )
    assert settings.in_use_urls == ("http://127.0.0.1:9/proxies/a",)
    assert settings.max_barred == 30
    with pytest.raises(ValidationError, match="http://"):
        rig.hot(surfshark={"in_use_urls": ["127.0.0.1:9/proxies/a"]})


@pytest.mark.parametrize(
    ("network", "site", "interval", "jitter"),
    [
        pytest.param({}, {}, 1, 2, id="默认单个IP的十倍"),
        pytest.param({"surfshark": {"total_multiple": 3}}, {}, 10 / 3, 20 / 3, id="单个IP的三倍"),
        pytest.param({"surfshark": {"total_multiple": 1}}, {}, 10, 20, id="一倍等于不加快"),
        pytest.param(
            {
                "proxy_exits": {f"e{i}": {"url": f"http://e{i}.test:1"} for i in range(5)},
                "surfshark": {"total_multiple": 3},
            },
            {"proxy_exits": ["@pool"], "sticky_exit": False, "rate_limit_scope": "exit"},
            2,
            4,
            id="原来的出口更多时不变慢",
        ),
    ],
)
def test_total_rate_of_a_site(
    rig: Rig, network: dict[str, Any], site: dict[str, Any], interval: float, jitter: float
) -> None:
    surfshark = network.pop("surfshark", {})
    hot = rig.hot(surfshark=surfshark, site={"rate_limit": 0.1, "jitter_seconds": 20, **site}, network=network)
    router = rig.router(hot)
    assert isinstance(router, NodeExitRouter)
    total = router.node_hosts[HOST].total
    assert isinstance(total, SpacedLimiter)
    assert (total.base_interval, total.jitter) == (pytest.approx(interval), pytest.approx(jitter))


def test_pause_gets_longer_when_repeated_and_resets_after_a_while() -> None:
    clock = Clock()
    health = ExitHealth(clock)
    for expected in (*PAUSE_LADDER, PAUSE_LADDER[-1]):
        assert health.pause_host(HOST, None) == expected
        assert health.pause_host(HOST, None) == expected  # 暂停期间陆续失败的请求不升档
        clock.now += expected + 1
    clock.now += PAUSE_FORGET_S
    assert health.pause_host(HOST, None) == PAUSE_LADDER[0]
    clock.now += PAUSE_LADDER[0] + 1
    assert health.pause_host(HOST, 1e9) == 3600  # 站点给的时间也封顶
    assert health.paused_in("other.example.test") == 0


def _minnano(rig: Rig, **surfshark: Any) -> HotSettings:
    return rig.hot(surfshark={"sites": ["minnano"], **surfshark})


def _fast_minnano(monkeypatch: pytest.MonkeyPatch) -> None:
    """每个 IP 的间隔缩到可以忽略, 免得按出口的限速桶真的等."""
    limits = proxy_pool.HOST_LIMITS[MINNANO]
    monkeypatch.setitem(proxy_pool.HOST_LIMITS, MINNANO, replace(limits, interval=0.001))
    monkeypatch.setitem(proxy_pool.EXIT_PACED_HOSTS, MINNANO, 0.001)


@pytest.mark.parametrize(("multiple", "times"), [(2.0, 2), (3.0, 3), (10.0, 4)])
def test_minnano_total_rate_is_capped_by_its_own_limit(rig: Rig, multiple: float, times: int) -> None:
    router = rig.router(_minnano(rig, total_multiple=multiple))
    assert isinstance(router, NodeExitRouter)
    found = router.node_hosts[MINNANO]
    assert isinstance(found.total, SpacedLimiter)
    assert found.total.base_interval == pytest.approx(6 / times)  # 站点设置的频率更快时按 6 秒算
    assert found.max_lanes == times


@pytest.mark.asyncio
@pytest.mark.parametrize(("site", "host", "lanes"), [("minnano", MINNANO, 4), ("av_league", HOST, 9)])
async def test_lanes_and_per_ip_interval(rig: Rig, site: str, host: str, lanes: int) -> None:
    hot = rig.hot(surfshark={"sites": [site], "node_count": 8, "total_multiple": 10})
    client = await rig.client(ByProxy(), hot, site=site)
    router = client.exit_router
    assert router is not None and router.lanes(host) == lanes
    lease = await router.begin(host)
    assert lease is not None
    limiter = router.limiter(lease)
    assert isinstance(limiter, SpacedLimiter)
    if site == "minnano":  # 原线路与节点一样, 每个 IP 6 秒
        assert limiter.base_interval == pytest.approx(6)
    lease.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "pause"),
    [
        pytest.param(_StubResponse(status=429, headers={"Retry-After": "900"}), 900, id="429"),
        pytest.param(_StubResponse(status=403, headers=CHALLENGE), PAUSE_LADDER[0], id="人机验证"),
    ],
)
async def test_minnano_pauses_when_two_ips_are_limited(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, reply: _StubResponse, pause: float
) -> None:
    _fast_minnano(monkeypatch)
    session = ByProxy({url: [reply] * 30 for url in (GLOBAL, AA, BB)})
    client = await rig.client(session, _minnano(rig), site="minnano")
    _prove_minnano(rig)  # 没成功过的节点被质询不计入整站暂停
    with capture_logs() as logs:
        for _ in range(4):
            with contextlib.suppress(RequestError):
                await client.request("GET", MINNANO_URL)
            if rig.health.paused_hosts():
                break
    assert rig.health.paused_hosts() == {MINNANO: pause}
    assert rig.health.paused_sites() == {"minnano", "minnano_film"}
    assert [row["reason"] for row in logs if row["event"] == "site paused"] == ["several_ips_limited"]
    assert len(set(session.proxies)) == 2
    sent = len(session.calls)
    with pytest.raises(ExitsUnavailable):
        await client.request("GET", MINNANO_URL)
    assert len(session.calls) == sent
    rig.clock.now += SWAP_S + 1  # 暂停期间不为它换节点
    await asyncio.sleep(0.02)
    assert len(rig.mihomo.opened) == 1
    rig.clock.now += pause
    session.replies.clear()
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while True:  # 换节点时节点暂时不分配
            with contextlib.suppress(RequestError):
                if (await client.request("GET", MINNANO_URL)).status_code == 200:
                    break
            await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_minnano_plain_403_is_not_a_site_limit(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_minnano(monkeypatch)
    session = ByProxy({url: [_StubResponse(status=403)] * 9 for url in (GLOBAL, AA, BB)})
    client = await rig.client(session, _minnano(rig), site="minnano")
    for _ in range(2):
        with contextlib.suppress(RequestError):
            await client.request("GET", MINNANO_URL, rotate_on_block=False)
    assert rig.health.paused_hosts() == {}


def _quick_minnano(rig: Rig) -> HotSettings:
    """站点频率也放开, 同时发的几个请求不用排很久."""
    return rig.hot(surfshark={"sites": ["minnano"]}, network={"rate_limits": {MINNANO: 100}})


def _prove_minnano(rig: Rig, *codes: str) -> None:
    for code in (codes or ("aa-one", "bb-two")) * TRIAL_PASSES:
        rig.line.answered("minnano", code)


async def _burst(client: WebClient, url: str, **kwargs: Any) -> None:
    """同时发几个请求, 各个 IP 都分到."""
    await asyncio.gather(*(client.request("GET", url, **kwargs) for _ in range(9)), return_exceptions=True)


def _barred_for(rig: Rig, site: str) -> set[str]:
    return {node.code for node in rig.line.status().nodes if site in node.barred_sites}


@pytest.mark.asyncio
async def test_minnano_new_nodes_challenged_do_not_pause_the_site(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_minnano(monkeypatch)
    session = ByProxy({url: [_StubResponse(status=403, headers=CHALLENGE)] * 30 for url in (AA, BB)})
    client = await rig.client(session, _quick_minnano(rig), site="minnano")
    await _burst(client, MINNANO_URL)
    assert _barred_for(rig, "minnano") == {"aa-one", "bb-two"}
    assert rig.health.paused_hosts() == {}


@pytest.mark.asyncio
async def test_minnano_stops_taking_new_nodes_after_the_limit(rig: Rig) -> None:
    await rig.client(ByProxy(), _minnano(rig), site="minnano")

    def usable() -> set[str | None]:
        return {spec.node for spec in rig.line.exits("minnano")}

    with capture_logs() as logs:
        for index in range(5):
            rig.line.bar("minnano", f"new-{index}", "http_403", max_new_blocked=6)
        rig.line.answered("minnano", "aa-one")  # 有新节点成功: 从头数
        for index in range(5, 10):
            rig.line.bar("minnano", f"new-{index}", "challenge", max_new_blocked=6)
        rig.line.bar("minnano", "new-9", "challenge", max_new_blocked=6)  # 同一个节点只算一次
        assert usable() == {"aa-one", "bb-two"}
        rig.line.bar("minnano", "new-10", "challenge", max_new_blocked=6)
    assert usable() == {"aa-one"}  # 只剩成功过的
    assert [row["site"] for row in logs if row["event"] == "surfshark new nodes stopped"] == ["minnano"]


@pytest.mark.asyncio
async def test_challenge_page_is_not_a_success_of_a_new_node(rig: Rig) -> None:
    await rig.client(ByProxy(), _minnano(rig), site="minnano")
    rig.line.answered("minnano", "aa-one")  # 200 的质询页先记成了成功
    rig.line.bar("minnano", "aa-one", "challenge_page", max_new_blocked=1)
    assert rig.line.exits("minnano") == ()


@pytest.mark.asyncio
async def test_sites_without_a_limit_keep_taking_new_nodes(rig: Rig) -> None:
    await rig.client(ByProxy())
    for index in range(10):
        rig.line.bar("av_league", f"new-{index}", "http_403")
    assert {spec.node for spec in rig.line.exits("av_league")} == {"aa-one", "bb-two"}


@pytest.mark.asyncio
async def test_first_request_refused_counts_toward_the_minnano_limit(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_minnano(monkeypatch)
    limits = proxy_pool.HOST_LIMITS[MINNANO]
    monkeypatch.setitem(proxy_pool.HOST_LIMITS, MINNANO, replace(limits, max_new_blocked=1))
    session = ByProxy({url: [_StubResponse(status=403)] * 9 for url in (AA, BB)})
    client = await rig.client(session, _quick_minnano(rig), site="minnano")
    with capture_logs() as logs:
        await _burst(client, MINNANO_URL, rotate_on_block=False)
    assert any(row["event"] == "surfshark new nodes stopped" for row in logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sites", "barred_by", "count", "excluded"),
    [
        pytest.param(("av_league",), ("av_league",), 3, True, id="只用一个网站"),
        pytest.param(("av_league", "minnano"), ("minnano",), 3, False, id="干净的不够时用只有一个网站拦的补足"),
        pytest.param(("av_league", "minnano"), ("minnano",), 2, True, id="干净的够用时不选部分网站停用的"),
        pytest.param(("av_league", "minnano"), ("av_league", "minnano"), 3, True, id="每个网站都拦"),
    ],
)
async def test_barred_node_is_only_used_to_fill_up(
    rig: Rig, sites: tuple[str, ...], barred_by: tuple[str, ...], count: int, excluded: bool
) -> None:
    # 只留 aa / bb / cc 三个节点可选
    hot = rig.hot(surfshark={"sites": list(sites), "node_count": count, "skip_nodes": list(CODES[3:])})
    await rig.client(ByProxy(), hot, site=sites[0])
    for site in sites:
        rig.line.exits(site)
    for site in barred_by:
        rig.line.bar(site, "aa-one", "http_403")
    settings, _ = line_settings(hot)
    assert settings is not None
    chosen = await rig.line._choose(settings)  # pyright: ignore[reportPrivateUsage]
    assert ("aa-one" not in {node.code for node in chosen}) is excluded


@pytest.mark.asyncio
async def test_missing_image_on_minnano_blames_nobody(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_minnano(monkeypatch)
    session = ByProxy({url: [_StubResponse(status=403)] * 9 for url in (GLOBAL, AA, BB)})
    client = await rig.client(session, _quick_minnano(rig), site="minnano")
    await _burst(client, f"https://{MINNANO}/p_actress_125_125/009/1.jpg")
    assert {AA, BB} <= set(session.proxies)
    assert _barred_for(rig, "minnano") == set()
    assert rig.health.paused_hosts() == {}


@pytest.mark.asyncio
async def test_request_waiting_for_a_permit_is_not_sent_after_the_site_pauses(rig: Rig) -> None:
    client = await rig.client(ByProxy(), _minnano(rig), site="minnano")
    router = client.exit_router
    assert router is not None
    lease = await router.begin(MINNANO)
    assert lease is not None
    rig.health.pause_host(MINNANO, 600, ("minnano", "minnano_film"))
    with pytest.raises(ExitsUnavailable):
        lease.confirm()
    lease.release()


def test_minnano_total_rate_with_default_exits_and_nodes(rig: Rig) -> None:
    hot = rig.hot(
        surfshark={"sites": ["minnano"], "total_multiple": 10},
        network={
            "proxy_exits": {
                "jp1": {"url": "http://jp1.exit.test:1", "region": "jp"},
                "jp2": {"url": "http://jp2.exit.test:2", "region": "jp"},
            },
            "default_exits": ["jp1", "jp2"],
        },
    )
    router = rig.router(hot)
    assert isinstance(router, NodeExitRouter)
    found = router.node_hosts[MINNANO]
    originals = len(found.base.exits)
    assert originals >= 2 and isinstance(found.total, SpacedLimiter)
    assert found.total.base_interval == pytest.approx(6 / max(4, originals))
    assert found.max_lanes == max(4, originals)


@pytest.mark.asyncio
async def test_image_403_from_a_node_is_retried_once_on_the_original_route(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fast_minnano(monkeypatch)
    image = f"https://{MINNANO}/p_actress_125_125/009/1.jpg"
    refused = [_StubResponse(status=403)] * 9
    session = ByProxy({url: list(refused) for url in (GLOBAL, AA, BB)})
    client = await rig.client(session, _quick_minnano(rig), site="minnano")
    router = client.exit_router
    assert router is not None
    for _ in range(4):
        sent = len(session.calls)
        with pytest.raises(RequestError):
            await client.request("GET", image)
        used = session.proxies[sent:]
        assert used in ([GLOBAL], [AA, GLOBAL], [BB, GLOBAL])
    assert _barred_for(rig, "minnano") == set()
    assert {AA, BB} & set(session.proxies)


@pytest.mark.asyncio
async def test_missing_image_keeps_the_fingerprint(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _fast_minnano(monkeypatch)
    session = ByProxy({url: [_StubResponse(status=403)] * 9 for url in (GLOBAL, AA, BB)})
    client = await rig.client(session, _quick_minnano(rig), site="minnano")
    with pytest.raises(RequestError):
        await client.request("GET", f"https://{MINNANO}/p_actress_125_125/009/1.jpg")
    session.replies.clear()
    await client.request("GET", MINNANO_URL)
    assert len({call["impersonate"] for call in session.calls}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("barred", "prefer"),
    [
        pytest.param(CODES[:5], (), id="一半以上被拦"),
        pytest.param(("cc-tri", "dd-for"), ("cc-tri", "dd-for"), id="指定的节点恰好被拦"),
    ],
)
async def test_nodes_barred_for_one_site_are_still_replaced(
    rig: Rig, barred: tuple[str, ...], prefer: tuple[str, ...]
) -> None:
    hot = rig.hot(surfshark={"sites": ["av_league", "minnano"], "nodes": list(prefer)})
    await rig.client(ByProxy(), hot)
    rig.line.exits("minnano")
    for code in barred:
        rig.line.bar("av_league", code, "http_403")
    rig.line.answered("minnano", barred[0])
    settings, _ = line_settings(hot)
    assert settings is not None
    chosen = await rig.line._choose(settings)  # pyright: ignore[reportPrivateUsage]
    codes = {node.code for node in chosen}
    assert len(codes) == settings.count and not codes & set(barred)


@pytest.mark.asyncio
async def test_nodes_barred_by_one_site_still_serve_the_other(rig: Rig) -> None:
    hot = rig.hot(surfshark={"sites": ["av_league", "minnano"]})
    await rig.client(ByProxy(), hot)
    rig.line.exits("minnano")
    for code in CODES:
        rig.line.bar("minnano", code, "http_403")
    settings, _ = line_settings(hot)
    assert settings is not None
    chosen = await rig.line._choose(settings)  # pyright: ignore[reportPrivateUsage]
    assert len(chosen) == settings.count
