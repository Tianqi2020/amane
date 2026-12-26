"""预算用完被跳过的站, 预算恢复后自动补抓 (``handlers/budget_retry.py``)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
    def __init__(self, queued: int = 0, in_queue: list[str] | None = None) -> None:
        self.queued = queued
        self.created: list[Any] = []
        self.in_queue = in_queue or []
        self.rescue_rows: list[Any] = []
        self.state: dict[tuple[str, str], tuple[int, datetime, datetime]] = {}

    async def find_tasks(self, **_: Any) -> list[Any]:
        return [SimpleNamespace(payload={"number": n}) for n in self.in_queue]

    async def unresolved_rescue_failures(self, site: str) -> list[Any]:
        return self.rescue_rows

    async def get_budget_retry_state(self, site: str, numbers: Any) -> dict[str, tuple[int, datetime, datetime]]:
        return {n: self.state[(site, n)] for n in numbers if (site, n) in self.state}

    async def record_budget_retry(
        self, site: str, numbers: list[str], *, next_at: datetime, now: datetime, reset: Any = ()
    ) -> None:
        for n in numbers:
            old = self.state.get((site, n))
            attempts = 0 if (old is None or n in set(reset)) else old[0]
            self.state[(site, n)] = (attempts + 1, now, next_at)

    async def count_tasks(self, *_: Any) -> int:
        return self.queued

    async def create_tasks(self, task_type: Any, payloads: list[Any], priority: int = 0) -> list[Any]:
        self.created.append((task_type, payloads, priority))
        return payloads


def _failed(n: int, reason: str) -> list[SiteGap]:
    return [SiteGap(i, f"FKF-{i:03d}", "", "censored", "failed", reason, None, "raw") for i in range(1, n + 1)]


def _row(metadata_id: int, *, status: str = "failed", reason: str = "cloudflare_challenge", retries: int = 0) -> Any:
    return SimpleNamespace(
        metadata_id=metadata_id,
        site="javlibrary",
        status=status,
        reason=reason,
        retries=retries,
        last_failed_at=datetime.now(UTC),
        last_retry_at=None,
    )


def _gaps(n: int) -> list[SiteGap]:
    return [
        SiteGap(i, f"FKF-{i:03d}", "", "censored", "circuit_skipped", None, None, "lineage") for i in range(1, n + 1)
    ]


def _scheduler(
    repo: _Repo,
    session: _Session,
    monkeypatch: pytest.MonkeyPatch,
    n_gaps: int = 100,
    paused: bool = False,
    gaps: list[SiteGap] | None = None,
    ready: bool = True,
    max_attempts: int = 5,
) -> BudgetRetryScheduler:
    async def fake_gaps(*_a: Any, **kw: Any) -> list[SiteGap]:
        assert kw["skip_bases"] == ("budget_exhausted",)
        return gaps if gaps is not None else _gaps(n_gaps)

    monkeypatch.setattr(budget_retry, "list_site_gaps", fake_gaps)
    hot = SimpleNamespace(
        scraping=SimpleNamespace(
            content_routes={"censored": ["javlibrary"]},
            budget_retry_max_attempts=max_attempts,
            rescue_auto_retry=True,
            rescue_retry_max=2,
        )
    )
    sessions = SimpleNamespace(
        sessions=lambda: {"javlibrary": session},
        open_accounts=lambda _site: [session],  # 能不能用由 ``_room`` 再判一次
        wall_clock=lambda: 0.0,
    )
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
    assert all(
        p.only_sites == ["javlibrary"] and p.fresh_sites == ["javlibrary"] and p.no_organize and p.own_retry
        for p in payloads
    )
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
    assert {p.number for p in repo.created[0][1]} == {f"FKF-{i:03d}" for i in range(1, 6)}


@pytest.mark.asyncio
async def test_attempt_limit_is_persisted_and_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    """同一番号按站记次数存库: 到上限不再自动排 (换一个调度器 = 重启后也一样); 上限可配置; 超过 7 天重新计."""
    repo = _Repo()
    gaps = _gaps(3)
    first = _scheduler(repo, _Session(None, None, (0, 0)), monkeypatch, gaps=gaps, max_attempts=2)
    assert await first.tick() == 3
    assert await first.tick() == 0  # 下次最早时间没到
    # 模拟过了 REQUEUE_AFTER: 把下次时间改到过去 -> 第二次
    repo.state = {k: (a, last, datetime.now(UTC) - timedelta(minutes=1)) for k, (a, last, _) in repo.state.items()}
    restarted = _scheduler(repo, _Session(None, None, (0, 0)), monkeypatch, gaps=gaps, max_attempts=2)
    assert await restarted.tick() == 3
    assert {a for a, _, _ in repo.state.values()} == {2}
    repo.state = {k: (a, last, datetime.now(UTC) - timedelta(minutes=1)) for k, (a, last, _) in repo.state.items()}
    assert await restarted.tick() == 0  # 到上限 (2 次) 不再排
    # 上限调大就继续排
    raised = _scheduler(repo, _Session(None, None, (0, 0)), monkeypatch, gaps=gaps, max_attempts=3)
    assert await raised.tick() == 3
    # 最近一次已过 7 天: 次数重新计
    old = datetime.now(UTC) - timedelta(days=8)
    repo.state = dict.fromkeys(repo.state, (9, old, old))
    assert await raised.tick() == 3
    assert {a for a, _, _ in repo.state.values()} == {1}


@pytest.mark.asyncio
async def test_numbers_already_in_the_scrape_queue_are_not_queued_again(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _Repo(in_queue=["fkf-001", "FKF-002"])
    scheduler = _scheduler(repo, _Session(None, None, (0, 0)), monkeypatch, gaps=_gaps(4))
    assert await scheduler.tick() == 2
    assert {p.number for p in repo.created[0][1]} == {"FKF-003", "FKF-004"}


@pytest.mark.asyncio
async def test_fallback_rows_are_left_to_the_backoff_retry_but_counted_as_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """兜底行 (``source == "rescue"``) 不由预算补抓排; 浏览器暂停时的提示照样把它们算进 held."""
    gaps = [
        SiteGap(1, "FKF-001", "", "censored", "failed", "cloudflare_challenge", None, "raw"),
        SiteGap(2, "FKF-002", "", "censored", "failed", "cloudflare_challenge", None, "rescue"),
    ]
    held: list[int] = []
    monkeypatch.setattr(budget_retry.logger, "warning", lambda _event, **kw: held.append(kw["held"]))
    unlimited = _Session(None, None, (0, 0))
    assert await _scheduler(_Repo(), unlimited, monkeypatch, gaps=gaps, ready=False).tick() == 0
    assert held == [2]
    repo = _Repo()
    assert await _scheduler(repo, unlimited, monkeypatch, gaps=gaps).tick() == 1
    assert [p.number for p in repo.created[0][1]] == ["FKF-001"]


@pytest.mark.asyncio
async def test_challenge_gaps_with_a_fallback_row_are_left_to_the_backoff_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按需站过盾失败同时有缺口和失败行: 失败行 (非固定失败) 归退避重试; 预算缺口照旧."""
    gaps = [
        *_failed(3, "cloudflare_challenge"),
        SiteGap(1, "FKF-101", "", "censored", "circuit_skipped", None, None, "lineage"),
    ]
    repo = _Repo()
    repo.rescue_rows = [_row(1), _row(2, status="permanent")]
    assert await _scheduler(repo, _Session(None, None, (0, 0)), monkeypatch, gaps=gaps).tick() == 3
    assert {p.number for p in repo.created[0][1]} == {"FKF-002", "FKF-003", "FKF-101"}


@pytest.mark.asyncio
async def test_challenge_gap_is_queued_when_the_backoff_retry_has_given_up_on_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败行最新原因不是过盾类且次数已用完: 退避重试不会再排, 带过盾标记的缺口仍由这里排."""
    repo = _Repo()
    repo.rescue_rows = [_row(1, reason="parse_error", retries=2)]
    gaps = _failed(1, "cloudflare_challenge")
    assert await _scheduler(repo, _Session(None, None, (0, 0)), monkeypatch, gaps=gaps).tick() == 1
