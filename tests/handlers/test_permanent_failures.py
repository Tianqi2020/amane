"""(fork) 固定失败: 重试也不会变好的兜底站失败不再自动重试, 补抓清单单列并写明原因; 暂时失败照旧自动重试并给出下次重试时间."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from amane import rescue_permanent
from amane.aggregate.rescue import RescueSiteReport, RescueStatus
from amane.config import HotSettings, ScrapingConfig
from amane.db.repos import RescueOutcome
from amane.handlers.rescue_backoff import schedule_backoff_retries
from amane.handlers.rescue_failures import schedule_recovered_retries
from amane.lineage.site_gaps import DEFAULT_RESCRAPE_STATES, list_site_gaps
from amane.rescue_permanent import PERMANENT_STATUS, permanent_failure_reason

if TYPE_CHECKING:
    from amane.db.repository import Repository

_T0 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
_ROUTES = {"censored": ["dmm"]}


def _hot(**kw: Any) -> HotSettings:
    return HotSettings(scraping=ScrapingConfig(**kw))


@pytest.fixture
def age_gate_permanent(monkeypatch: pytest.MonkeyPatch) -> None:
    """请求失败类固定失败的机制测试: 临时登记一个 (站, 原因); 目前真实配置里没有这类."""
    monkeypatch.setattr(rescue_permanent, "_PERMANENT_REASONS", frozenset({("hmv", "age_verification")}))


def test_only_known_unrecoverable_failures_are_permanent() -> None:
    assert permanent_failure_reason("wayback_official", "not_found", None) == "not_found"
    assert permanent_failure_reason("wayback_dmm", "not_found", None) == "not_found"
    # 暂时失败 / 别的站的同名原因 / 站里查无此片 (非存档站) 都不算
    for site, status, reason in (
        ("wayback_dmm", "failed", "rate_limited"),
        ("wayback_dmm", "failed", "network"),
        ("hmv", "failed", "cloudflare_challenge"),
        ("hmv", "failed", "age_verification"),  # 12-20 实测 hmv 的年龄门是误判; 真空壳页是站点故障, 不是单片固定失败
        ("minnano_film", "failed", "age_verification"),
        ("surugaya", "not_found", None),
        ("hmv", "timeout", "fetch_timeout"),
    ):
        assert permanent_failure_reason(site, status, reason) is None


def test_report_marks_permanent_failures_only(age_gate_permanent: None) -> None:
    permanent = RescueSiteReport("hmv", "hmv", RescueStatus.FAILED, "age_verification").to_dict()
    assert permanent["permanent"] is True
    assert "permanent" not in RescueSiteReport("hmv", "hmv", RescueStatus.FAILED, "network").to_dict()
    assert "permanent" not in RescueSiteReport("wayback_dmm", "wayback_dmm", RescueStatus.NOT_FOUND).to_dict()


@pytest.mark.asyncio(loop_scope="function")
async def test_permanent_failure_is_never_auto_retried_and_listed_with_reason(
    repo: Repository, age_gate_permanent: None
) -> None:
    movie = await repo.upsert_metadata(number="MUDR-039")
    assert movie.id is not None
    outcome = RescueOutcome(site="hmv", status="failed", reason="age_verification", wanted=("plot",))
    result = await repo.record_rescue_outcomes(movie.id, 1, [outcome], fault_threshold=2, now=_T0)
    assert result.faulty_sites == ()  # 一部片的固定失败只记这部片, 没到故障阈值
    (row,) = await repo.unresolved_rescue_failures("hmv")
    assert row.status == PERMANENT_STATUS and row.reason == "age_verification"

    later = _T0 + timedelta(days=3)
    assert await schedule_backoff_retries(repo, _hot(), now=later) == 0
    assert await schedule_recovered_retries(repo, _hot(), "hmv") == 0

    assert DEFAULT_RESCRAPE_STATES == ("failed", "circuit_skipped")  # 默认补抓不含固定失败
    assert await list_site_gaps(repo, None, "hmv", routes=_ROUTES, states=["failed"]) == []
    (gap,) = await list_site_gaps(repo, None, "hmv", routes=_ROUTES, states=["permanent"])
    assert (gap.number, gap.state, gap.reason, gap.next_retry_at) == ("MUDR-039", "permanent", "age_verification", None)


@pytest.mark.asyncio(loop_scope="function")
async def test_temporary_failure_shows_next_auto_retry_time(repo: Repository) -> None:
    movie = await repo.upsert_metadata(number="ABP-001")
    assert movie.id is not None
    outcome = RescueOutcome(site="wayback_dmm", status="failed", reason="rate_limited", wanted=("plot",))
    await repo.record_rescue_outcomes(movie.id, 1, [outcome], fault_threshold=99, now=_T0)
    (gap,) = await list_site_gaps(
        repo, None, "wayback_dmm", routes=_ROUTES, states=["failed"], auto_retry=True, retry_max=2
    )
    assert gap.state == "failed" and gap.next_retry_at == (_T0 + timedelta(hours=1)).isoformat()
    (off,) = await list_site_gaps(
        repo, None, "wayback_dmm", routes=_ROUTES, states=["failed"], auto_retry=False, retry_max=2
    )
    assert off.next_retry_at is None  # 关了自动补抓: 没有下次重试时间


@pytest.mark.asyncio(loop_scope="function")
async def test_archive_not_found_after_a_failure_becomes_permanent_and_a_later_answer_resolves_it(
    repo: Repository,
) -> None:
    movie = await repo.upsert_metadata(number="SSIS-801")
    assert movie.id is not None
    failed = RescueOutcome(site="wayback_official", status="failed", reason="rate_limited", wanted=("plot",))
    await repo.record_rescue_outcomes(movie.id, 1, [failed], fault_threshold=99, now=_T0)
    missing = RescueOutcome(site="wayback_official", status="not_found")
    await repo.record_rescue_outcomes(movie.id, 2, [missing], fault_threshold=99, now=_T0 + timedelta(hours=2))
    (row,) = await repo.unresolved_rescue_failures("wayback_official")
    assert (row.status, row.reason, row.task_id) == (PERMANENT_STATUS, "not_found", 2)
    assert await schedule_backoff_retries(repo, _hot(), now=_T0 + timedelta(days=5)) == 0

    accepted = RescueOutcome(site="wayback_official", status="accepted")
    await repo.record_rescue_outcomes(movie.id, 3, [accepted], fault_threshold=99, now=_T0 + timedelta(days=6))
    assert await repo.unresolved_rescue_failures("wayback_official") == []


@pytest.mark.asyncio(loop_scope="function")
async def test_not_found_without_an_earlier_failure_creates_no_row(repo: Repository) -> None:
    movie = await repo.upsert_metadata(number="ABP-002")
    assert movie.id is not None
    missing = RescueOutcome(site="wayback_dmm", status="not_found")
    await repo.record_rescue_outcomes(movie.id, 1, [missing], fault_threshold=99, now=_T0)
    assert await repo.unresolved_rescue_failures() == []


@pytest.mark.asyncio(loop_scope="function")
async def test_many_permanent_failures_at_once_become_a_site_fault_and_are_revived_after_recovery(
    repo: Repository, age_gate_permanent: None
) -> None:
    """固定失败照样计站点健康: 同一时段多部片同时出现、连续失败到阈值 -> 站点故障 (告警); 站点之后有答复 -> 这些行转回暂时失败随补抓重试."""
    ids = []
    for i in range(3):
        movie = await repo.upsert_metadata(number=f"MUDR-10{i}")
        assert movie.id is not None
        ids.append(movie.id)
    gate = RescueOutcome(site="hmv", status="failed", reason="age_verification", wanted=("plot",))
    results = [
        await repo.record_rescue_outcomes(movie_id, 1, [gate], fault_threshold=3, now=_T0 + timedelta(minutes=i))
        for i, movie_id in enumerate(ids)
    ]
    assert [r.faulty_sites for r in results] == [(), (), ("hmv",)]
    rows = await repo.unresolved_rescue_failures("hmv")
    assert {r.status for r in rows} == {PERMANENT_STATUS}  # 每部片仍是固定失败, 不自动重试
    assert await schedule_backoff_retries(repo, _hot(), now=_T0 + timedelta(days=3)) == 0

    answered = RescueOutcome(site="hmv", status="accepted", reason=None, wanted=())
    other = await repo.upsert_metadata(number="MUDR-200")
    assert other.id is not None
    recovered = await repo.record_rescue_outcomes(
        other.id, 2, [answered], fault_threshold=3, now=_T0 + timedelta(hours=2)
    )
    assert recovered.recovered_sites == ("hmv",)
    assert {r.status for r in await repo.unresolved_rescue_failures("hmv")} == {"failed"}  # 修好后能补
    assert all(r.retries == 0 for r in await repo.unresolved_rescue_failures("hmv"))


@pytest.mark.asyncio(loop_scope="function")
async def test_revival_only_covers_the_failing_streak_and_a_revived_row_that_fails_again_stays_permanent(
    repo: Repository, age_gate_permanent: None
) -> None:
    """复活只涉及这次连续失败的行 (更早固定下来的不动); 复活行补抓后再失败回到固定失败, 不计站点健康 (不来回进出故障)."""
    answered = RescueOutcome(site="hmv", status="accepted", reason=None, wanted=())
    gate = RescueOutcome(site="hmv", status="failed", reason="age_verification", wanted=("plot",))
    old = await repo.upsert_metadata(number="MUDR-300")
    assert old.id is not None
    await repo.record_rescue_outcomes(old.id, 1, [gate], fault_threshold=9, now=_T0)  # 单片自己的固定失败
    ok = await repo.upsert_metadata(number="MUDR-301")
    assert ok.id is not None
    await repo.record_rescue_outcomes(ok.id, 2, [answered], fault_threshold=9, now=_T0 + timedelta(hours=1))
    streak = []
    for i in range(2):
        movie = await repo.upsert_metadata(number=f"MUDR-31{i}")
        assert movie.id is not None
        streak.append(movie.id)
        await repo.record_rescue_outcomes(
            movie.id, 3, [gate], fault_threshold=2, now=_T0 + timedelta(hours=2, minutes=i)
        )
    heal = await repo.upsert_metadata(number="MUDR-320")
    assert heal.id is not None
    result = await repo.record_rescue_outcomes(heal.id, 4, [answered], fault_threshold=2, now=_T0 + timedelta(hours=5))
    assert result.recovered_sites == ("hmv",)
    by_id = {r.metadata_id: r for r in await repo.unresolved_rescue_failures("hmv")}
    assert by_id[old.id].status == PERMANENT_STATUS  # 故障之前就固定了: 不复活
    assert {by_id[i].status for i in streak} == {"failed"} and {by_id[i].source for i in streak} == {"revived"}

    # 复活行补抓又失败: 回到固定失败, 站点健康不再增加
    again = await repo.record_rescue_outcomes(streak[0], 5, [gate], fault_threshold=1, now=_T0 + timedelta(hours=6))
    assert again.faulty_sites == ()
    row = {r.metadata_id: r for r in await repo.unresolved_rescue_failures("hmv")}[streak[0]]
    assert row.status == PERMANENT_STATUS and row.source == "revived"


@pytest.mark.asyncio(loop_scope="function")
async def test_hmv_age_gate_is_a_temporary_site_failure_retried_by_backoff_and_by_recovery(repo: Repository) -> None:
    """hmv 的年龄空壳页是站点故障: 单片记暂时失败 (按退避重试), 连续多部到阈值转站点故障 (暂停补抓, 告警), 恢复后随恢复补抓重试."""
    ids = []
    for i in range(3):
        movie = await repo.upsert_metadata(number=f"MUDR-40{i}")
        assert movie.id is not None
        ids.append(movie.id)
    gate = RescueOutcome(site="hmv", status="failed", reason="age_verification", wanted=("plot",))
    results = [
        await repo.record_rescue_outcomes(movie_id, 1, [gate], fault_threshold=3, now=_T0 + timedelta(minutes=i))
        for i, movie_id in enumerate(ids)
    ]
    assert [r.faulty_sites for r in results] == [(), (), ("hmv",)]
    assert {r.status for r in await repo.unresolved_rescue_failures("hmv")} == {"failed"}
    assert await schedule_backoff_retries(repo, _hot(), now=_T0 + timedelta(days=3)) == 0  # 站点故障期间不排

    other = await repo.upsert_metadata(number="MUDR-410")
    assert other.id is not None
    answered = RescueOutcome(site="hmv", status="accepted", reason=None, wanted=())
    recovered = await repo.record_rescue_outcomes(
        other.id, 2, [answered], fault_threshold=3, now=_T0 + timedelta(hours=2)
    )
    assert recovered.recovered_sites == ("hmv",)
    assert await schedule_recovered_retries(repo, _hot(), "hmv") == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_sold_out_answer_resolves_an_earlier_age_gate_failure(repo: Repository) -> None:
    """下架页认成「该站没有」(not_found) 是答复: 之前误记的年龄门失败行因此结案, 不留固定失败."""
    movie = await repo.upsert_metadata(number="MUDR-038")
    assert movie.id is not None
    gate = RescueOutcome(site="hmv", status="failed", reason="age_verification", wanted=("plot",))
    await repo.record_rescue_outcomes(movie.id, 1, [gate], fault_threshold=9, now=_T0)
    missing = RescueOutcome(site="hmv", status="not_found")
    await repo.record_rescue_outcomes(movie.id, 2, [missing], fault_threshold=9, now=_T0 + timedelta(hours=1))
    assert await repo.unresolved_rescue_failures("hmv") == []
