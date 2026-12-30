"""(fork) 兜底失败按退避自动重试 (台账 Q214): 零星失败与没发出请求的失败也会补抓, 低优先级、不整理."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.db.models import TaskStatus
from amane.db.repos import RescueOutcome
from amane.enums import TaskType
from amane.handlers.budget_retry import BudgetRetryScheduler
from amane.handlers.rescue_backoff import (
    EXTRA_DAILY,
    PRIORITY,
    RescueBackoffScheduler,
    due_at,
    next_auto_retry_at,
    schedule_backoff_retries,
)

if TYPE_CHECKING:
    from amane.db.repository import Repository

_T0 = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def _hot(**kw: Any) -> HotSettings:
    return HotSettings(scraping=ScrapingConfig(**kw))


def _fail(site: str = "wayback_dmm", reason: str | None = "cooldown", *, costar_only: bool = False) -> RescueOutcome:
    return RescueOutcome(site=site, status="failed", reason=reason, wanted=("plot",), costar_only=costar_only)


async def _drain(repo: Repository) -> None:
    """排队的刮削标成结束: 队列里还有同号任务时退避重试不排下一次."""
    for task in await repo.find_tasks(statuses=[TaskStatus.QUEUED], task_types=[TaskType.SCRAPE]):
        await repo.fail_task(task.id or 0, "done")


def test_backoff_schedule_is_1h_6h_24h() -> None:
    assert due_at(_T0, None, 0) == _T0 + timedelta(hours=1)
    assert due_at(_T0, _T0 + timedelta(hours=1), 1) == _T0 + timedelta(hours=7)
    assert due_at(_T0, None, 9) == _T0 + timedelta(hours=24)  # 超过档数沿用最后一档


@pytest.mark.asyncio(loop_scope="function")
async def test_no_request_failures_are_retried_on_backoff_not_counted_as_health(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-227")
    assert meta.id is not None
    for reason in ("cooldown", "rate_limited"):
        await repo.record_rescue_outcomes(meta.id, 1, [_fail(reason=reason)], fault_threshold=1, now=_T0)
    assert await repo.rescue_site_health() == []  # 没发请求的失败不计入站点健康, 站点不会被判故障
    hot = _hot(rescue_retry_max=2)
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(minutes=30)) == 0  # 还没到期
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=1, minutes=1)) == 1
    (task,) = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert task.priority == PRIORITY < -1
    assert task.payload["only_sites"] == ["wayback_dmm"] and task.payload["no_organize"] is True
    assert task.payload["own_retry"] is True  # (fork) 自己管退避
    await _drain(repo)
    # 第二次: 距上次补抓 6 小时
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=3)) == 0
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=7, minutes=2)) == 1


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("reason", "site", "after_cap"),
    [
        # 没发出请求 / 被限流: 不说明这个站没有这部片, 用完次数后仍按最后一档 (24 小时) 重试
        ("rate_limited", "wayback_dmm", True),
        ("cooldown", "wayback_dmm", True),
        ("fetch_timeout", "javlibrary", True),
        # 真发了请求的失败: 到上限就停
        ("http_error", "wayback_dmm", False),
        ("fetch_timeout", "wayback_dmm", True),
        (None, "wayback_dmm", False),
    ],
)
async def test_retry_cap_skips_rows_whose_last_failure_sent_no_request(
    repo: Repository, reason: str | None, site: str, after_cap: bool
) -> None:
    meta = await repo.upsert_metadata(number="SHKD-227")
    assert meta.id is not None
    await repo.record_rescue_outcomes(meta.id, 1, [_fail(site=site, reason=reason)], fault_threshold=99, now=_T0)
    hot = _hot(rescue_retry_max=2)
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=1, minutes=1)) == 1
    await _drain(repo)
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=7, minutes=2)) == 1
    await _drain(repo)
    # 两次用完: 第三次只排最近一次失败没发出请求的行, 间隔 24 小时
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=20)) == 0
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=31, minutes=3)) == int(after_cap)
    (row,) = await repo.unresolved_rescue_failures()
    expected = row.last_retry_at.replace(tzinfo=UTC) + timedelta(hours=24) if after_cap and row.last_retry_at else None
    assert next_auto_retry_at(row, auto_retry=True, retry_max=2) == expected


@pytest.mark.asyncio(loop_scope="function")
async def test_skips_filled_faulty_site_and_switch(repo: Repository) -> None:
    filled = await repo.upsert_metadata(number="ABP-001", plot="已有简介")
    await repo.record_rescue_outcomes(filled.id or 0, None, [_fail()], fault_threshold=99, now=_T0)
    later = _T0 + timedelta(hours=2)
    hot = _hot()
    assert await schedule_backoff_retries(repo, hot, now=later) == 0
    other = await repo.upsert_metadata(number="ABP-003")
    await repo.record_rescue_outcomes(
        other.id or 0, None, [_fail(site="surugaya", reason="timeout")], fault_threshold=1, now=_T0
    )
    assert await schedule_backoff_retries(repo, hot, now=later) == 0  # surugaya 判故障中, 等恢复补抓
    await repo.record_rescue_outcomes(
        other.id or 0,
        None,
        [RescueOutcome(site="wayback_dmm", status="failed", reason="cooldown", wanted=("plot",))],
        fault_threshold=99,
        now=_T0,
    )
    assert await schedule_backoff_retries(repo, _hot(rescue_auto_retry=False), now=later) == 0
    assert await schedule_backoff_retries(repo, _hot(rescue_retry_max=0), now=later) == 0
    assert await schedule_backoff_retries(repo, hot, now=later) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_scheduler_tick_waits_while_paused_or_busy(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-223")
    await repo.record_rescue_outcomes(
        meta.id or 0,
        None,
        [_fail(reason="rate_limited")],
        fault_threshold=99,
        now=datetime.now(UTC) - timedelta(days=1),
    )
    paused = RescueBackoffScheduler(repo, _hot, lambda: True)
    assert await paused.tick() == 0
    assert await RescueBackoffScheduler(repo, _hot, lambda: False).tick() == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_rows_whose_wanted_fields_are_filled_are_closed_and_films_are_read_in_one_batch(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B12: 想补的字段已有值的失败行直接结案 (nothing_to_fill), 之后不再被每轮重判; 影片批量读取, 不再逐行 get_metadata."""
    filled = [await repo.upsert_metadata(number=f"FIL-{i:03d}", plot="已有简介") for i in range(3)]
    empty = await repo.upsert_metadata(number="EMP-001")
    for movie in (*filled, empty):
        await repo.record_rescue_outcomes(movie.id or 0, None, [_fail()], fault_threshold=99, now=_T0)

    async def no_single_reads(*_a: object, **_k: object) -> None:
        raise AssertionError("不应逐行读影片")

    monkeypatch.setattr(repo, "get_metadata", no_single_reads)
    calls = 0
    original = repo.get_metadata_by_ids

    async def counting(ids: Any) -> Any:
        nonlocal calls
        calls += 1
        return await original(ids)

    monkeypatch.setattr(repo, "get_metadata_by_ids", counting)
    later = _T0 + timedelta(hours=2)
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 1  # 只有 EMP-001 还缺
    assert calls == 1
    open_rows = await repo.unresolved_rescue_failures()
    assert [row.metadata_id for row in open_rows] == [empty.id]
    async with repo._session() as session:
        from sqlmodel import select

        from amane.db.rescue_failure_models import RescueFailure

        closed = (await session.exec(select(RescueFailure).where(RescueFailure.resolved_at.is_not(None)))).all()  # type: ignore[union-attr]
    assert sorted(row.metadata_id for row in closed) == sorted(m.id or 0 for m in filled)
    assert {row.resolved_by for row in closed} == {"nothing_to_fill"}


@pytest.mark.asyncio(loop_scope="function")
async def test_transient_rows_go_daily_after_the_cap_and_survive_restart(repo: Repository) -> None:
    """一时原因: 用完 rescue_retry_max 后每天一次, 最多再 EXTRA_DAILY 次; 次数在库里, 换个进程接着算.
    只因共演缺口的行 (字段都齐) 也补; 其它原因的到上限就停."""
    movie = await repo.upsert_metadata(number="ABP-010", plot="已有简介")
    other = await repo.upsert_metadata(number="ABP-011")
    await repo.record_rescue_outcomes(
        movie.id or 0, None, [_fail(site="surugaya", reason="network", costar_only=True)], fault_threshold=99, now=_T0
    )
    await repo.record_rescue_outcomes(
        other.id or 0, None, [_fail(site="surugaya", reason="parse_error")], fault_threshold=99, now=_T0
    )
    hot = _hot(rescue_retry_max=1)
    now = _T0 + timedelta(days=1, hours=1)
    assert await schedule_backoff_retries(repo, hot, now=now) == 2
    await _drain(repo)
    for day in range(1, EXTRA_DAILY + 1):
        now += timedelta(days=1, hours=1)
        restarted = type(repo)(repo._engine)  # 进程被强行中断后重新打开同一个库
        await restarted.recover_interrupted_tasks()
        assert await schedule_backoff_retries(restarted, hot, now=now) == 1, day
        await _drain(restarted)
    assert await schedule_backoff_retries(repo, hot, now=now + timedelta(days=2)) == 0
    assert len(await repo.unresolved_rescue_failures()) == 2  # 仍不行的留在失败清单里


@pytest.mark.asyncio(loop_scope="function")
async def test_tick_closes_never_asked_rows_instead_of_queueing_them(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-230")
    await repo.record_rescue_outcomes(
        meta.id or 0,
        None,
        [_fail(site="surugaya", reason="network", costar_only=True)],
        fault_threshold=99,
        now=datetime.now(UTC) - timedelta(days=2),
    )
    assert await RescueBackoffScheduler(repo, _hot).tick() == 0
    assert await repo.unresolved_rescue_failures() == []
    assert await schedule_backoff_retries(repo, _hot(), now=datetime.now(UTC) + timedelta(days=3)) == 0
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_challenge_rows_wait_for_the_site_without_using_up_retries(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-231")
    await repo.record_rescue_outcomes(
        meta.id or 0, None, [_fail(site="surugaya", reason="corner_timeout")], fault_threshold=99, now=_T0
    )
    later = _T0 + timedelta(hours=2)
    assert await schedule_backoff_retries(repo, _hot(), now=later, challenge_ready=lambda _site: False) == 0
    (row,) = await repo.unresolved_rescue_failures()
    assert (row.retries, row.last_retry_at) == (0, None)
    assert await schedule_backoff_retries(repo, _hot(), now=later, challenge_ready=lambda _site: True) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_film_already_in_the_scrape_queue_is_not_queued_again(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-232")
    await repo.record_rescue_outcomes(meta.id or 0, None, [_fail()], fault_threshold=99, now=_T0)
    await repo.create_task(TaskType.SCRAPE, {"number": "shkd-232"})
    later = _T0 + timedelta(hours=2)
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 0  # 排队中
    assert await repo.claim_next_task() is not None
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 0  # 在跑
    (row,) = await repo.unresolved_rescue_failures()
    assert row.retries == 0
    for task in await repo.find_tasks(statuses=[TaskStatus.RUNNING], task_types=[TaskType.SCRAPE]):
        await repo.complete_task(task.id or 0)
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_fallback_challenge_failure_is_queued_once_by_backoff_only(repo: Repository) -> None:
    """同一条兜底过盾失败: 预算补抓不排, 退避重试排一次, 1 小时内不重复."""
    meta = await repo.upsert_metadata(number="SHKD-233")
    await repo.record_rescue_outcomes(
        meta.id or 0,
        None,
        [_fail(site="surugaya", reason="cloudflare_challenge")],
        fault_threshold=99,
        now=datetime.now(UTC) - timedelta(hours=2),
    )
    account = SimpleNamespace(
        circuit_open=lambda: False,
        suspended_until=None,
        budget_exhausted=lambda _now: False,
        hourly_limit=None,
        daily_limit=None,
    )
    sessions = SimpleNamespace(
        sessions=lambda: {"surugaya": account}, open_accounts=lambda _site: [account], wall_clock=lambda: 0.0
    )
    budget = BudgetRetryScheduler(repo, _hot, cast("Any", lambda: sessions), lambda: None)
    assert await budget.tick() == 0
    backoff = RescueBackoffScheduler(repo, _hot)
    assert await backoff.tick() == 1
    await _drain(repo)
    assert await backoff.tick() == 0  # 距上次补抓不到 6 小时
    assert await budget.tick() == 0
    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_faulty_site_gets_one_challenge_probe_per_round_when_the_challenge_can_be_passed(
    repo: Repository,
) -> None:
    films = [await repo.upsert_metadata(number=f"SHKD-{n}") for n in (240, 241, 242)]
    for film, reason in zip(films, ("network", "corner_timeout", "cloudflare_challenge"), strict=True):
        await repo.record_rescue_outcomes(
            film.id or 0, None, [_fail(site="surugaya", reason=reason)], fault_threshold=1, now=_T0
        )
    later = _T0 + timedelta(hours=2)
    assert await schedule_backoff_retries(repo, _hot(), now=later, challenge_ready=lambda _site: False) == 0
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 1
    (task,) = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert task.payload["number"] in {"SHKD-241", "SHKD-242"}  # 别的原因的行照旧不排


@pytest.mark.asyncio(loop_scope="function")
async def test_challenge_rows_have_no_permanent_retry_cap(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-243")
    await repo.record_rescue_outcomes(
        meta.id or 0, None, [_fail(site="surugaya", reason="corner_cooldown")], fault_threshold=99, now=_T0
    )
    (row,) = await repo.unresolved_rescue_failures()
    for _ in range(EXTRA_DAILY + 3):
        await repo.mark_rescue_retried([row.id or 0], now=_T0)
    # 补抓后又写回一次过盾失败: 仍每天一次
    failed_again = _T0 + timedelta(minutes=5)
    await repo.record_rescue_outcomes(
        meta.id or 0, None, [_fail(site="surugaya", reason="corner_cooldown")], fault_threshold=99, now=failed_again
    )
    (row,) = await repo.unresolved_rescue_failures()
    assert row.retries == EXTRA_DAILY + 3
    assert next_auto_retry_at(row, auto_retry=True, retry_max=1) == _T0 + timedelta(hours=24)
    hot = _hot(rescue_retry_max=1)
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=23)) == 0
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=25)) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_challenge_rows_slow_down_to_weekly_when_retries_write_nothing_back(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-245")
    outcome = _fail(site="surugaya", reason="cloudflare_challenge")
    await repo.record_rescue_outcomes(meta.id or 0, None, [outcome], fault_threshold=99, now=_T0)
    (row,) = await repo.unresolved_rescue_failures()
    for _ in range(EXTRA_DAILY + 1):
        await repo.mark_rescue_retried([row.id or 0], now=_T0)
    (row,) = await repo.unresolved_rescue_failures()
    assert next_auto_retry_at(row, auto_retry=True, retry_max=1) == _T0 + timedelta(days=7)
    hot = _hot(rescue_retry_max=1)
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(days=6)) == 0
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(days=7, minutes=1)) == 1  # 只放慢, 不停


@pytest.mark.asyncio(loop_scope="function")
async def test_only_a_queued_task_that_would_ask_the_same_site_blocks_the_retry(repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="SHKD-244")
    await repo.record_rescue_outcomes(meta.id or 0, None, [_fail()], fault_threshold=99, now=_T0)
    later = _T0 + timedelta(hours=2)
    task = await repo.create_task(TaskType.SCRAPE, {"number": "SHKD-244", "only_sites": ["hmv", "wayback_dmm"]})
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 0
    await repo.fail_task(task.id or 0, "done")
    await repo.create_task(TaskType.SCRAPE, {"number": "SHKD-244", "only_sites": ["hmv"]})
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_tick_goes_on_when_the_actor_idle_backfill_fails(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: list[str] = []

    def step(name: str) -> Any:
        async def run(*_args: Any, **_kwargs: Any) -> int:
            ran.append(name)
            return 0

        return run

    async def broken(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("boom")

    module = "amane.handlers.rescue_backoff"
    monkeypatch.setattr(f"{module}.queue_actor_idle_backfill", broken)
    for name in ("schedule_backoff_retries", "queue_online_checks", "queue_actor_gap_backfill"):
        monkeypatch.setattr(f"{module}.{name}", step(name))
    assert await RescueBackoffScheduler(repo, _hot).tick() == 0
    assert ran == ["schedule_backoff_retries", "queue_online_checks", "queue_actor_gap_backfill"]
