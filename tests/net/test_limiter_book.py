"""保存设置会重建网络栈: 同一个限速桶新旧两套共用一份, 合计不超过设置的频率; 没有抖动的站也按任务优先级放行."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.concurrency.priority import bind_task_priority
from amane.config import HotSettings, SiteConfig
from amane.config.manager import ProxyExit
from amane.crawlers import archive, host_gate
from amane.net.http import RateLimiters
from amane.net.limiter_book import LimiterBook
from amane.net.proxy_pool import ExitHealth, ExitRouter

HOST = "acct.example.test"


def _limiters(book: LimiterBook, rate: float, **extra: Any) -> RateLimiters:
    cfg = {"acct": SiteConfig(rate_limit=rate, base_url=f"https://{HOST}", **extra)}
    return RateLimiters.from_config({}, cfg, {"acct": []}, book=book)


@pytest.mark.asyncio
async def test_rebuilt_stack_keeps_the_interval_between_old_and_new() -> None:
    book = LimiterBook()
    old = _limiters(book, 10.0)
    await old.get(HOST).acquire()
    new = _limiters(book, 10.0)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await asyncio.gather(new.get(HOST).acquire(), old.get(HOST).acquire())
    assert loop.time() - started >= 0.17  # 两次都要排在第一次之后各隔 0.1 秒; 各用一份时新的那次立即放行


def test_old_stack_does_not_undo_the_new_settings() -> None:
    book = LimiterBook()
    old = RateLimiters.from_config({}, {}, {}, default_rate=5, book=book)  # 旧设置里没有这个站
    new = _limiters(book, 0.1)
    assert old.get(HOST) is new.get(HOST)  # 旧 worker 之后才第一次访问它
    assert new.get(HOST).time_period == pytest.approx(10.0)


def test_seats_follow_the_new_limit() -> None:
    book = LimiterBook()
    old = _limiters(book, 1.0, max_concurrency=1)
    new = _limiters(book, 1.0, max_concurrency=3)
    assert old.slot(HOST) is new.slot(HOST)
    assert cast("Any", new.slot(HOST))._value == 3


def _router(health: ExitHealth, rate: float) -> ExitRouter:
    hot = HotSettings()
    hot.network.proxy_exits = {"a": ProxyExit(url="http://127.0.0.1:1"), "b": ProxyExit(url="http://127.0.0.1:2")}
    hot.network.default_exits = ["a", "b"]
    hot.scraping.site_config = {"open": SiteConfig(rate_limit=rate, base_url=f"https://{HOST}")}
    router = ExitRouter.from_config(hot, {"open": []}, {}, health, RateLimiters())
    assert router is not None
    return router


@pytest.mark.asyncio
async def test_exit_buckets_survive_a_rebuild() -> None:
    health = ExitHealth()
    old, new = _router(health, 1.0), _router(health, 0.5)
    first = await old.begin(HOST)
    second = await new.begin(HOST)
    assert first is not None and second is not None and first.spec.name == second.spec.name
    assert old.limiter(first) is new.limiter(second)
    assert old.limiter(first).time_period == pytest.approx(2.0)


def test_host_gates_survive_a_rebuild() -> None:
    scope = ExitHealth()
    old, new = (cast("Any", SimpleNamespace(web_client=SimpleNamespace(gate_scope=scope))) for _ in range(2))
    assert host_gate.gate_for(old, HOST) is host_gate.gate_for(new, HOST)
    assert archive._gate_for(old) is archive._gate_for(new)


@pytest.mark.asyncio
async def test_sites_without_jitter_let_the_manual_task_go_first() -> None:
    limiter = RateLimiters(default_rate=50).get(HOST)
    await limiter.acquire()
    order: list[str] = []

    async def ask(name: str, priority: int) -> None:
        with bind_task_priority(priority):
            await limiter.acquire()
        order.append(name)

    batch = [asyncio.create_task(ask(f"batch{i}", 0)) for i in range(4)]
    await asyncio.sleep(0)
    manual = asyncio.create_task(ask("manual", 10))
    await asyncio.gather(manual, *batch)
    assert order.index("manual") == 1  # 只排在已经轮到的那一个后面
