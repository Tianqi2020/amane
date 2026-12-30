"""(fork) 兜底站失败的记录、站点恢复后的自动补抓、站点缺口清单 (台账 Q214)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings, ScrapingConfig
from amane.db.models import CostarStatus, Metadata, TaskStatus
from amane.db.repos import RescueOutcome
from amane.db.repos.rescue_failures import NAMED_ASK
from amane.enums import SiteName, TaskType
from amane.handlers.rescue_failures import (
    ANY_FIELD,
    NEVER_ASKED,
    empty_wanted_fields,
    is_never_asked,
    outcomes_from_report,
    record_rescue_report,
    resolve_never_asked,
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
        {"site": "avbase", "key": "avbase", "status": "timeout", "reason": "fetch_timeout", "triggers": ["costar_gap"]},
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
    await repo.record_rescue_outcomes(movie.id, 7, [_fail(wanted=("actors",))], fault_threshold=3)
    gaps = await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["failed"])
    assert [(g.number, g.state, g.reason, g.source) for g in gaps] == [
        ("ABP-001", "failed", "cloudflare_challenge", "rescue")
    ]
    assert await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["missing"]) == []
    await repo.record_rescue_outcomes(
        movie.id, 8, [RescueOutcome(site="surugaya", status="accepted")], fault_threshold=3
    )
    assert await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["failed"]) == []


def test_failed_without_a_reason_is_a_miss_not_a_failure() -> None:
    """站点 200 返回空 / None、没有失败原因 (miss@200) 是「查无此片」: 记成 not_found, 不进失败表也不计站点故障."""
    meta = Metadata(number="X-1", actors=[])
    report = [
        {"site": "hmv", "key": "hmv", "status": "failed"},
        {"site": "avwiki_perfect", "key": "avwiki_perfect", "status": "timeout", "reason": ""},
        {"site": "surugaya", "key": "surugaya", "status": "failed", "reason": "cloudflare_challenge"},
    ]
    hmv, perfect, surugaya = outcomes_from_report(report, {}, meta)
    assert (hmv.status, perfect.status, surugaya.status) == ("not_found", "not_found", "failed")


def test_wanted_order_is_stable_for_set_input() -> None:
    meta = Metadata(number="X-1", actors=[], title="", plot=None)
    report = [{"site": "surugaya", "key": "surugaya", "status": "failed", "reason": "timeout"}]
    for _ in range(5):  # 集合来的取值: wanted 按名字排序, 与集合内部顺序无关
        wanted = outcomes_from_report(report, {"surugaya": {"actors", "title", "plot"}}, meta)[0].wanted
        assert wanted == ("actors", "plot", "title")


@pytest.mark.asyncio(loop_scope="function")
async def test_queue_timeout_is_not_counted_against_site_health(repo: Repository) -> None:
    movie = await _movie(repo, "ABP-009")
    assert movie.id is not None
    out = RescueOutcome(site="wayback_dmm", status="timeout", reason="queue_timeout", wanted=("actors",))
    await repo.record_rescue_outcomes(movie.id, 1, [out], fault_threshold=1)
    assert [h.site for h in await repo.rescue_site_health()] == []  # 没发请求: 不建健康行, 也不会判故障
    assert len(await repo.unresolved_rescue_failures("wayback_dmm")) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_nothing_to_fill_resolves_old_failure_and_filled_rows_are_not_gaps(repo: Repository) -> None:
    movie = await _movie(repo, "ABP-010", title="t")  # 没有演员
    assert movie.id is not None
    await repo.record_rescue_outcomes(movie.id, 1, [_fail(wanted=("actors",))], fault_threshold=3)
    assert len(await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["failed"])) == 1
    # 演员被别的来源补齐了: 不再列缺口 (失败行本身仍在, 等下一次答复或「字段都有了」)
    await repo.update_metadata(movie.id, actors=["A"])
    assert await list_site_gaps(repo, None, "surugaya", routes=_ROUTES, states=["failed"]) == []
    skipped = RescueOutcome(site="surugaya", status="skipped", reason="nothing_to_fill")
    await repo.record_rescue_outcomes(movie.id, 2, [skipped], fault_threshold=3)
    assert await repo.unresolved_rescue_failures("surugaya") == []


@pytest.mark.asyncio(loop_scope="function")
async def test_rescue_failed_task_ids_only_counts_unresolved_rows(repo: Repository) -> None:
    movie = await _movie(repo, "ABP-011")
    assert movie.id is not None
    await repo.record_rescue_outcomes(movie.id, 41, [_fail(wanted=("actors",))], fault_threshold=3)
    assert await repo.rescue_failed_task_ids([41, 42]) == {41}
    assert await repo.rescue_failed_task_ids([]) == set()
    await repo.record_rescue_outcomes(
        movie.id, 43, [RescueOutcome(site="surugaya", status="accepted")], fault_threshold=3
    )
    assert await repo.rescue_failed_task_ids([41]) == set()


@pytest.mark.asyncio(loop_scope="function")
async def test_browser_paused_is_not_site_health_and_refunds_the_retry(repo: Repository) -> None:
    """Q229: 浏览器暂停造成的失败 (没发请求) 记失败行但不计站点健康; 补抓排出后的这次失败退回那次补抓次数."""
    ids = [(await _movie(repo, f"ABP-{i:03d}")).id or 0 for i in range(1, 5)]
    for movie_id in ids:
        res = await repo.record_rescue_outcomes(movie_id, None, [_fail(reason="browser_paused")], fault_threshold=2)
        assert res.faulty_sites == ()
    assert await repo.rescue_site_health() == []
    assert len(await repo.unresolved_rescue_failures("surugaya")) == 4

    (row, *_) = await repo.unresolved_rescue_failures("surugaya")
    await repo.mark_rescue_retried([row.id or 0])  # 补抓排出
    await repo.record_rescue_outcomes(row.metadata_id, 9, [_fail(reason="browser_paused")], fault_threshold=2)
    again = next(r for r in await repo.unresolved_rescue_failures("surugaya") if r.id == row.id)
    assert again.retries == 0  # 退回
    await repo.record_rescue_outcomes(row.metadata_id, 10, [_fail(reason="browser_paused")], fault_threshold=2)
    again = next(r for r in await repo.unresolved_rescue_failures("surugaya") if r.id == row.id)
    assert again.retries == 0  # 不重复退 (也不会变负)

    await repo.mark_rescue_retried([row.id or 0])
    await repo.record_rescue_outcomes(row.metadata_id, 11, [_fail(reason="cloudflare_challenge")], fault_threshold=2)
    again = next(r for r in await repo.unresolved_rescue_failures("surugaya") if r.id == row.id)
    assert again.retries == 1  # 真实失败照旧占一次


@pytest.mark.asyncio(loop_scope="function")
async def test_paused_rows_are_requeued_when_the_site_first_answers(repo: Repository) -> None:
    """Q229 复审 2: 浏览器暂停记下的失败行 (没动站点健康) 在该站首次有答复时排补抓; 已排未跑的不重复排."""
    paused = await _movie(repo, "ABP-001")
    other = await _movie(repo, "ABP-002")
    answering = await _movie(repo, "ABP-003")
    hot = _hot(rescue_fault_threshold=99)
    for movie in (paused, other):
        await repo.record_rescue_outcomes(
            movie.id or 0, None, [_fail(reason="browser_paused", wanted=("actors",))], fault_threshold=99
        )
    # 另一片是真实失败 (非暂停): 不在这次按原因补抓里
    await repo.record_rescue_outcomes(
        other.id or 0, None, [_fail(reason="timeout", wanted=("actors",))], fault_threshold=99
    )
    answered = [{"site": "surugaya", "key": "surugaya", "status": "accepted", "triggers": ["no_actors"]}]
    await record_rescue_report(repo, hot, answering, 5, answered, {})
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
    assert [t.payload["number"] for t in tasks] == ["ABP-001"]
    assert tasks[0].payload["only_sites"] == ["surugaya"]
    # 再答复一次: ABP-001 的补抓已排还没跑, 不重复排
    again = await _movie(repo, "ABP-004")
    await record_rescue_report(repo, hot, again, 6, answered, {})
    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == 1
    # 开关关: 不排
    off = _hot(rescue_fault_threshold=99, rescue_auto_retry=False)
    third = await _movie(repo, "ABP-005")
    await repo.record_rescue_outcomes(
        third.id or 0, None, [_fail(reason="browser_paused", wanted=("actors",))], fault_threshold=99
    )
    await record_rescue_report(repo, off, again, 7, answered, {})
    assert len(await repo.list_tasks(task_types=[TaskType.SCRAPE])) == 1


@pytest.mark.parametrize(
    ("site", "costar_only", "wanted", "narrow", "never"),
    [
        ("surugaya", True, ("actors",), True, True),
        ("avbase", True, ("actors",), True, False),  # 给得出完整演员表: 还会问
        ("surugaya", False, ("actors",), True, False),  # 不只因共演缺口
        ("surugaya", True, (NAMED_ASK,), True, False),  # 点名问的
        ("javlibrary", True, ("actors",), True, False),  # 按需站
        ("surugaya", True, ("actors",), False, False),  # 收窄关掉: 照旧会问
        ("wayback_dmm", True, ("actors",), False, True),  # 存档站与收窄无关
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_only_rows_the_rules_would_never_ask_again_are_closed(
    repo: Repository, site: str, costar_only: bool, wanted: tuple[str, ...], narrow: bool, never: bool
) -> None:
    movie = await _movie(repo)
    outcome = RescueOutcome(site=site, status="failed", reason="network", wanted=wanted, costar_only=costar_only)
    await repo.record_rescue_outcomes(movie.id or 0, None, [outcome], fault_threshold=99)
    hot = _hot(costar_gap_narrow=narrow, site_config={"javlibrary": {"on_demand": True}})  # conftest 默认把按需关掉
    assert hot.scraping.site_config[SiteName.JAVLIBRARY].on_demand is True
    (row,) = await repo.unresolved_rescue_failures()
    assert is_never_asked(row, hot) is never
    assert await resolve_never_asked(repo, hot) == int(never)
    assert len(await repo.unresolved_rescue_failures()) == int(not never)
    if never:
        assert await list_site_gaps(repo, None, site, routes=_ROUTES, states=["failed"]) == []
        assert await repo.reopen_rescue_failures(NEVER_ASKED) == 1  # 结案原因记的是 never_asked


@pytest.mark.asyncio(loop_scope="function")
async def test_record_report_closes_never_asked_rows_of_that_film_only(repo: Repository) -> None:
    old = await _movie(repo, "ABP-001")
    new = await _movie(repo, "ABP-002")
    for movie in (old, new):
        await repo.record_rescue_outcomes(movie.id or 0, None, [_fail(costar_only=True)], fault_threshold=99)
    report = [
        {
            "site": "surugaya",
            "key": "surugaya",
            "status": "skipped",
            "reason": "costar_not_full_cast",
            "triggers": ["costar_gap"],
        }
    ]
    await record_rescue_report(repo, _hot(), new, 1, report, {"surugaya": {"actors"}})
    assert [r.metadata_id for r in await repo.unresolved_rescue_failures()] == [old.id]


@pytest.mark.asyncio(loop_scope="function")
async def test_a_site_that_just_failed_is_not_closed_as_never_asked(repo: Repository) -> None:
    movie = await _movie(repo, "ABP-001")
    report = [
        {"site": "surugaya", "key": "surugaya", "status": "failed", "reason": "timeout", "triggers": ["costar_gap"]}
    ]
    await record_rescue_report(repo, _hot(), movie, 1, report, {"surugaya": {"actors"}})
    (row,) = await repo.unresolved_rescue_failures()
    assert row.costar_only


@pytest.mark.asyncio(loop_scope="function")
async def test_films_with_an_approved_costar_keep_their_rows(repo: Repository) -> None:
    movie = await _movie(repo, "ABP-001")
    assert movie.id is not None
    entry = {"name": "甲", "status": "pending", "reason": "single_source", "sources": [], "groups": [], "written": {}}
    await repo.replace_costar_records(movie.id, [entry])
    (record,) = await repo.list_costar_records(movie.id)
    await repo.set_costar_decision(record.id or 0, CostarStatus.ADOPTED)
    for site in ("surugaya", "wayback_dmm"):
        await repo.record_rescue_outcomes(movie.id, None, [_fail(site, costar_only=True)], fault_threshold=99)
    assert await resolve_never_asked(repo, _hot()) == 0
    assert await resolve_never_asked(repo, _hot(costar_supplement=False)) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_recovery_skips_films_with_a_queued_task_for_the_same_site(repo: Repository) -> None:
    for number in ("ABP-001", "ABP-002", "ABP-003", "ABP-004"):
        movie = await _movie(repo, number)
        await repo.record_rescue_outcomes(movie.id or 0, None, [_fail(wanted=("actors",))], fault_threshold=99)
    # 在跑的同号任务 (恢复补抓就是在这样的任务里调用的) 不算, 排着补别的站的也不算
    await repo.create_task(TaskType.SCRAPE, {"number": "ABP-002", "only_sites": ["surugaya"]})
    running = await repo.claim_next_task()
    assert running is not None and running.status == TaskStatus.RUNNING
    await repo.create_task(TaskType.SCRAPE, {"number": "abp-001", "only_sites": ["surugaya"]})
    await repo.create_task(TaskType.SCRAPE, {"number": "ABP-003", "only_sites": ["hmv"]})
    await repo.create_task(TaskType.SCRAPE, {"number": "ABP-004"})  # 整片刮削也会问到这个站
    assert await schedule_recovered_retries(repo, _hot(), "surugaya") == 2
    retried = {r.metadata_id: r.retries for r in await repo.unresolved_rescue_failures("surugaya")}
    assert sorted(retried.values()) == [0, 0, 1, 1]


@pytest.mark.parametrize(("site", "closed"), [("surugaya", True), ("avwiki", False)])
@pytest.mark.asyncio(loop_scope="function")
async def test_a_narrow_skip_closes_the_row_even_with_an_approved_costar(
    repo: Repository, site: str, closed: bool
) -> None:
    movie = await _movie(repo, "ABP-001")
    assert movie.id is not None
    entry = {"name": "甲", "status": "pending", "reason": "single_source", "sources": [], "groups": [], "written": {}}
    await repo.replace_costar_records(movie.id, [entry])
    (record,) = await repo.list_costar_records(movie.id)
    await repo.set_costar_decision(record.id or 0, CostarStatus.ADOPTED)
    await repo.record_rescue_outcomes(movie.id, None, [_fail(site, costar_only=True)], fault_threshold=99)
    report = [
        {"site": site, "key": site, "status": "skipped", "reason": "costar_not_full_cast", "triggers": ["costar_gap"]}
    ]
    await record_rescue_report(repo, _hot(), movie, 1, report, {site: {"actors"}})
    assert len(await repo.unresolved_rescue_failures()) == int(not closed)
