"""预算用完被跳过的站, 预算恢复后自动补抓 (``handlers/budget_retry.py``)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from amane.handlers import budget_retry
from amane.handlers.budget_retry import REQUESTS_PER_FILM, BudgetRetryScheduler, room
from amane.lineage.site_gaps import SiteGap


class _Session:
    def __init__(self, hourly: int | None, daily: int | None, used: tuple[int, int]) -> None:
        self.hourly_limit = hourly
        self.daily_limit = daily
        self.used = used
        self.suspended_until = None

    def budget_exhausted(self, now: float) -> bool:
        return bool(
            (self.hourly_limit and self.used[0] >= self.hourly_limit)
            or (self.daily_limit and self.used[1] >= self.daily_limit)
        )

    def circuit_open(self) -> bool:
        return False

    def budget_used(self, now: float) -> tuple[int, int]:
        return self.used


class _Repo:
    def __init__(self, queued: int = 0) -> None:
        self.queued = queued
        self.created: list[Any] = []

    async def count_tasks(self, *_: Any) -> int:
        return self.queued

    async def create_tasks(self, task_type: Any, payloads: list[Any], priority: int = 0) -> list[Any]:
        self.created.append((task_type, payloads, priority))
        return payloads


def _failed(n: int, reason: str) -> list[SiteGap]:
    return [SiteGap(i, f"BUG-{i:03d}", "", "censored", "failed", reason, None, "raw") for i in range(1, n + 1)]


def _gaps(n: int) -> list[SiteGap]:
    return [
        SiteGap(i, f"BUG-{i:03d}", "", "censored", "circuit_skipped", None, None, "lineage") for i in range(1, n + 1)
    ]


def _scheduler(
    repo: _Repo,
    session: _Session,
    monkeypatch: pytest.MonkeyPatch,
    n_gaps: int = 100,
    paused: bool = False,
    gaps: list[SiteGap] | None = None,
    ready: bool = True,
) -> BudgetRetryScheduler:
    async def fake_gaps(*_a: Any, **kw: Any) -> list[SiteGap]:
        assert kw["skip_bases"] == ("budget_exhausted",)
        return gaps if gaps is not None else _gaps(n_gaps)

    monkeypatch.setattr(budget_retry, "list_site_gaps", fake_gaps)
    hot = SimpleNamespace(scraping=SimpleNamespace(content_routes={"censored": ["javlibrary"]}))
    sessions = SimpleNamespace(sessions=lambda: {"javlibrary": session}, wall_clock=lambda: 0.0)
    return BudgetRetryScheduler(
        cast("Any", repo),
        cast("Any", lambda: hot),
        cast("Any", lambda: sessions),
        lambda: None,
        lambda: paused,
        lambda site: ready,
        clock=lambda: 0.0,
    )


def test_room_keeps_a_reserve_and_takes_the_tighter_limit() -> None:
    assert room((0, 0), 200, 2000) == 200 - 40
    assert room((150, 0), 200, 2000) == 10
    assert room((0, 1900), 200, 2000) == 0
    assert room((0, 0), None, None) == -1


@pytest.mark.asyncio
async def test_recovered_budget_queues_only_that_site_with_a_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _Repo()
    scheduler = _scheduler(repo, _Session(200, 2000, (40, 100)), monkeypatch)
    queued = await scheduler.tick()
    expected = (200 - 40 - 40) // REQUESTS_PER_FILM  # 剩余额度扣余量后, 按每部片的请求数估
    assert queued == expected == 15
    [(_, payloads, priority)] = repo.created
    assert priority == -2
    assert all(p.only_sites == ["javlibrary"] and p.fresh_sites == ["javlibrary"] and p.no_organize for p in payloads)
    # 同一批不重复排
    assert await scheduler.tick() == 15
    assert {p.number for p in repo.created[1][1]}.isdisjoint({p.number for p in repo.created[0][1]})


@pytest.mark.asyncio
async def test_exhausted_budget_busy_queue_and_pause_queue_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    for session, repo, paused in (
        (_Session(200, 2000, (200, 300)), _Repo(), False),  # 预算还是满的
        (_Session(200, 2000, (0, 0)), _Repo(queued=50), False),  # 队列正忙
        (_Session(200, 2000, (0, 0)), _Repo(), True),  # 队列暂停
    ):
        assert await _scheduler(repo, session, monkeypatch, paused=paused).tick() == 0
        assert repo.created == []


@pytest.mark.asyncio
async def test_challenge_failures_wait_until_the_challenge_can_be_passed(monkeypatch: pytest.MonkeyPatch) -> None:
    """过盾要人点、暂时过不去 (浏览器通道暂停) 时不排补抓; 恢复后只排因此失败的缺口, 别的失败原因不碰."""
    gaps = [*_failed(5, "cloudflare_challenge"), SiteGap(9, "X-9", "", "censored", "failed", "timeout", None, "raw")]
    held = _scheduler(_Repo(), _Session(None, None, (0, 0)), monkeypatch, gaps=gaps, ready=False)
    assert await held.tick() == 0
    repo = _Repo()
    ready = _scheduler(repo, _Session(None, None, (0, 0)), monkeypatch, gaps=gaps, ready=True)
    assert await ready.tick() == 5
    assert {p.number for p in repo.created[0][1]} == {f"BUG-{i:03d}" for i in range(1, 6)}
