"""(fork) 兜底失败按退避自动重试 (台账 Q214): 零星失败与没发出请求的失败也会补抓, 低优先级、不整理."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.db.repos import RescueOutcome
from amane.enums import TaskType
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
    assert await schedule_backoff_retries(repo, hot, now=_T0 + timedelta(hours=7, minutes=2)) == 1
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
    for day in range(1, EXTRA_DAILY + 1):
        now += timedelta(days=1, hours=1)
        restarted = type(repo)(repo._engine)  # 进程被强行中断后重新打开同一个库
        await restarted.recover_interrupted_tasks()
        assert await schedule_backoff_retries(restarted, hot, now=now) == 1, day
    assert await schedule_backoff_retries(repo, hot, now=now + timedelta(days=2)) == 0
    assert len(await repo.unresolved_rescue_failures()) == 2  # 仍不行的留在失败清单里
