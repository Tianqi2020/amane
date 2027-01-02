"""(fork, Q576) 原来写死在模块里的数值进了设置: 改设置值, 行为随之不同."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from amane.aggregate import tunables
from amane.cloud115.repack.pipeline import Repacker
from amane.config.manager import HotSettings
from amane.crawlers import archive, host_gate
from amane.crawlers.actor import actor_registry
from amane.crawlers.archive import find_snapshot
from amane.crawlers.queue_clock import QueueClock, bind_queue_clock
from amane.db.models import ImageReviewKind
from amane.forum import offscreen
from amane.library.outputs import OutputsStore
from amane.media import archive_still
from amane.media.cover_orient import is_dvd_jacket
from amane.media.cover_ratio import RatioKind, meets_standard
from amane.net.errors import SourceError
from amane.net.proxy_pool import host_limits
from amane.reviews.rejudge.image import judge_image
from amane.reviews.rejudge.protocol import RejudgeOutcome
from amane.scheduler.translation_hold import TranslationHold
from tests.crawlers.test_archive_pool import EXITS, URL, Clock, _429, _setup

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

MINNANO = "www.minnano-av.com"


@pytest.fixture(autouse=True)
def _unbind() -> Iterator[None]:
    yield
    tunables.bind(None)


def _bind(**sections: dict[str, Any]) -> HotSettings:
    hot = HotSettings()
    for section, values in sections.items():
        model = getattr(hot, section)
        for name, value in values.items():
            object.__setattr__(model, name, value)  # 测试用的值可以比界面允许的范围小
    tunables.bind(lambda: hot)
    return hot


def test_translation_hold_follows_the_settings() -> None:
    now = [0.0]
    bad = {"plot_outcome": "refused"}
    _bind(llm={"retry_hold_streak": 1, "retry_hold_base_seconds": 100.0, "retry_hold_max_seconds": 150.0})
    hold = TranslationHold(lambda: now[0])
    hold.note(bad)  # 一次就开始等
    now[0] = 99.0
    assert hold.active()
    now[0] = 101.0
    assert not hold.active()
    hold.note(bad)  # 翻倍 200 秒, 封顶 150
    now[0] += 149.0
    assert hold.active()
    now[0] += 2.0
    assert not hold.active()


def test_host_limits_follow_the_settings() -> None:
    before = host_limits(MINNANO)
    assert before is not None and (before.interval, before.total_multiple) == (6.0, 4.0)
    _bind(network={"minnano_interval_seconds": 9.0, "minnano_total_multiple": 2.0, "seesaawiki_interval_seconds": 7.0})
    after, wiki = host_limits(MINNANO), host_limits("seesaawiki.jp")
    assert after is not None and wiki is not None
    assert (after.interval, after.total_multiple, wiki.interval) == (9.0, 2.0, 7.0)


@pytest.mark.asyncio
async def test_host_gate_uses_the_interval_of_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []

    async def fake_run(self: object, interval: float, call: Any, **kwargs: Any) -> Any:
        seen.append(interval)
        return await call()

    async def call() -> str:
        return "ok"

    monkeypatch.setattr(archive.ArchiveGate, "run", fake_run)
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0)
    _bind(network={"seesaawiki_interval_seconds": 11.0, "minnano_interval_seconds": 13.0})
    client, _, _ = _setup(exits={})
    await host_gate.paced(client, host_gate.SEESAAWIKI_HOST, host_gate.SEESAAWIKI_INTERVAL, call)
    await host_gate.paced(client, host_gate.MINNANO_HOST, host_gate.MINNANO_INTERVAL, call)
    assert seen == [11.0, 13.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("waited", [False, True])
async def test_archive_gate_interval_and_queue_limits_follow_the_settings(
    monkeypatch: pytest.MonkeyPatch, waited: bool
) -> None:
    seen: list[tuple[float, float]] = []

    async def fake_run(self: object, interval: float, call: Any, *, queue_limit: float) -> Any:
        seen.append((interval, queue_limit))
        return await call()

    monkeypatch.setattr(archive.ArchiveGate, "run", fake_run)
    _bind(
        network={
            "archive_min_interval_seconds": 7.0,
            "archive_queue_limit_seconds": 50.0,
            "archive_queue_total_seconds": 40.0,
        }
    )
    client, _, _ = _setup(exits={})
    if waited:
        with bind_queue_clock(QueueClock()):
            await find_snapshot(client, URL)
    else:
        await find_snapshot(client, URL)
    assert seen == [(7.0, 40.0 if waited else 50.0)]


def test_archive_429_wait_follows_the_settings() -> None:
    assert (archive.rate_limit_wait(None), archive.rate_limit_wait(500)) == (30.0, 60.0)
    _bind(network={"archive_429_wait_seconds": 5.0, "archive_429_wait_max_seconds": 8.0})
    assert (archive.rate_limit_wait(None), archive.rate_limit_wait(500)) == (5.0, 8.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("cooldown", "longest", "expected"), [(25.0, 3600.0, 25.0), (25.0, 12.0, 12.0)])
async def test_archive_cooldown_follows_the_settings(
    monkeypatch: pytest.MonkeyPatch, cooldown: float, longest: float, expected: float
) -> None:
    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(archive, "_sleep", no_sleep)
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    _bind(
        network={
            "archive_min_interval_seconds": 0.0,
            "archive_cooldown_seconds": cooldown,
            "archive_cooldown_max_seconds": longest,
        }
    )
    client, _, _ = _setup(exits={}, plan={"?": [_429(None), _429(None)]})
    with pytest.raises(SourceError):
        await find_snapshot(client, URL)
    assert expected - 2.0 < archive.recovery_wait(client, "https://archive.org/x") <= expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "cap", "expected"), [(45.0, 600.0, 45.0), (45.0, 20.0, 20.0)])
async def test_archive_exit_cooldown_follows_the_settings(first: float, cap: float, expected: float) -> None:
    _bind(
        network={
            "archive_min_interval_seconds": 0.0,
            "archive_exit_cooldown_seconds": first,
            "archive_exit_cooldown_max_seconds": cap,
        }
    )
    client, _, health = _setup(plan={"a": [_429(None)]})
    await find_snapshot(client, URL)
    assert health.snapshot()[0]["cooling"] == {"archive.org": expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("tries", [1, 4])
async def test_archive_max_exit_tries_follows_the_settings(tries: int) -> None:
    _bind(network={"archive_min_interval_seconds": 0.0, "archive_max_exit_tries": tries})
    many = {f"e{i}": {"url": f"http://e{i}.pool.test:1"} for i in range(5)}
    client, web, _ = _setup(exits=many, plan={name: [_429(None)] for name in many})
    with pytest.raises(SourceError):
        await find_snapshot(client, URL)
    assert len(web.calls) == tries


@pytest.mark.asyncio
@pytest.mark.parametrize("patience", [0.0, 60.0])
async def test_archive_wait_for_resting_exits_follows_the_settings(
    monkeypatch: pytest.MonkeyPatch, patience: float
) -> None:
    clock = Clock()

    async def advance(seconds: float) -> None:
        clock.now += seconds

    monkeypatch.setattr(archive, "_sleep", advance)
    _bind(network={"archive_min_interval_seconds": 0.0, "archive_all_cooling_wait_seconds": patience})
    client, web, health = _setup(exits={"a": EXITS["a"], "b": EXITS["b"]}, clock=clock)
    plan = client.web_client.exit_router.plan_for("archive.org")  # type: ignore[union-attr]
    for spec in plan.exits:  # type: ignore[union-attr]
        health.cool(spec, "archive.org", 40.0)
    if patience:
        async with asyncio.timeout(10):
            await find_snapshot(client, URL)
        assert web.calls
    else:
        with pytest.raises(SourceError):
            await find_snapshot(client, URL)
        assert web.calls == []


def test_xslist_actor_limit_follows_the_settings() -> None:
    assert actor_registry.running_task_limits()["xslist"] == 2
    _bind(actor_scraping={"xslist_concurrent_actors": 5})
    assert actor_registry.running_task_limits()["xslist"] == 5


def test_offscreen_slow_interval_follows_the_settings() -> None:
    from tests.forum.test_offscreen import PROFILE, FakeOps, Guard
    from tests.forum.test_offscreen import Clock as WindowClock

    ops = FakeOps()
    clock = WindowClock()
    guard = Guard(ops, PROFILE, clock)
    guard.sweep()
    clock.now = offscreen.STARTUP_WINDOW_S + 1
    assert guard.sweep() == 0.25
    _bind(forum={"window_check_seconds": 3.0})
    assert guard.sweep() == 3.0


@pytest.mark.parametrize("parallel", [1, 3])
def test_repack_parallel_follows_the_settings(parallel: int) -> None:
    _bind(cloud115={"repack_parallel": parallel})
    stub: Any = MagicMock()
    repacker = Repacker(stub, stub, stub, stub, budget=stub, discard=stub, film_folders=stub, runtimes=stub)
    assert repacker._disk._value == parallel


def test_defaults_pass_their_own_validation() -> None:
    assert HotSettings.model_validate(HotSettings().model_dump()).cloud115.read_retry_waits == "5,15,45,90,180,300"
    with pytest.raises(ValueError, match="read_retry_waits"):
        HotSettings.model_validate({"cloud115": {"read_retry_waits": "a,b"}})


def test_jacket_ratio_limit_follows_the_settings() -> None:
    size = (800, 494)  # 宽高比 1.619

    def seen() -> tuple[bool, bool]:
        return is_dvd_jacket(size), meets_standard(RatioKind.JACKET, size, poster_ratio=0.7, tolerance=0.03)

    assert seen() == (False, False)
    _bind(scraping={"jacket_ratio_max": 1.65})
    assert seen() == (True, True)


def test_cover_mismatch_distance_follows_the_settings() -> None:
    row: Any = MagicMock(kind=ImageReviewKind.COVER_MISMATCH)
    row.candidates = [
        {"url": "https://a.example/x.jpg", "role": "primary", "width": 800, "height": 538, "distance": 0},
        {"url": "https://b.example/y.jpg", "role": "other", "width": 800, "height": 538, "distance": 20},
    ]

    def judge() -> RejudgeOutcome:
        return judge_image(row, thumb_urls=["https://a.example/x.jpg"], keep_existing=True)[0]

    assert judge() is RejudgeOutcome.KEEP
    _bind(scraping={"cover_mismatch_distance": 30})
    assert judge() is RejudgeOutcome.WITHDRAW


def test_outputs_busy_timeout_follows_the_settings(tmp_path: Path) -> None:
    _bind(nfo={"outputs_busy_timeout_seconds": 7.0})
    store = OutputsStore(tmp_path / "outputs.db")
    try:
        conn = store._connect(create=True)
        assert conn is not None
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 7000
    finally:
        store.close()


@pytest.mark.asyncio
async def test_archive_still_limit_follows_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int | None] = []

    def candidates(_urls: object, *, limit: int | None = None) -> list[str]:
        seen.append(limit)
        return []

    monkeypatch.setattr(archive_still, "archive_candidates", candidates)
    stub: Any = MagicMock()
    await archive_still.acquire_archived_stills(stub, {}, stub)
    _bind(scraping={"archive_still_max": 7})
    await archive_still.acquire_archived_stills(stub, {}, stub)
    assert seen == [60, 7]
