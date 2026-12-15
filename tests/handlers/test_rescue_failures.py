"""(fork) 兜底站失败的记录、站点恢复后的自动补抓、站点缺口清单 (台账 Q214)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.db.models import Metadata
from amane.db.repos import RescueOutcome
from amane.enums import TaskType
from amane.handlers.rescue_failures import (
    ANY_FIELD,
    empty_wanted_fields,
    outcomes_from_report,
    record_rescue_report,
    schedule_recovered_retries,
)
from amane.lineage.site_gaps import list_site_gaps

if TYPE_CHECKING:
    from amane.db.repository import Repository

_NOW = datetime(2026, 12, 15, tzinfo=UTC)
_ROUTES = {"censored": ["dmm"]}


def _hot(**kw: Any) -> HotSettings:
    return HotSettings(scraping=ScrapingConfig(**kw))


async def _movie(repo: Repository, number: str = "ABP-001", **fields: Any) -> Metadata:
    return await repo.upsert_metadata(number=number, **fields)


def _fail(site: str = "surugaya", reason: str | None = "cloudflare_challenge", **kw: Any) -> RescueOutcome:
    return RescueOutcome(site=site, status="failed", reason=reason, **kw)


def test_empty_wanted_fields_and_wildcard() -> None:
    meta = Metadata(number="X-1", title="t", actors=[], plot=None)
    assert empty_wanted_fields(meta, ["title", "actors", "plot", "unknown"]) == ["actors", "plot"]
    assert "actors" in empty_wanted_fields(meta, [ANY_FIELD])
    assert "title" not in empty_wanted_fields(meta, [ANY_FIELD])


def test_outcomes_from_report_site_name_and_costar_only() -> None:
    meta = Metadata(number="X-1", actors=[])
    report = [
        {"site": "surugaya", "key": "surugaya", "status": "failed", "reason": "timeout", "triggers": ["no_actors"]},
        {"site": "avbase", "key": "avbase", "status": "timeout", "triggers": ["costar_gap"]},
        {"site": "dmm", "key": "dmm", "status": "skipped"},
    ]
    one, two, three = outcomes_from_report(report, {"surugaya": {"actors", "plot"}, "avbase": {"actors"}}, meta)
    assert (one.wanted, one.costar_only) == (("actors", "plot"), False)
    assert (two.costar_only, two.status) == (True, "timeout")
    assert three.wanted == ()


@pytest.mark.asyncio(loop_scope="function")
async def test_failure_is_recorded_refreshed_and_resolved_by_an_answer(repo: Repository) -> None:
    meta = await _movie(repo)
    assert meta.id is not None
    await repo.record_rescue_outcomes(meta.id, 1, [_fail(wanted=("actors",))], fault_threshold=3, now=_NOW)
    await repo.record_rescue_outcomes(meta.id, 2, [_fail(reason="timeout", wanted=("actors",))], fault_threshold=3)
    (row,) = await repo.unresolved_rescue_failures("surugaya")
    assert (row.reason, row.task_id, row.wanted) == ("timeout", 2, ["actors"])
    # not_found 是确定的答复, 解决失败行, 不算失败
    await repo.record_rescue_outcomes(
        meta.id, 3, [RescueOutcome(site="surugaya", status="not_found")], fault_threshold=3
    )
    assert await repo.unresolved_rescue_failures("surugaya") == []
    # 再失败: 重新开始计 (重试次数清零)
    await repo.mark_rescue_retried([row.id or 0])
    await repo.record_rescue_outcomes(meta.id, 4, [_fail()], fault_threshold=3)
    (again,) = await repo.unresolved_rescue_failures()
    assert again.retries == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_site_fault_and_recovery_are_counted_per_request(repo: Repository) -> None:
    ids = [(await _movie(repo, f"ABP-{i:03d}")).id or 0 for i in range(1, 5)]
    for movie_id in ids[:2]:
        result = await repo.record_rescue_outcomes(movie_id, None, [_fail()], fault_threshold=3)
        assert result.faulty_sites == ()
    # 冷却占位 (没发请求) 不计入连续失败
    skipped = await repo.record_rescue_outcomes(ids[2], None, [_fail(reason="cooldown")], fault_threshold=3)
    assert skipped.faulty_sites == ()
    third = await repo.record_rescue_outcomes(ids[2], None, [_fail()], fault_threshold=3)
    assert third.faulty_sites == ("surugaya",)
    # 再失败不重复报故障; 首次有答复才算恢复, 之后的答复不再报
    again = await repo.record_rescue_outcomes(ids[3], None, [_fail()], fault_threshold=3)
    assert again.faulty_sites == ()
    ok = await repo.record_rescue_outcomes(
        ids[3], None, [RescueOutcome(site="surugaya", status="accepted")], fault_threshold=3
    )
    assert ok.recovered_sites == ("surugaya",)
    ok2 = await repo.record_rescue_outcomes(
        ids[0], None, [RescueOutcome(site="surugaya", status="unused")], fault_threshold=3
    )
    assert ok2.recovered_sites == ()
    (health,) = await repo.rescue_site_health()
    assert (health.consecutive_failures, health.faulty_since) == (0, None)


@pytest.mark.asyncio(loop_scope="function")
async def test_recovery_queues_only_site_scrapes_for_titles_still_missing_fields(repo: Repository) -> None:
    missing = await _movie(repo, "ABP-001", title="t")  # 没有演员
    filled = await _movie(repo, "ABP-002", title="t", actors=["A"])
    costar = await _movie(repo, "ABP-003", title="t")
    tried = await _movie(repo, "ABP-004", title="t")
    for movie, costar_only in ((missing, False), (filled, False), (costar, True), (tried, False)):
        assert movie.id is not None
        outcome = replace(_fail(wanted=("actors",)), costar_only=costar_only)
        await repo.record_rescue_outcomes(movie.id, None, [outcome], fault_threshold=99)
    await repo.mark_rescue_retried([(await repo.unresolved_rescue_failures(metadata_ids=[tried.id or 0]))[0].id or 0])
    hot = _hot(rescue_retry_max=1)
    assert await schedule_recovered_retries(repo, hot, "surugaya") == 1
    (task,) = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    payload = task.payload
    assert payload["number"] == "ABP-001"
    assert payload["only_sites"] == ["surugaya"] and payload["fresh_sites"] == ["surugaya"]
    assert payload["no_organize"] is True
    # 已达次数上限: 再恢复也不再排
    assert await schedule_recovered_retries(repo, hot, "surugaya") == 0
    assert await schedule_recovered_retries(repo, _hot(rescue_retry_max=0), "surugaya") == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_limit_caps_one_recovery(repo: Repository) -> None:
    for i in range(1, 6):
        movie = await _movie(repo, f"ABP-{i:03d}")
        await repo.record_rescue_outcomes(movie.id or 0, None, [_fail(wanted=("actors",))], fault_threshold=99)
    assert await schedule_recovered_retries(repo, _hot(rescue_retry_batch=2), "surugaya") == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_record_report_queues_retries_on_recovery_and_respects_the_switch(repo: Repository) -> None:
    old = await _movie(repo, "ABP-001")
    new = await _movie(repo, "ABP-002")
    hot = _hot(rescue_fault_threshold=1)
    failing = [
        {"site": "surugaya", "key": "surugaya", "status": "failed", "reason": "timeout", "triggers": ["no_actors"]}
    ]
    await record_rescue_report(repo, hot, old, 1, failing, {"surugaya": {"actors"}})
    answered = [{"site": "surugaya", "key": "surugaya", "status": "accepted", "triggers": ["no_actors"]}]
    await record_rescue_report(repo, _hot(rescue_fault_threshold=1, rescue_auto_retry=False), new, 2, answered, {})
    assert await repo.list_tasks(task_types=[TaskType.SCRAPE]) == []  # 开关关: 恢复了也不排
    # 开关开: 再来一轮失败 -> 恢复
    await record_rescue_report(repo, hot, old, 3, failing, {"surugaya": {"actors"}})
    await record_rescue_report(repo, hot, new, 4, answered, {})
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert [t.payload["number"] for t in tasks] == ["ABP-001"]


@pytest.mark.asyncio(loop_scope="function")
async def test_site_gaps_list_failed_fallback_sites_until_answered(repo: Repository) -> None:
    movie = await _movie(repo, "ABP-001")
    assert movie.id is not None
    await repo.record_rescue_outcomes(movie.id, 7, [_fail()], fault_threshold=3)
    gaps = await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["failed"])
    assert [(g.number, g.state, g.reason, g.source) for g in gaps] == [
        ("ABP-001", "failed", "cloudflare_challenge", "rescue")
    ]
    assert await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["missing"]) == []
    await repo.record_rescue_outcomes(
        movie.id, 8, [RescueOutcome(site="surugaya", status="accepted")], fault_threshold=3
    )
    assert await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["failed"]) == []
