"""代理池 (``net/proxy_pool.py``): 出口展开 / 选择 / 粘性 / 冷却 / 跨重建保留, 以及 ``WebClient`` 的接线. 代理地址全是假的."""

from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
import structlog.testing
from curl_cffi import CurlError, Response

from amane.app.runtime import build_network_stack
from amane.config import HotSettings, NetworkConfig, SiteConfig
from amane.crawlers import host_gate
from amane.crawlers.actor import actor_registry
from amane.crawlers.http import HttpClient
from amane.crawlers.registry import registry as crawler_registry
from amane.enums import CLEARANCE_SITES, BrowserBackendName, SiteName
from amane.net import proxy_pool
from amane.net.clearance_gate import DirectAccess
from amane.net.egress import EgressPolicy
from amane.net.errors import RequestError
from amane.net.http import RateLimiters, SpacedLimiter, WebClient, render_exit
from amane.net.proxy_pool import (
    ALL_COOLING_WAIT_MAX,
    BLOCK_LADDER,
    PAUSE_LADDER,
    RECHECK_QUIET_S,
    REJECT_LADDER,
    REJECT_THRESHOLD,
    SEVERAL_IPS_WINDOW,
    ExitHealth,
    ExitLease,
    ExitRouter,
    ExitSpec,
    SitePlan,
    _known_exits,
    _takes_default_exits,
    exit_key,
    pin_exit,
)
from amane.performer_flag.fetch import HostFetcher, SyncStopped
from tests.helpers import stub_web_session
from tests.net.test_http import _FakeRecorder, _StubResponse, _StubSession

JP1 = "http://user:FAKE-PW-1@jp1.exit.test:1001"
JP2 = "http://jp2.exit.test:1002"
OTHER = "http://other.exit.test:1003"
HOST = "web.archive.org"
SITE_URLS = {"wayback_dmm": ["https://archive.org/wayback/available", "https://web.archive.org/web"]}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _hot(
    exits: dict[str, dict[str, Any]] | None = None,
    site: dict[str, Any] | None = None,
    network: dict[str, Any] | None = None,
) -> HotSettings:
    return HotSettings.model_validate(
        {
            "network": {"proxy_exits": exits or {}, **(network or {})},
            "scraping": {"site_config": {"wayback_dmm": {"proxy_exits": ["@pool"], **(site or {})}}},
        }
    )


_THREE = {
    "jp1": {"url": JP1, "region": "jp"},
    "jp2": {"url": JP2, "region": "jp"},
    "nonjp": {"url": OTHER, "region": "other"},
}


def _router(
    hot: HotSettings, clock: FakeClock | None = None, *, urls: dict[str, list[str]] | None = None
) -> tuple[ExitRouter, ExitHealth]:
    health = ExitHealth(clock or FakeClock())
    router = ExitRouter.from_config(hot, urls or SITE_URLS, {}, health, RateLimiters(default_rate=100))
    assert router is not None
    return router, health


def _names(router: ExitRouter, host: str = HOST) -> list[str]:
    plan = router.plan_for(host)
    assert plan is not None
    return [s.name for s in plan.exits]


class TestPlanExpansion:
    @pytest.mark.parametrize(
        ("site", "expected"),
        [
            ({}, ["jp1", "jp2", "nonjp"]),  # @pool: 全部可用出口, 按设置里的顺序
            ({"proxy_exits": ["nonjp", "jp1"]}, ["nonjp", "jp1"]),
            ({"proxy_exits": ["jp2", "@pool", "jp2"]}, ["jp2", "jp1", "nonjp"]),  # 去重保序
            ({"exit_region": "jp"}, ["jp1", "jp2"]),
            ({"exit_region": "non_jp"}, ["nonjp"]),
            ({"proxy_exits": ["direct", "global", "jp1"]}, ["direct", "global", "jp1"]),
            ({"proxy_exits": ["direct", "jp1"], "exit_region": "jp"}, ["jp1"]),  # 直连地区未知, 不参与按地区挑选
        ],
    )
    def test_expansion(self, site: dict[str, Any], expected: list[str]) -> None:
        router, _ = _router(_hot(_THREE, site))
        assert _names(router) == expected

    def test_disabled_exit_leaves_pool_and_explicit_reference(self) -> None:
        exits = {**_THREE, "jp1": {"url": JP1, "region": "jp", "enabled": False}}
        for tokens in (["@pool"], ["jp1", "jp2"]):
            router, _ = _router(_hot(exits, {"proxy_exits": tokens}))
            assert "jp1" not in _names(router)

    def test_unknown_name_dropped_and_logged_by_name_only(self) -> None:
        with structlog.testing.capture_logs() as logs:
            router, _ = _router(_hot(_THREE, {"proxy_exits": ["jp1", "ghost"]}))
        assert _names(router) == ["jp1"]
        warned = [entry for entry in logs if entry["event"] == "proxy exit unknown"]
        assert warned and warned[0]["exit"] == "ghost"
        assert JP1 not in str(logs) and "FAKE-PW-1" not in str(logs)

    def test_empty_pool_gives_no_router(self) -> None:
        assert ExitRouter.from_config(_hot({}), SITE_URLS, {}, ExitHealth(), RateLimiters()) is None
        # 只配了地区不符的出口: 解析为空, 不建计划
        only_other = _hot({"nonjp": _THREE["nonjp"]}, {"exit_region": "jp"})
        assert ExitRouter.from_config(only_other, SITE_URLS, {}, ExitHealth(), RateLimiters()) is None

    @pytest.mark.parametrize(
        ("site", "network"),
        [
            ({"exit_region": "jp"}, None),  # 站点自己选的出口里没有日本的
            ({"exit_region": "jp", "proxy_exits": []}, {"default_exits": ["@pool"]}),  # 默认出口里没有日本的
        ],
    )
    def test_unmet_region_is_warned(self, site: dict[str, Any], network: dict[str, Any] | None) -> None:
        hot = _hot({"nonjp": _THREE["nonjp"]}, site, network)
        with structlog.testing.capture_logs() as logs:
            ExitRouter.from_config(hot, SITE_URLS, {}, ExitHealth(), RateLimiters())
        warned = [e for e in logs if e["event"].startswith("proxy exit region unmet") and e["site"] == "wayback_dmm"]
        assert warned and warned[0]["region"] == "jp"

    def test_explicit_empty_list_opts_out(self) -> None:
        assert (
            ExitRouter.from_config(_hot(_THREE, {"proxy_exits": []}), SITE_URLS, {}, ExitHealth(), RateLimiters())
            is None
        )

    def test_hosts_cover_urls_base_url_and_asset_domains(self) -> None:
        hot = _hot(_THREE, {"base_url": "https://mirror.example.test"})
        health = ExitHealth()
        router = ExitRouter.from_config(hot, SITE_URLS, {"wayback_dmm": ["img.example.test"]}, health, RateLimiters())
        assert router is not None
        for host in (
            "archive.org",
            "web.archive.org",
            "mirror.example.test",
            "img.example.test",
            "a.b.img.example.test",
        ):
            assert router.plan_for(host) is not None, host
        assert router.plan_for("elsewhere.example.test") is None
        assert router.plan_for(None) is None

    def test_shared_host_merges_exits_scope_and_sticky(self) -> None:
        hot = HotSettings.model_validate(
            {
                "network": {"proxy_exits": _THREE},
                "scraping": {
                    "site_config": {
                        "wayback_dmm": {"proxy_exits": ["jp1"], "sticky_exit": False},
                        "wayback_official": {
                            "proxy_exits": ["jp2", "jp1"],
                            "rate_limit_scope": "site",
                            "sticky_exit": True,
                        },
                    }
                },
            }
        )
        urls = {"wayback_dmm": ["https://web.archive.org/web"], "wayback_official": ["https://web.archive.org/web"]}
        router, _ = _router(hot, urls=urls)
        plan = router.plan_for(HOST)
        assert plan is not None
        assert [s.name for s in plan.exits] == ["jp1", "jp2"]
        assert plan.scope == "site" and plan.sticky is True
        assert set(plan.sites) == {"wayback_dmm", "wayback_official"}

    def test_account_sites_are_forced_to_site_scope(self) -> None:
        hot = HotSettings.model_validate(
            {"network": {"proxy_exits": _THREE}, "scraping": {"site_config": {"javdb": {"proxy_exits": ["@pool"]}}}}
        )
        router, _ = _router(hot, urls={"javdb": ["https://javdb.com"]})
        plan = router.plan_for("javdb.com")
        assert plan is not None and plan.scope == "site" and plan.sticky is True

    def test_exit_key_changes_with_address_and_never_contains_it(self) -> None:
        assert exit_key("a", JP1) != exit_key("a", JP2)
        assert exit_key("direct", None) == "direct"
        assert "jp1.exit.test" not in exit_key("a", JP1) and "FAKE-PW-1" not in exit_key("a", JP1)

    def test_same_egress_group_shares_group_key(self) -> None:
        exits = {
            "a": {"url": JP1, "egress_group": "ip1"},
            "b": {"url": JP2, "egress_group": "ip1"},
            "c": {"url": OTHER},
        }
        router, _ = _router(_hot(exits))
        plan = router.plan_for(HOST)
        assert plan is not None
        groups = {s.name: s.group for s in plan.exits}
        assert groups["a"] == groups["b"] != groups["c"]

    def test_same_proxy_address_is_one_exit_group(self) -> None:
        """(fork, Q485) 没填分组时按协议 + 主机 + 端口归组; 账号密码不同不分开, 显式分组优先."""
        network = NetworkConfig.model_validate(
            {
                "proxy": "http://127.0.0.1:1001",
                "proxy_exits": {
                    "same": {"url": "http://localhost:1001"},
                    "user": {"url": "http://u:FAKE-PW-1@127.0.0.1:1001"},
                    "other_port": {"url": "http://127.0.0.1:1002"},
                    "apart": {"url": "http://127.0.0.1:1001", "egress_group": "x"},
                },
            }
        )

        named, direct, global_spec = _known_exits(network)

        assert named["apart"].group == "g:x"
        assert named["same"].group == named["user"].group == global_spec.group == "g:x"
        assert named["other_port"].group not in ("g:x", direct.group)
        assert len({s.key for s in [*named.values(), global_spec]}) == 5


class TestExitHealth:
    SPEC = ExitSpec("jp1", JP1, "jp", "g1", "jp1-key")

    def test_cooling_ladder_grows_then_resets_on_success(self) -> None:
        clock = FakeClock()
        health = ExitHealth(clock)
        steps = [health.cool(self.SPEC, HOST, None) for _ in range(7)]
        assert steps == [30, 60, 120, 300, 600, 600, 600]
        assert health.ready_in("g1", HOST) == 600
        clock.now += 600
        assert health.ready_in("g1", HOST) == 0
        health.succeed(self.SPEC, HOST)
        assert health.cool(self.SPEC, HOST, None) == 30

    @pytest.mark.parametrize(("retry_after", "expected"), [(45.0, 45.0), (99999.0, 3600.0), (0.0, 30.0), (None, 30.0)])
    def test_retry_after_wins_and_is_capped(self, retry_after: float | None, expected: float) -> None:
        assert ExitHealth(FakeClock()).cool(self.SPEC, HOST, retry_after) == expected

    def test_cooling_is_per_host_and_per_group(self) -> None:
        health = ExitHealth(FakeClock())
        health.cool(self.SPEC, "web.archive.org", None)
        assert health.ready_in("g1", "web.archive.org") > 0
        assert health.ready_in("g1", "archive.org") == 0
        assert health.ready_in("other", "web.archive.org") == 0

    def test_down_ladder_and_recovery(self) -> None:
        clock = FakeClock()
        health = ExitHealth(clock)
        assert [
            health.mark_down(self.SPEC, HOST),
            health.mark_down(self.SPEC, HOST),
            health.mark_down(self.SPEC, HOST),
        ] == [60, 300, 300]
        health.succeed(self.SPEC, HOST)
        assert health.down_in(self.SPEC, HOST) == 0
        assert health.mark_down(self.SPEC, HOST) == 60

    def test_snapshot_has_names_not_addresses(self) -> None:
        health = ExitHealth(FakeClock())
        health.cool(self.SPEC, HOST, 90)
        rows = health.snapshot()
        assert rows[0]["name"] == "jp1" and rows[0]["cooling"] == {HOST: 90.0}
        assert "exit.test" not in str(rows) and "FAKE-PW" not in str(rows)

    def test_extra_is_created_once(self) -> None:
        health = ExitHealth()
        assert health.extra("x", list) is health.extra("x", dict)


class TestBegin:
    @pytest.mark.asyncio
    async def test_non_sticky_prefers_least_inflight_then_oldest_use(self) -> None:
        router, _ = _router(_hot(_THREE, {"sticky_exit": False}))
        first = await router.begin(HOST)
        second = await router.begin(HOST)
        third = await router.begin(HOST)
        assert first and second and third
        assert [first.name, second.name, third.name] == ["jp1", "jp2", "nonjp"]  # 各一个在途后, 取最久没用的
        first.release()
        again = await router.begin(HOST)
        assert again is not None and again.name == "jp1"

    @pytest.mark.asyncio
    async def test_sticky_keeps_exit_until_it_goes_down(self) -> None:
        router, health = _router(_hot(_THREE, {"sticky_exit": True}))
        picks = []
        for _ in range(3):
            lease = await router.begin(HOST)
            assert lease is not None
            picks.append(lease.name)
            lease.release()
        assert picks == ["jp1"] * 3
        spec = router.plan_for(HOST).exits[0]  # type: ignore[union-attr]
        health.mark_down(spec, HOST)
        with structlog.testing.capture_logs() as logs:
            lease = await router.begin(HOST)
        assert lease is not None and lease.name == "jp2"
        assert any(entry["event"] == "proxy exit switched" and entry["new"] == "jp2" for entry in logs)
        # 恢复后仍沿用新出口, 不来回跳
        health.succeed(spec, HOST)
        lease.release()
        again = await router.begin(HOST)
        assert again is not None and again.name == "jp2"

    @pytest.mark.asyncio
    async def test_unknown_host_and_pin(self) -> None:
        router, _ = _router(_hot(_THREE))
        assert await router.begin("elsewhere.example.test") is None
        plan = router.plan_for(HOST)
        assert plan is not None
        with pin_exit(plan.exits[2]):
            lease = await router.begin(HOST)
        assert lease is not None and lease.name == "nonjp" and lease.pinned

    @pytest.mark.asyncio
    async def test_all_cooling_waits_when_soon_and_raises_when_far(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = FakeClock()
        router, health = _router(_hot(_THREE, {"sticky_exit": False}), clock)
        plan = router.plan_for(HOST)
        assert plan is not None
        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)
            clock.now += seconds

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        for spec, secs in zip(plan.exits, (10, 20, 25), strict=True):
            health.cool(spec, HOST, secs)
        lease = await router.begin(HOST)
        assert lease is not None and lease.name == "jp1" and slept == [10]
        lease.release()
        for spec in plan.exits:
            health.cool(spec, HOST, ALL_COOLING_WAIT_MAX + 1)
        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError) as err:
            await router.begin(HOST)
        assert err.value.http_status == 429 and "exits_cooling" in err.value.message
        assert any(entry["event"] == "proxy exits all cooling" for entry in logs)
        assert "exit.test" not in str(logs)

    @pytest.mark.asyncio
    async def test_all_down_raises_network_error(self) -> None:
        router, health = _router(_hot(_THREE))
        plan = router.plan_for(HOST)
        assert plan is not None
        for spec in plan.exits:
            health.mark_down(spec, HOST)
        with pytest.raises(RequestError) as err:
            await router.begin(HOST)
        assert "exits_down" in err.value.message and err.value.http_status is None


class TestLeaseVerdicts:
    @pytest.mark.asyncio
    async def test_429_cools_and_fails_over_only_when_not_sticky(self) -> None:
        for sticky in (False, True):
            router, health = _router(_hot(_THREE, {"sticky_exit": sticky}))
            lease = await router.begin(HOST)
            assert lease is not None
            assert lease.failed(status=429, retry_after=40) is (not sticky)
            assert health.ready_in(lease.spec.group, HOST) == 40

    @pytest.mark.asyncio
    async def test_caller_owned_429_and_pinned_do_not_cool(self) -> None:
        router, health = _router(_hot(_THREE, {"sticky_exit": False}))
        lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(status=429, owns_429=True) is False
        assert health.ready_in(lease.spec.group, HOST) == 0
        plan = router.plan_for(HOST)
        assert plan is not None
        with pin_exit(plan.exits[0]):
            pinned = await router.begin(HOST)
        assert pinned is not None and pinned.failed(status=429) is False
        assert health.ready_in(pinned.spec.group, HOST) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 500, 503])
    async def test_site_side_errors_are_not_blamed_on_the_exit(self, status: int) -> None:
        router, health = _router(_hot(_THREE, {"sticky_exit": False}))
        lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(status=status) is False
        assert health.available_in(lease.spec, HOST) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "down"),
        [
            (CurlError("Failed to connect", code=7), True),
            (CurlError("Could not resolve proxy", code=5), True),
            (CurlError("proxy handshake", code=97), True),
            (CurlError("Connection timed out after 5000 ms", code=28), True),
            (CurlError("Operation timed out after 20000 ms", code=28), False),
            (CurlError("SSL peer certificate", code=60), False),
            (TimeoutError(), False),
        ],
    )
    async def test_connect_failures_mark_exit_down_even_when_sticky(self, error: BaseException, down: bool) -> None:
        router, health = _router(_hot(_THREE, {"sticky_exit": True}))
        lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(error=error) is down
        assert (health.down_in(lease.spec, HOST) > 0) is down


class TestRejectedExitBreaker:
    """站 × 出口熔断: 一个出口连续被站点拒绝 (403 / 406, 无质询特征), 同站别的出口成功过且现在可用 -> 暂停这个出口并换."""

    _TWO: ClassVar[dict[str, dict[str, Any]]] = {"a": {"url": JP1, "region": "jp"}, "b": {"url": JP2, "region": "jp"}}

    async def _leases(self, router: ExitRouter) -> tuple[Any, Any]:
        plan = router.plan_for(HOST)
        assert plan is not None
        leases = []
        for spec in plan.exits:
            with pin_exit(spec):
                lease = await router.begin(HOST)
            assert lease is not None
            lease.pinned = False  # 钉住只为按名取出口; 判定按未钉住的请求走
            leases.append(lease)
        return leases[0], leases[1]

    @pytest.mark.asyncio
    async def test_needs_another_exit_that_succeeded(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}))
        bad, _good = await self._leases(router)
        verdicts = [bad.failed(status=403) for _ in range(REJECT_THRESHOLD + 2)]
        assert verdicts == [True] + [False] * (REJECT_THRESHOLD + 1)  # 只要求换出口核对一次, 不暂停
        assert health.ready_in(bad.spec.group, HOST) == 0

    @pytest.mark.asyncio
    async def test_pauses_after_threshold_and_resumes_after_cooldown(self) -> None:
        clock = FakeClock()
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}), clock)
        bad, good = await self._leases(router)
        good.ok()
        with structlog.testing.capture_logs() as logs:
            verdicts = [bad.failed(status=403) for _ in range(REJECT_THRESHOLD)]
        assert verdicts == [True] + [False] * (REJECT_THRESHOLD - 2) + [True]  # 第一次是换出口核对
        assert health.ready_in(bad.spec.group, HOST) == REJECT_LADDER[0]
        event = [e for e in logs if e["event"] == "proxy exit rejected"]
        assert len(event) == 1
        assert event[0]["exit"] == "a" and event[0]["host"] == HOST and event[0]["rejects"] == REJECT_THRESHOLD
        assert event[0]["pause_s"] == REJECT_LADDER[0] and "resume_at" in event[0]
        assert event[0]["log_level"] == "info"
        for lease in (bad, good):
            lease.release()
        for _ in range(4):  # 暂停期间一直选别的出口
            lease = await router.begin(HOST)
            assert lease is not None and lease.name == "b"
            lease.release()
        clock.now += REJECT_LADDER[0] + 1
        names = set()
        for _ in range(4):
            lease = await router.begin(HOST)
            assert lease is not None
            names.add(lease.name)
            lease.release()
        assert "a" in names

    @pytest.mark.asyncio
    async def test_success_resets_the_streak(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}))
        bad, good = await self._leases(router)
        good.ok()
        for _ in range(REJECT_THRESHOLD - 1):
            bad.failed(status=403)
        bad.ok()
        assert bad.failed(status=403) is False
        assert health.ready_in(bad.spec.group, HOST) == 0

    @pytest.mark.asyncio
    async def test_no_pause_when_no_other_exit_is_available(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}))
        bad, good = await self._leases(router)
        good.ok()
        health.cool(good.spec, HOST, 500)  # 另一个出口正在冷却: 没有可换的, 维持现状
        for _ in range(REJECT_THRESHOLD + 1):
            assert bad.failed(status=403) is False
        assert health.ready_in(bad.spec.group, HOST) == 0

    @pytest.mark.asyncio
    async def test_sticky_pinned_and_challenge_paths_are_untouched(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": True}))
        bad, good = await self._leases(router)
        good.ok()
        for _ in range(REJECT_THRESHOLD + 1):
            assert bad.failed(status=403) is False
        assert health.ready_in(bad.spec.group, HOST) == 0
        router2, health2 = _router(_hot(self._TWO, {"sticky_exit": False}))
        bad2, good2 = await self._leases(router2)
        good2.ok()
        bad2.pinned = True
        for _ in range(REJECT_THRESHOLD + 1):
            assert bad2.failed(status=403) is False
        bad2.pinned = False
        for _ in range(REJECT_THRESHOLD + 1):
            assert bad2.failed(status=403, fingerprint_trial=True) is False  # 换指纹试探中的质询不算
        assert health2.ready_in(bad2.spec.group, HOST) == 0

    @pytest.mark.asyncio
    async def test_pause_escalates_on_repeated_rejection(self) -> None:
        clock = FakeClock()
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}), clock)
        bad, good = await self._leases(router)
        good.ok()
        for _ in range(REJECT_THRESHOLD):
            bad.failed(status=403)
        clock.now += REJECT_LADDER[0] + 1
        assert bad.failed(status=403) is True  # 恢复后只要再被拒一次就重新暂停, 且升档
        assert health.ready_in(bad.spec.group, HOST) == REJECT_LADDER[1]

    @pytest.mark.asyncio
    async def test_concurrent_rejections_pause_only_the_first_rung(self) -> None:
        clock = FakeClock()
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}), clock)
        bad, good = await self._leases(router)
        good.ok()
        verdicts = [bad.failed(status=403) for _ in range(REJECT_THRESHOLD + 2)]  # 已发出的请求几乎同时回 403
        assert verdicts[-3:] == [True, True, True]
        assert health.ready_in(bad.spec.group, HOST) == REJECT_LADDER[0]

    @pytest.mark.asyncio
    async def test_reject_ladder_is_independent_of_429_count(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}))
        bad, good = await self._leases(router)
        good.ok()
        health.cool(bad.spec, HOST, None)
        health.cool(bad.spec, HOST, None)  # 两次 429 冷却
        good.ok()
        health._cool[(bad.spec.group, HOST)].until = 0.0
        for _ in range(REJECT_THRESHOLD):
            bad.failed(status=403)
        assert health.ready_in(bad.spec.group, HOST) == REJECT_LADDER[0]

    @pytest.mark.asyncio
    async def test_only_recent_success_of_other_exit_counts(self) -> None:
        clock = FakeClock()
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}), clock)
        bad, good = await self._leases(router)
        good.ok()
        clock.now += 1801.0  # 别的出口的成功太久以前了
        for _ in range(REJECT_THRESHOLD + 1):
            bad.failed(status=403)
        assert health.ready_in(bad.spec.group, HOST) == 0

    @pytest.mark.asyncio
    async def test_asset_download_rejections_do_not_trip(self) -> None:
        asset = "img.cdn.test"
        hot = _hot(self._TWO, {"sticky_exit": False})
        router, health = _router(hot)
        bad, good = await self._leases(router)
        good.ok()
        bad.host = asset  # 图床域 / 资源下载: 不在页面 host 的计划里 (按域名匹配)
        assert router.is_page_host(asset) is False
        for _ in range(REJECT_THRESHOLD + 1):
            assert bad.failed(status=403) is False
        assert health.ready_in(bad.spec.group, asset) == 0

    @pytest.mark.asyncio
    async def test_concurrent_challenges_pause_only_the_first_rung(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}))
        bad, _good = await self._leases(router)
        assert [bad.failed(status=403, challenged=True) for _ in range(4)] == [True] * 4
        assert health.ready_in(bad.spec.group, HOST) == BLOCK_LADDER[0]


class TestDownScope:
    """「不可达」只记 (出口, host), 直连与单出口不标记."""

    @pytest.mark.asyncio
    async def test_tunnel_timeout_is_not_a_connect_failure_and_marks_nothing(self) -> None:
        router, health = _router(_hot(_THREE, {"sticky_exit": False}))
        lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(error=CurlError("Proxy CONNECT aborted due to timeout", code=28)) is False
        assert health.down_in(lease.spec, HOST) == 0

    @pytest.mark.asyncio
    async def test_down_mark_is_per_host(self) -> None:
        urls = {"wayback_dmm": ["https://archive.org/wayback/available", "https://web.archive.org/web"]}
        router, health = _router(_hot(_THREE, {"sticky_exit": False}), urls=urls)
        lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(error=CurlError("Failed to connect", code=7)) is True
        assert health.down_in(lease.spec, HOST) > 0
        assert health.down_in(lease.spec, "archive.org") == 0

    @pytest.mark.asyncio
    async def test_direct_exit_is_never_marked_down(self) -> None:
        router, health = _router(_hot(_THREE, {"proxy_exits": ["direct", "jp1"], "sticky_exit": False}))
        plan = router.plan_for(HOST)
        assert plan is not None
        direct = next(spec for spec in plan.exits if spec.name == "direct")
        with pin_exit(direct):
            lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(error=CurlError("Failed to connect", code=7)) is False
        assert health.down_in(direct, HOST) == 0
        assert health.mark_down(direct, HOST) == 0

    @pytest.mark.asyncio
    async def test_single_exit_is_not_marked_down(self) -> None:
        router, health = _router(_hot(_THREE, {"proxy_exits": ["jp1"]}))
        lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(error=CurlError("Failed to connect", code=7)) is False
        assert health.down_in(lease.spec, HOST) == 0

    @pytest.mark.asyncio
    async def test_pinned_request_marks_down_but_does_not_switch(self) -> None:
        router, health = _router(_hot(_THREE, {"sticky_exit": False}))
        plan = router.plan_for(HOST)
        assert plan is not None
        with pin_exit(plan.exits[0]):
            lease = await router.begin(HOST)
        assert lease is not None
        assert lease.failed(error=CurlError("Failed to connect", code=7)) is False
        assert health.down_in(plan.exits[0], HOST) > 0

    @pytest.mark.asyncio
    async def test_all_down_after_waits_still_reports_exits_down(self) -> None:
        router, health = _router(_hot(_THREE))
        plan = router.plan_for(HOST)
        assert plan is not None
        for spec in plan.exits:
            health.mark_down(spec, HOST)
        with pytest.raises(RequestError) as err:
            await router.begin(HOST)
        assert "exits_down" in err.value.message


class TestRetain:
    def test_removed_or_readdressed_exits_leave_the_snapshot(self) -> None:
        health = ExitHealth(FakeClock())
        first = ExitRouter.from_config(_hot(_THREE), SITE_URLS, {}, health, RateLimiters())
        assert first is not None
        assert [row["name"] for row in health.snapshot()] == ["jp1", "jp2", "nonjp"]
        moved = {**_THREE, "jp1": {"url": "http://new.exit.test:1", "region": "jp"}}
        del moved["jp2"]
        second = ExitRouter.from_config(_hot(moved), SITE_URLS, {}, health, RateLimiters())
        assert second is not None
        assert [row["name"] for row in health.snapshot()] == ["jp1", "nonjp"]
        assert ExitRouter.from_config(_hot({}), SITE_URLS, {}, health, RateLimiters()) is None
        assert health.snapshot() == []


# ---- WebClient 接线 ----


def _client(
    monkeypatch: pytest.MonkeyPatch,
    hot: HotSettings,
    session: _StubSession,
    *,
    clock: FakeClock | None = None,
    max_retries: int = 2,
) -> tuple[WebClient, ExitHealth]:
    health = ExitHealth(clock or FakeClock())
    limiters = RateLimiters(default_rate=1000)
    router = ExitRouter.from_config(hot, SITE_URLS, {}, health, limiters)
    client = WebClient(limiters=limiters, exit_router=router, max_retries=max_retries)
    stub_web_session(monkeypatch, client, session)

    async def no_sleep(_seconds: float, *_a: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    return client, health


def _proxies(session: _StubSession) -> list[str | None]:
    return [call["proxy"] for call in session.calls]


class TestWebClientIntegration:
    @pytest.mark.asyncio
    async def test_no_router_keeps_old_proxy_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = WebClient(proxy="http://global.exit.test:9", limiters=RateLimiters(default_rate=1000))
        session = _StubSession(_StubResponse())
        stub_web_session(monkeypatch, client, session)
        await client.request("GET", f"https://{HOST}/x")
        assert _proxies(session) == ["http://global.exit.test:9"]

    @pytest.mark.asyncio
    async def test_pool_replaces_site_proxy_and_use_proxy_false_bypasses_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session = _StubSession(_StubResponse())
        client, _ = _client(monkeypatch, _hot(_THREE, {"proxy_exits": ["jp2"]}), session)
        await client.request("GET", f"https://{HOST}/x")
        await client.request("GET", f"https://{HOST}/x", use_proxy=False)
        await client.request("GET", "https://elsewhere.example.test/x")
        assert _proxies(session) == [JP2, None, None]

    @pytest.mark.asyncio
    async def test_429_fails_over_immediately_without_using_retry_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _StubSession(_StubResponse(status=429, headers={"Retry-After": "40"}), _StubResponse())
        client, health = _client(monkeypatch, _hot(_THREE, {"sticky_exit": False}), session, max_retries=0)
        resp = await client.request("GET", f"https://{HOST}/x")
        assert resp.status_code == 200
        assert _proxies(session)[0] != _proxies(session)[1]  # max_retries=0 也照样换出口重发
        assert health.snapshot()[0]["cooling"] == {HOST: 40.0}

    @pytest.mark.asyncio
    async def test_failover_is_bounded_by_pool_size_and_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        many = {f"e{i}": {"url": f"http://e{i}.exit.test:1"} for i in range(6)}
        session = _StubSession(_StubResponse(status=429))
        client, _ = _client(monkeypatch, _hot(many, {"sticky_exit": False}), session, max_retries=0)
        with pytest.raises(RequestError) as err:
            await client.request("GET", f"https://{HOST}/x")
        assert err.value.http_status == 429
        assert len(session.calls) == 4  # 首发 + 最多换 3 次
        small = {"a": {"url": JP1}, "b": {"url": JP2}}
        session2 = _StubSession(_StubResponse(status=429))
        client2, _ = _client(monkeypatch, _hot(small, {"sticky_exit": False}), session2, max_retries=0)
        with pytest.raises(RequestError):
            await client2.request("GET", f"https://{HOST}/x")
        assert len(session2.calls) == 2  # 只有两个出口: 换 1 次

    @pytest.mark.asyncio
    async def test_fail_fast_429_is_not_failed_over_or_cooled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _StubSession(_StubResponse(status=429, headers={"Retry-After": "7"}))
        client, health = _client(monkeypatch, _hot(_THREE, {"sticky_exit": False}), session)
        with pytest.raises(RequestError) as err:
            await client.request("GET", f"https://{HOST}/x", fail_fast_statuses=frozenset({429}))
        assert err.value.failure is not None and err.value.failure.retry_after == 7
        assert len(session.calls) == 1
        assert health.snapshot()[0]["cooling"] == {}

    @pytest.mark.asyncio
    async def test_rejecting_exit_is_skipped_after_it_keeps_getting_403(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class ByExit(_StubSession):
            async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
                self.calls.append({"method": method, "url": url, **kwargs})
                return _StubResponse(status=403) if kwargs["proxy"] == JP1 else _StubResponse()

        session = ByExit()
        clock = FakeClock()
        two = {"a": {"url": JP1, "region": "jp"}, "b": {"url": JP2, "region": "jp"}}
        client, health = _client(monkeypatch, _hot(two, {"sticky_exit": False}), session, clock=clock)
        assert client.exit_router is not None
        plan = client.exit_router.plan_for(HOST)
        assert plan is not None
        with pin_exit(plan.exits[1]):  # 先让 b 成功过一次 (熔断要求同站别的出口成功过)
            await client.request("GET", f"https://{HOST}/x")
        session.calls.clear()
        for _ in range(8):
            resp = await client.request("GET", f"https://{HOST}/x")
            assert resp.status_code == 200
        assert _proxies(session).count(JP1) == 1  # 换出口核对一次就证实, 之后不再走坏出口
        assert {row["name"]: row["cooling"] for row in health.snapshot()}["a"] == {HOST: BLOCK_LADDER[0]}
        before = len(session.calls)
        await client.request("GET", f"https://{HOST}/x")
        assert _proxies(session)[before:] == [JP2]
        clock.now += BLOCK_LADDER[0] + 1
        for _ in range(4):
            await client.request("GET", f"https://{HOST}/x")
        assert JP1 in _proxies(session)[before + 1 :]  # 冷却到期后恢复试探

    @pytest.mark.asyncio
    async def test_pinned_request_is_not_switched(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _StubSession(_StubResponse(status=429))
        client, health = _client(monkeypatch, _hot(_THREE, {"sticky_exit": False}), session, max_retries=0)
        assert client.exit_router is not None
        plan = client.exit_router.plan_for(HOST)
        assert plan is not None
        with pin_exit(plan.exits[2]), pytest.raises(RequestError):
            await client.request("GET", f"https://{HOST}/x", fail_fast_statuses=frozenset({429}))
        assert _proxies(session) == [OTHER]
        assert health.snapshot()[0]["cooling"] == {}

    @pytest.mark.asyncio
    async def test_connect_failure_marks_down_and_switches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class FailingFirst(_StubSession):
            async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
                self.calls.append({"method": method, "url": url, **kwargs})
                if len(self.calls) == 1:
                    raise CurlError("Failed to connect", code=7)
                return _StubResponse()

        session = FailingFirst()
        client, health = _client(monkeypatch, _hot(_THREE, {"sticky_exit": True}), session, max_retries=0)
        resp = await client.request("GET", f"https://{HOST}/x")
        assert resp.status_code == 200 and _proxies(session) == [JP1, JP2]
        assert {row["name"]: row["down_s"] for row in health.snapshot()}["jp1"] == 60

    @pytest.mark.asyncio
    async def test_single_exit_connect_failure_keeps_original_retry_count(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class AlwaysFail(_StubSession):
            async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
                self.calls.append({"method": method, "url": url, **kwargs})
                raise CurlError("Failed to connect", code=7)

        session = AlwaysFail()
        client, health = _client(monkeypatch, _hot(_THREE, {"proxy_exits": ["jp1"]}), session, max_retries=2)
        with pytest.raises(RequestError):
            await client.request("GET", f"https://{HOST}/x")
        assert len(session.calls) == 3  # 1 次首发 + 2 次重试, 与没有代理池时一致
        assert health.snapshot()[0]["down_s"] == 0

    @pytest.mark.asyncio
    async def test_all_cooling_raises_without_sending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _StubSession(_StubResponse())
        client, health = _client(monkeypatch, _hot(_THREE, {"sticky_exit": False}), session)
        assert client.exit_router is not None
        plan = client.exit_router.plan_for(HOST)
        assert plan is not None
        for spec in plan.exits:
            health.cool(spec, HOST, 500)
        with pytest.raises(RequestError) as err:
            await client.request("GET", f"https://{HOST}/x")
        assert err.value.http_status == 429 and session.calls == []

    @pytest.mark.asyncio
    async def test_scope_site_shares_one_limiter_and_scope_exit_splits_per_group(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for scope, expected_distinct in (("site", 1), ("exit", 3)):
            session = _StubSession(_StubResponse())
            client, _ = _client(monkeypatch, _hot(_THREE, {"rate_limit_scope": scope, "sticky_exit": False}), session)
            router = client.exit_router
            assert router is not None
            seen = []
            leases = [await router.begin(HOST) for _ in range(3)]
            for lease in leases:
                assert lease is not None
                seen.append(id(router.limiter(lease)))
                lease.release()
            assert len(set(seen)) == expected_distinct, scope

    @pytest.mark.asyncio
    async def test_exit_concurrency_limits_in_flight_across_hosts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        exits = {"only": {"url": JP1, "max_concurrency": 1}}
        urls = {"wayback_dmm": ["https://archive.org/x", "https://web.archive.org/web"]}
        health = ExitHealth(FakeClock())
        limiters = RateLimiters(default_rate=1000)
        router = ExitRouter.from_config(_hot(exits), urls, {}, health, limiters)
        assert router is not None
        running = 0
        peak = 0

        class Slow(_StubSession):
            async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
                nonlocal running, peak
                running += 1
                peak = max(peak, running)
                await asyncio.sleep(0.05)
                running -= 1
                return _StubResponse()

        client = WebClient(limiters=limiters, exit_router=router)
        stub_web_session(monkeypatch, client, Slow())
        await asyncio.gather(
            client.request("GET", "https://archive.org/a"),
            client.request("GET", "https://web.archive.org/b"),
            client.request("GET", "https://web.archive.org/c"),
        )
        assert peak == 1

    @pytest.mark.asyncio
    async def test_exchange_records_exit_name_not_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorder = _FakeRecorder()
        monkeypatch.setattr("amane.net.recording._recorder_lookup", lambda: recorder)
        session = _StubSession(_StubResponse())
        client, _ = _client(monkeypatch, _hot(_THREE, {"proxy_exits": ["jp2"]}), session)
        await client.request("GET", f"https://{HOST}/x")
        await client.request("GET", "https://elsewhere.example.test/x", use_proxy=False)
        assert [ex["exit"] for ex in recorder.exchanges] == ["jp2", "direct"]
        assert "exit.test" not in str(recorder.exchanges) and "FAKE-PW" not in str(recorder.exchanges)

    @pytest.mark.asyncio
    async def test_failure_logs_carry_exit_name_but_never_the_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _StubSession(_StubResponse(status=500))
        client, _ = _client(monkeypatch, _hot(_THREE, {"proxy_exits": ["jp1"]}), session, max_retries=0)
        with structlog.testing.capture_logs() as logs, pytest.raises(RequestError):
            await client.request("GET", f"https://{HOST}/x")
        failed = [entry for entry in logs if entry["event"] == "request failed"]
        assert failed and failed[0]["exit"] == "jp1"
        assert JP1 not in str(logs) and "FAKE-PW-1" not in str(logs) and "jp1.exit.test" not in str(logs)

    @pytest.mark.asyncio
    async def test_label_for_routes_outside_the_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorder = _FakeRecorder()
        monkeypatch.setattr("amane.net.recording._recorder_lookup", lambda: recorder)
        client = WebClient(
            proxy="http://global.exit.test:9",
            proxy_overrides={"site.example.test": "http://site.exit.test:9", "direct.example.test": None},
            limiters=RateLimiters(default_rate=1000),
        )
        stub_web_session(monkeypatch, client, _StubSession(_StubResponse()))
        for host in ("other.example.test", "site.example.test", "direct.example.test"):
            await client.request("GET", f"https://{host}/x")
        assert [ex["exit"] for ex in recorder.exchanges] == ["global", "site", "direct"]


class _ByExit(_StubSession):
    """按出口回固定状态码, ``statuses`` 可以中途改."""

    def __init__(self, statuses: dict[str | None, int]) -> None:
        super().__init__()
        self.statuses = statuses

    async def request(self, method: str, url: str, **kwargs: Any) -> _StubResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        return _StubResponse(status=self.statuses.get(kwargs["proxy"], 200))


class TestRecheck:
    """403 / 406 还没到熔断条件时换出口核对."""

    _TWO: ClassVar[dict[str, dict[str, Any]]] = {"a": {"url": JP1, "region": "jp"}, "b": {"url": JP2, "region": "jp"}}

    def _rig(
        self, monkeypatch: pytest.MonkeyPatch, statuses: dict[str | None, int], *, sticky: bool = False
    ) -> tuple[WebClient, _ByExit, ExitHealth, FakeClock]:
        clock, session = FakeClock(), _ByExit(statuses)
        hot = _hot(self._TWO, {"sticky_exit": sticky, "rate_limit": 100})
        client, health = _client(monkeypatch, hot, session, clock=clock, max_retries=0)
        return client, session, health, clock

    async def _send(self, client: WebClient) -> int | None:
        try:
            return (await client.request("GET", f"https://{HOST}/x", rotate_on_block=False)).status_code
        except RequestError as exc:
            return exc.http_status

    def _cooling(self, health: ExitHealth) -> dict[str, dict[str, float]]:
        return {row["name"]: row["cooling"] for row in health.snapshot() if row["cooling"]}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", [200, 404, 410])
    async def test_other_exit_answering_pauses_the_refused_one(
        self, monkeypatch: pytest.MonkeyPatch, answer: int
    ) -> None:
        client, session, health, _clock = self._rig(monkeypatch, {JP1: 403, JP2: answer})
        with structlog.testing.capture_logs() as logs:
            assert await self._send(client) == answer
        assert _proxies(session) == [JP1, JP2]
        assert self._cooling(health) == {"a": {HOST: BLOCK_LADDER[0]}}
        event = [e for e in logs if e["event"] == "proxy exit rejected"]
        assert len(event) == 1 and event[0]["exit"] == "a" and event[0]["pause_s"] == BLOCK_LADDER[0]
        assert "exit.test" not in str(event)

    @pytest.mark.asyncio
    async def test_both_refused_pauses_nothing_and_stops_checking_for_a_while(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, session, health, clock = self._rig(monkeypatch, {JP1: 403, JP2: 403})

        async def sent() -> int:
            before = len(session.calls)
            await self._send(client)
            return len(session.calls) - before

        assert await sent() == 2
        assert self._cooling(health) == {}
        assert await sent() == 1
        clock.now += RECHECK_QUIET_S + 1
        assert await sent() == 2
        session.statuses = {}
        assert await sent() == 1
        session.statuses = {JP1: 403, JP2: 403}
        assert await sent() == 1  # 中间的成功不解除记录

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "cooled"), [(500, set()), (429, {"b"}), (400, set()), (401, set()), (408, set()), (451, set())]
    )
    async def test_inconclusive_answer_does_not_blame_the_first_exit(
        self, monkeypatch: pytest.MonkeyPatch, answer: int, cooled: set[str]
    ) -> None:
        client, session, health, _clock = self._rig(monkeypatch, {JP1: 403, JP2: answer})
        assert await self._send(client) == answer
        assert _proxies(session) == [JP1, JP2]
        assert set(self._cooling(health)) == cooled

    @pytest.mark.asyncio
    async def test_sticky_plan_is_not_checked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, session, health, _clock = self._rig(monkeypatch, {JP1: 403}, sticky=True)
        assert await self._send(client) == 403
        assert _proxies(session) == [JP1] and self._cooling(health) == {}

    @pytest.mark.asyncio
    async def test_requests_checked_at_the_same_time_pause_one_rung(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}))
        plan = router.plan_for(HOST)
        assert plan is not None
        checks = []
        for _ in range(2):
            with pin_exit(plan.exits[0]):
                first = await router.begin(HOST)
            assert first is not None
            first.pinned = False
            assert first.failed(status=403) is True
            checks.append(await router.begin(HOST, after=first))
        for check in checks:
            assert check is not None and check.name == "b"
            check.ok()
        assert health.ready_in(plan.exits[0].group, HOST) == BLOCK_LADDER[0]

    @pytest.mark.asyncio
    async def test_pause_climbs_one_two_four_hours(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, _session, health, clock = self._rig(monkeypatch, {JP1: 403})
        assert client.exit_router is not None
        plan = client.exit_router.plan_for(HOST)
        assert plan is not None
        for expected in BLOCK_LADDER:
            with pin_exit(plan.exits[1]):  # 另一个出口近期成功过: 短档熔断的条件也具备
                assert await self._send(client) == 200
            clock.now += 1
            assert await self._send(client) == 200
            assert health.ready_in(plan.exits[0].group, HOST) == expected
            clock.now += expected + 1

    @pytest.mark.asyncio
    async def test_many_rejections_at_once_still_pause_an_hour(self) -> None:
        router, health = _router(_hot(self._TWO, {"sticky_exit": False}))
        plan = router.plan_for(HOST)
        assert plan is not None
        leases = []
        for spec in (plan.exits[1], *[plan.exits[0]] * 7):
            with pin_exit(spec):
                lease = await router.begin(HOST)
            assert lease is not None
            lease.pinned = False
            leases.append(lease)
        good, *bad = leases
        good.ok()
        checks = [await router.begin(HOST, after=lease) for lease in bad if lease.failed(status=403)]
        assert health.ready_in(plan.exits[0].group, HOST) > 0
        for check in checks:
            assert check is not None
            check.ok()
        assert health.ready_in(plan.exits[0].group, HOST) == BLOCK_LADDER[0]
        assert health.rejects(plan.exits[0], HOST) == 0
        for lease in bad:  # 迟到的 403 不再计数
            assert lease.failed(status=403) is True
        assert health.rejects(plan.exits[0], HOST) == 0

    @pytest.mark.asyncio
    async def test_page_level_403_with_fingerprint_rotation_pauses_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, session, health, _clock = self._rig(monkeypatch, {})
        assert client.exit_router is not None
        plan = client.exit_router.plan_for(HOST)
        assert plan is not None
        for spec in plan.exits:
            with pin_exit(spec):
                assert await self._send(client) == 200
        for spec in plan.exits:
            health.reject(spec, HOST, ())  # 此前各被拒过一次
        session.statuses = {JP1: 403, JP2: 403}
        session.calls.clear()
        with pytest.raises(RequestError):
            await client.request("GET", f"https://{HOST}/x")
        assert len(session.calls) > 2  # 换指纹重发过
        assert self._cooling(health) == {}

    @pytest.mark.asyncio
    async def test_fingerprint_changed_in_between_gives_no_verdict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, session, health, _clock = self._rig(monkeypatch, {JP1: 403})
        answer = session.request

        async def rotate_meanwhile(method: str, url: str, **kwargs: Any) -> _StubResponse:
            if kwargs["proxy"] == JP1:
                client._fingerprints.rotate(HOST)  # 别的并发请求换了这个 host 的指纹
            return await answer(method, url, **kwargs)

        monkeypatch.setattr(session, "request", rotate_meanwhile)
        assert await self._send(client) == 200
        assert session.calls[0]["impersonate"] != session.calls[1]["impersonate"]
        assert self._cooling(health) == {} and not health.refused_everywhere(HOST)


def _wiki_client(monkeypatch: pytest.MonkeyPatch, session: _StubSession) -> tuple[WebClient, ExitHealth]:
    """seesaawiki.jp 的真实组合: 直连 + 两个默认出口."""
    monkeypatch.setattr(proxy_pool, "EXIT_PACED_HOSTS", {_WIKI_HOST: 0.01})
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)
    hot = HotSettings.model_validate(
        {
            "network": {"proxy_exits": {"a": {"url": JP1}, "b": {"url": JP2}}, "default_exits": ["a", "b"]},
            "scraping": {"site_config": {site: {"rate_limit": 100} for site in _WIKIS}},
        }
    )
    health, limiters = ExitHealth(FakeClock()), RateLimiters(default_rate=1000)
    urls = {site: [f"https://{_WIKI_HOST}"] for site in _WIKIS}
    router = ExitRouter.from_config(hot, urls, {}, health, limiters)
    client = WebClient(limiters=limiters, exit_router=router, max_retries=0)
    stub_web_session(monkeypatch, client, session)
    return client, health


@pytest.mark.asyncio
async def test_one_refused_default_exit_gets_one_request_and_nothing_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _ByExit({JP1: 403})
    client, _health = _wiki_client(monkeypatch, session)
    for index in range(9):
        assert (await client.request("GET", f"https://{_WIKI_HOST}/{index}")).status_code == 200
    assert _proxies(session).count(JP1) == 1 and {None, JP2} <= set(_proxies(session))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 429])
async def test_name_list_sync_stays_on_the_direct_route(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    session = _ByExit({None: status, JP1: status, JP2: status})
    client, health = _wiki_client(monkeypatch, session)
    fetcher = HostFetcher(HttpClient(web=client), _WIKI_HOST)
    with pytest.raises(SyncStopped):
        await fetcher.text(f"https://{_WIKI_HOST}/nhpedia/d/x", encoding="euc-jp")
    assert _proxies(session) == [None]
    assert (health.ready_in("direct", _WIKI_HOST) > 0) is (status == 429)
    with pytest.raises(SyncStopped):
        await fetcher.text(f"https://{_WIKI_HOST}/nhpedia/d/y", encoding="euc-jp")
    assert _proxies(session) == [None] * (1 if status == 429 else 2)  # 直连在休息时不发


_WIKIS = ("sougouwiki", "sougouwiki_film", "avwiki_perfect")
_WIKI_HOST = "seesaawiki.jp"


class TestDirectAndDefaultExits:
    def _plan(
        self, network: dict[str, Any] | None = None, sites: dict[str, Any] | None = None, **exits: Any
    ) -> SitePlan | None:
        hot = HotSettings.model_validate(
            {
                "network": {
                    "proxy_exits": exits or {"jp1": {"url": JP1, "region": "jp"}},
                    **({"default_exits": ["@pool"]} if network is None else network),
                },
                "scraping": {"site_config": sites or {}},
            }
        )
        urls = {**SITE_URLS, **{site: [f"https://{_WIKI_HOST}"] for site in _WIKIS}}
        router = ExitRouter.from_config(hot, urls, {}, ExitHealth(), RateLimiters())
        return None if router is None else router.plan_for(_WIKI_HOST)

    def test_direct_comes_first_then_default_exits(self) -> None:
        plan = self._plan()
        assert plan is not None
        assert [s.name for s in plan.exits] == ["direct", "jp1"]
        assert plan.scope == "exit" and plan.sticky is False and set(plan.sites) == set(_WIKIS)

    def test_without_default_exits_nothing_changes(self) -> None:
        assert self._plan(network={}) is None
        assert self._plan(jp1={"url": JP1, "enabled": False}) is None

    @pytest.mark.parametrize(
        ("site", "own", "expected"),
        [
            ("sougouwiki", {"proxy_exits": ["jp1"]}, ["jp1"]),
            ("sougouwiki_film", {"proxy": JP2}, None),
            ("avwiki_perfect", {"cookie": {"k": "v"}}, None),
        ],
    )
    def test_a_site_with_its_own_route_keeps_the_old_behaviour(
        self, site: str, own: dict[str, Any], expected: list[str] | None
    ) -> None:
        plan = self._plan(sites={site: own})
        assert (None if plan is None else [s.name for s in plan.exits]) == expected


class TestSurvivesRebuild:
    def test_exit_health_is_shared_across_network_stack_rebuilds(self) -> None:
        hot = _hot(_THREE)
        health = ExitHealth(FakeClock())
        first = build_network_stack(hot, exit_health=health)
        assert first.exit_health is health and first.web_client.exit_router is not None
        plan = first.web_client.exit_router.plan_for("web.archive.org")
        assert plan is not None
        health.cool(plan.exits[0], "web.archive.org", 120)
        second = build_network_stack(_hot(_THREE, {"rate_limit": 0.5}), exit_health=health)
        assert second.web_client.exit_router is not first.web_client.exit_router
        assert second.web_client.exit_router is not None and second.web_client.exit_router.health is health
        assert health.ready_in(plan.exits[0].group, "web.archive.org") == 120

    def test_no_exits_configured_means_no_router(self) -> None:
        assert build_network_stack(HotSettings()).web_client.exit_router is None


def test_account_sites_are_forced_sticky_and_site_scoped() -> None:
    hot = HotSettings.model_validate(
        {
            "network": {"proxy_exits": _THREE},
            "scraping": {"site_config": {"javdb": {"proxy_exits": ["@pool"], "sticky_exit": False}}},
        }
    )
    router = ExitRouter.from_config(hot, {"javdb": ["https://javdb.test/"]}, {}, ExitHealth(), RateLimiters())
    assert router is not None
    plan = router.plan_for("javdb.test")
    assert plan is not None and plan.sticky is True and plan.scope == "site"


def test_empty_pool_builds_no_router_even_with_direct_in_site_exits() -> None:
    hot = HotSettings.model_validate({"network": {}, "scraping": {"site_config": {"wayback_dmm": {}}}})
    assert hot.scraping.site_config["wayback_dmm"].proxy_exits == ["direct", "@pool"]
    assert ExitRouter.from_config(hot, SITE_URLS, {}, ExitHealth(), RateLimiters()) is None


def test_exit_spec_repr_hides_the_address() -> None:
    assert "FAKE-PW-1" not in repr(ExitSpec("jp1", JP1, "jp", "g1", "jp1-key"))


class TestSeveralIpsLimited:
    """``HOST_LIMITS`` 里标了 ``pause_all`` 的主机: 两个出口接连受限就整站暂停 (没有节点时)."""

    @staticmethod
    def _hit(
        router: ExitRouter,
        index: int,
        *,
        host: str = _WIKI_HOST,
        status: int = 429,
        challenged: bool = False,
        pinned: bool = False,
    ) -> bool:
        plan = router.plan_for(host)
        assert plan is not None
        lease = ExitLease(router, plan, plan.exits[index], host, pinned=pinned)
        return lease.failed(status=status, challenged=challenged)

    @pytest.mark.parametrize(("status", "challenged"), [(429, False), (403, True)], ids=["429", "人机验证"])
    def test_two_exits_pause_the_site(self, monkeypatch: pytest.MonkeyPatch, status: int, challenged: bool) -> None:
        client, health = _wiki_client(monkeypatch, _StubSession())
        router = client.exit_router
        assert router is not None
        self._hit(router, 0, status=status, challenged=challenged)
        assert health.paused_hosts() == {}
        with structlog.testing.capture_logs() as logs:
            assert self._hit(router, 1, status=status, challenged=challenged) is False  # 不再换出口
        assert health.paused_hosts() == {_WIKI_HOST: PAUSE_LADDER[0]}
        assert health.paused_sites() == set(_WIKIS)
        assert [row["reason"] for row in logs if row["event"] == "site paused"] == ["several_ips_limited"]

    @pytest.mark.parametrize(
        ("second", "gap", "kwargs"),
        [
            pytest.param(0, 0.0, {}, id="同一个出口两次"),
            pytest.param(1, SEVERAL_IPS_WINDOW + 1, {}, id="相隔超过窗口"),
            pytest.param(1, 0.0, {"status": 403}, id="普通403"),
            pytest.param(1, 0.0, {"pinned": True}, id="钉住出口"),
        ],
    )
    def test_no_pause(self, monkeypatch: pytest.MonkeyPatch, second: int, gap: float, kwargs: dict[str, Any]) -> None:
        client, health = _wiki_client(monkeypatch, _StubSession())
        router = client.exit_router
        assert router is not None
        clock = health.clock
        assert isinstance(clock, FakeClock)
        self._hit(router, 0)
        clock.now += gap
        self._hit(router, second, **kwargs)
        assert health.paused_hosts() == {}

    @pytest.mark.asyncio
    async def test_paused_site_is_not_requested_until_it_expires(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session = _ByExit({None: 429, JP1: 429, JP2: 429})
        client, health = _wiki_client(monkeypatch, session)
        clock = health.clock
        assert isinstance(clock, FakeClock)
        url = f"https://{_WIKI_HOST}/x"
        with pytest.raises(RequestError):
            await client.request("GET", url)
        assert len(session.calls) == 2 and health.paused_in(_WIKI_HOST) == PAUSE_LADDER[0]
        with pytest.raises(RequestError) as err:
            await client.request("GET", url)
        assert err.value.failure is not None and err.value.failure.message == "exits_cooling"
        assert len(session.calls) == 2
        clock.now += PAUSE_LADDER[0] + 1
        session.statuses = {}
        assert (await client.request("GET", url)).status_code == 200

    def test_unlisted_host_is_not_paused(self) -> None:
        router, health = _router(_hot(_THREE))
        for index in range(3):
            self._hit(router, index, host=HOST)
        assert health.paused_hosts() == {}


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        pytest.param({}, True, id="没填密钥"),
        pytest.param({"api_token": "  "}, True, id="空白"),
        pytest.param({"api_token": "FAKE-KEY"}, False, id="api_token"),
        pytest.param({"api_user": "FAKE-USER"}, False, id="api_user"),
    ],
)
def test_sites_with_an_api_key_keep_one_exit(config: dict[str, str], expected: bool) -> None:
    site = SiteConfig.model_validate({"use_proxy": True, **config})
    assert _takes_default_exits("theporndb", site) is expected


def _clock_limiters(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """让之后新建的限速器用假时钟: 睡眠只拨时钟."""
    clock = FakeClock()

    async def sleep(seconds: float) -> None:
        clock.now += seconds

    defaults = SpacedLimiter.__init__.__kwdefaults__
    assert defaults is not None
    monkeypatch.setitem(defaults, "clock", clock)
    monkeypatch.setitem(defaults, "sleep", sleep)
    return clock


_JP = {name: _THREE[name] for name in ("jp1", "jp2")}


@pytest.mark.parametrize("site", ["avwikidb", "javlibrary", "javten", "surugaya", "xslist"])
def test_clearance_sites_are_paced_as_one_whole_site(site: str) -> None:
    """(fork) 要过盾的站: 不走默认出口; 自己配了多个出口、写了 exit 也整站一份."""
    urls = {site: [f"https://{site}.test"], "dmm": ["https://dmm.test"]}  # dmm 是走默认出口的对照
    network = {"proxy_exits": _JP, "default_exits": ["jp1", "jp2"]}
    plain = HotSettings.model_validate({"network": network})
    router, _ = _router(plain, urls=urls)
    assert router.plan_for("dmm.test") is not None
    assert router.plan_for(f"{site}.test") is None
    own = {site: {"proxy_exits": ["jp1", "jp2"], "rate_limit_scope": "site" if site == "javlibrary" else "exit"}}
    explicit = HotSettings.model_validate({"network": network, "scraping": {"site_config": own}})
    router, _ = _router(explicit, urls=urls)
    plan = router.plan_for(f"{site}.test")
    assert plan is not None and plan.scope == "site"


def test_clearance_site_list_matches_crawler_profiles() -> None:
    declared = {
        str(cls.profile().name)
        for found in (crawler_registry, actor_registry)
        for site in SiteName
        if (cls := found.get(site)) is not None and cls.profile().needs_browser
    }
    assert declared == {str(site) for site in CLEARANCE_SITES}


@pytest.mark.parametrize("field", [{"cookie": {"a": "b"}}, {"api_token": "FAKE-TOKEN"}])
def test_site_with_credentials_is_paced_as_one_whole_site(field: dict[str, Any]) -> None:
    hot = _hot(_THREE, {"rate_limit_scope": "exit", **field})
    router, _ = _router(hot)
    plan = router.plan_for(HOST)
    assert plan is not None and plan.scope == "site"


def test_scope_defaults_to_exit_except_account_sites() -> None:
    config = HotSettings().scraping.site_config
    assert config["dmm"].rate_limit_scope == "exit"
    assert {str(config[site].rate_limit_scope) for site in ("javdb", "javlibrary", "javstash", "stashdb")} == {"site"}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("http://127.0.0.1:25970", "socks5://localhost:25970"),
        ("http://proxy.exit.test", "socks5://proxy.exit.test:1080"),
        ("https://proxy.exit.test", "http://proxy.exit.test:443"),
        ("http://127.0.0.1:2597O", "http://user:FAKE-PW@127.0.0.1:2597O"),  # 端口写错: 照样归组, 不抛出
    ],
)
def test_one_proxy_address_is_one_group(first: str, second: str) -> None:
    hot = _hot({"a": {"url": first}, "b": {"url": second}})
    named, _, _ = _known_exits(hot.network)
    assert named["a"].group == named["b"].group


def test_bad_port_does_not_stop_the_network_stack() -> None:
    hot = _hot({"a": {"url": "http://127.0.0.1:99999"}}, network={"proxy": "http://127.0.0.1:2597O"})
    router, _ = _router(hot)
    assert router.plan_for(HOST) is not None


def test_unreachable_mark_is_shared_by_names_of_one_address() -> None:
    hot = _hot({"a": {"url": JP1}, "b": {"url": JP1}, "c": {"url": JP2}})
    named, _, _ = _known_exits(hot.network)
    health = ExitHealth(FakeClock())
    health.mark_down(named["a"], HOST)
    assert health.down_in(named["b"], HOST) > 0
    assert health.down_in(named["c"], HOST) == 0


@pytest.mark.asyncio
async def test_two_names_of_one_address_keep_the_site_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q485 验收) 假时钟: 全局代理与 jp1 同一地址时, 直连请求在这个 IP 上的间隔不小于设定."""
    clock = _clock_limiters(monkeypatch)
    hot = _hot(
        {"jp1": {"url": JP1}, "jp2": {"url": JP1}},
        {"proxy_exits": ["global", "jp1", "jp2"], "rate_limit": 0.5, "sticky_exit": False},
        {"proxy": JP1},
    )
    limiters = RateLimiters.from_config({}, hot.scraping.site_config, SITE_URLS)
    router = ExitRouter.from_config(hot, SITE_URLS, {}, ExitHealth(FakeClock()), limiters)
    assert router is not None
    sent: list[float] = []
    for _ in range(3):
        lease = await router.begin(HOST)
        assert lease is not None
        async with lease.slot():
            await lease.permit()
            sent.append(clock.now)
        lease.release()
    assert [b - a >= 2 for a, b in itertools.pairwise(sent)] == [True, True]


@pytest.mark.asyncio
async def test_browser_and_direct_on_one_address_keep_the_site_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q485 验收 / G-14) 假时钟: 浏览器经全局代理、直连经同地址的出口, 两路合起来的间隔不小于设定."""
    clock = _clock_limiters(monkeypatch)
    hot = _hot({"jp1": {"url": JP1}, "jp2": {"url": JP2}}, {"proxy_exits": ["jp1"], "rate_limit": 0.5}, {"proxy": JP1})
    limiters = RateLimiters.from_config({}, hot.scraping.site_config, SITE_URLS)
    router = ExitRouter.from_config(hot, SITE_URLS, {}, ExitHealth(FakeClock()), limiters)
    assert router is not None
    web = WebClient(proxy=JP1, limiters=limiters, exit_router=router)
    sent: list[float] = []

    async def direct() -> None:
        lease = await router.begin(HOST)
        assert lease is not None
        async with lease.slot():
            await lease.permit()
            sent.append(clock.now)
        lease.release()

    async def browser() -> None:
        await web.acquire(f"https://{HOST}/web")
        sent.append(clock.now)

    for send in (direct, browser, direct, browser):
        await send()
    assert all(b - a >= 2 for a, b in itertools.pairwise(sent)), sent


class _RenderBrowser:
    """(fork, Q485) 只记发出时刻的浏览器."""

    def __init__(self, sent: list[float], clock: FakeClock, default_proxy: str | None) -> None:
        self.sent, self.clock, self.default_proxy = sent, clock, default_proxy

    async def get_page(self, url: str, **_kwargs: object) -> tuple[str, None]:
        self.sent.append(self.clock.now)
        return "<html><body>ok</body></html>", None


def _direct_and_rendered(
    monkeypatch: pytest.MonkeyPatch,
    *,
    exits: dict[str, dict[str, Any]],
    use: str,
    global_proxy: str | None = JP1,
    site_proxy: str | None = None,
) -> tuple[list[float], Any, Any]:
    clock = _clock_limiters(monkeypatch)
    hot = _hot(exits, {"proxy_exits": [use], "rate_limit": 0.5}, {"proxy": global_proxy})
    limiters = RateLimiters.from_config({}, hot.scraping.site_config, SITE_URLS)
    router = ExitRouter.from_config(hot, SITE_URLS, {}, ExitHealth(FakeClock()), limiters)
    assert router is not None
    web = WebClient(proxy=global_proxy, limiters=limiters, exit_router=router)
    sent: list[float] = []
    browser: Any = _RenderBrowser(sent, clock, global_proxy)
    client = HttpClient(web, browser, source="wayback_dmm", browser_proxy=site_proxy)

    async def direct() -> None:
        lease = await router.begin(HOST)
        assert lease is not None
        async with lease.slot():
            await lease.permit()
            sent.append(clock.now)
        lease.release()

    async def rendered() -> None:
        await client._render(f"https://{HOST}/web", headers=None, cookies=None)

    return sent, direct, rendered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exits", "global_proxy", "site_proxy"),
    [
        ({"jp1": {"url": JP1}}, JP1, None),  # 渲染走全局代理, 与出口同一地址
        ({"jp1": {"url": JP1}}, None, None),  # 没有任何代理: 渲染和出口都是直连
        ({"jp1": {"url": JP1, "egress_group": "x"}, "jp2": {"url": JP2, "egress_group": "x"}}, JP2, None),  # 同一分组
        ({"jp1": {"url": JP1}}, JP2, JP1),  # 站点代理
    ],
    ids=["global", "direct", "group", "site"],
)
async def test_rendered_and_direct_on_one_ip_share_one_bucket(
    monkeypatch: pytest.MonkeyPatch,
    exits: dict[str, dict[str, Any]],
    global_proxy: str | None,
    site_proxy: str | None,
) -> None:
    """(fork, Q485) 假时钟: 同一出口, 渲染与直连交替, 相邻间隔落在设定内."""
    use = "direct" if global_proxy is None and site_proxy is None else "jp1"
    sent, direct, rendered = _direct_and_rendered(
        monkeypatch, exits=exits, use=use, global_proxy=global_proxy, site_proxy=site_proxy
    )
    for send in (direct, rendered, direct, rendered):
        await send()
    assert [b - a for a, b in itertools.pairwise(sent)] == [2, 2, 2]


@pytest.mark.asyncio
async def test_rendered_on_another_ip_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q485) 出口不同互不影响: 渲染走 jp2, 直连走 jp1."""
    sent, direct, rendered = _direct_and_rendered(monkeypatch, exits=_JP, use="jp1", global_proxy=JP2)
    await direct()
    await rendered()
    assert sent[1] == sent[0]


@pytest.mark.asyncio
async def test_rendered_follows_the_account_layer(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q485) 账号站: 非主账号的渲染与它自己出口的直连同一个桶, 主账号仍是整站那一份, 两者互不占用."""
    clock = _clock_limiters(monkeypatch)
    named, _direct, _global = _known_exits(NetworkConfig.model_validate({"proxy_exits": _JP}))
    plan = SitePlan(
        sites=("javdb",), exits=(named["jp1"], named["jp2"]), scope="exit", sticky=True, rate=0.5, accounts=True
    )
    limiters = RateLimiters(default_rate=0.5)
    router = ExitRouter({HOST: plan}, ExitHealth(FakeClock()), limiters)
    web = WebClient(limiters=limiters, exit_router=router)

    async def render(proxy: str) -> float:
        with render_exit(proxy):
            await web.acquire(f"https://{HOST}/web")
        return clock.now

    main = await render(JP1)
    other = await render(JP2)
    assert other == main  # 另一个账号的出口, 不等主账号
    await router._exit_limiter(plan, HOST, named["jp2"]).acquire()  # 同一账号的直连
    assert clock.now - other == 2
    assert router.rendered_limiter(HOST, JP1) is None  # 主账号: 整站那一份


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", [None, JP1])
async def test_connected_address_is_checked_only_for_direct_requests(
    monkeypatch: pytest.MonkeyPatch, proxy: str | None
) -> None:
    """(fork, Q412-06) 直连发出后复查对端地址; 经代理的不查. 认不出的地址同样拒绝."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("amane.net.egress.resolve_addresses", AsyncMock(return_value={"93.184.216.34"}))
    for address in ("192.168.0.1", "not-an-address"):
        response = Response()
        response.status_code, response.primary_ip = 200, address
        web = WebClient(proxy=proxy, limiters=RateLimiters(default_rate=1000))
        stub_web_session(monkeypatch, web, Mock(request=AsyncMock(return_value=response)))
        request = web.request("GET", "http://public.example.com/a.jpg", egress=EgressPolicy())
        if proxy is None:
            with pytest.raises(RequestError, match="内网"):
                await request
        else:
            assert await request is response


@pytest.mark.asyncio
async def test_javten_clearance_pages_keep_five_seconds_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork) javten 过盾取页整站一份桶: 配了两个默认出口也不按出口分, 并发的两页至少隔 5 秒."""
    clock = _clock_limiters(monkeypatch)
    host = "javten.com"
    urls = {"javten": [f"https://{host}"], "dmm": ["https://dmm.test"]}
    hot = HotSettings.model_validate({"network": {"proxy_exits": _JP, "default_exits": ["jp1", "jp2"]}})
    cfg = hot.scraping.site_config["javten"]
    limiters = RateLimiters.from_config({}, hot.scraping.site_config, urls)
    router = ExitRouter.from_config(hot, urls, {}, ExitHealth(FakeClock()), limiters)
    assert router is not None and router.plan_for(host) is None
    started: list[float] = []

    async def get_page(url: str, **kwargs: Any) -> tuple[str, None]:
        started.append(clock.now)
        return "<html>ok</html>", None

    browser = MagicMock()
    browser.resolve.return_value = (BrowserBackendName.SOLVER,)
    browser.has_usable_backend.return_value = True
    browser.paused.return_value = False
    browser.get_page = get_page
    web = WebClient(limiters=limiters, exit_router=router)
    view = HttpClient(web=web, browser=browser).for_source("javten", cfg, urls["javten"], needs_browser=True)
    await asyncio.gather(*(view.get_html(f"https://{host}/ja/jav/search?kw={n}") for n in ("a", "b")))
    assert len(started) == 2
    assert started[1] - started[0] >= 5


@pytest.mark.asyncio
async def test_clearance_download_is_paced_on_the_exit_it_leaves_from(monkeypatch: pytest.MonkeyPatch) -> None:
    """(fork, Q485) 带过盾记录的直连走过盾记录的出口: 与从那个出口直连的请求同一个桶, 不占整站主机桶."""
    clock = _clock_limiters(monkeypatch)
    hot = _hot(_JP, {"proxy_exits": ["jp1"], "rate_limit": 0.5}, {"proxy": JP1})
    limiters = RateLimiters.from_config({}, hot.scraping.site_config, SITE_URLS)
    router = ExitRouter.from_config(hot, SITE_URLS, {}, ExitHealth(FakeClock()), limiters)
    assert router is not None
    web = WebClient(proxy=JP1, limiters=limiters, exit_router=router)
    sent: list[float] = []

    async def send(*_args: object, **_kwargs: object) -> object:
        sent.append(clock.now)
        return SimpleNamespace(status_code=200, headers={}, content=b"ok", url=f"https://{HOST}/i", cookies={})

    monkeypatch.setattr(web._session, "request", send)
    access = DirectAccess({"cf_clearance": "FAKE"}, "Mozilla/5.0 Chrome/142.0.0.0", "chrome", JP1)
    with render_exit(JP1):
        await web.acquire(f"https://{HOST}/page")
    rendered_at = clock.now
    await web._send("GET", f"https://{HOST}/i", access=access, use_proxy=False)
    assert sent[0] - rendered_at == 2
