"""预算用完被跳过的站, 预算恢复后自动补抓 (``handlers/budget_retry.py``)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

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


def _gaps(n: int) -> list[SiteGap]:
    return [
        SiteGap(i, f"BUG-{i:03d}", "", "censored", "circuit_skipped", None, None, "lineage") for i in range(1, n + 1)
    ]


def _scheduler(
    repo: _Repo, session: _Session, monkeypatch: pytest.MonkeyPatch, n_gaps: int = 100, paused: bool = False
) -> BudgetRetryScheduler:
    async def fake_gaps(*_a: Any, **kw: Any) -> list[SiteGap]:
        assert kw["states"] == ("circuit_skipped",) and kw["skip_bases"] == ("budget_exhausted",)
        return _gaps(n_gaps)

    monkeypatch.setattr(budget_retry, "list_site_gaps", fake_gaps)
    hot = SimpleNamespace(scraping=SimpleNamespace(content_routes={"censored": ["javlibrary"]}))
    sessions = SimpleNamespace(sessions=lambda: {"javlibrary": session}, wall_clock=lambda: 0.0)
    return BudgetRetryScheduler(repo, lambda: hot, lambda: sessions, lambda: None, lambda: paused, clock=lambda: 0.0)  # type: ignore[arg-type]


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
        (_Session(None, None, (0, 0)), _Repo(), False),  # 没有预算上限的站不归这里管
    ):
        assert await _scheduler(repo, session, monkeypatch, paused=paused).tick() == 0
        assert repo.created == []
