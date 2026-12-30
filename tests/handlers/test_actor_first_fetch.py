"""从没取到过的站请求失败后也要重试: 记账、存量补记、整站不通时只探路."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.aggregate.models import FetchAttempt
from amane.aggregate.stale import DEFAULT_COOLDOWN
from amane.config import HotSettings
from amane.crawlers.actor import ActorMetadata
from amane.db.models import Task, TaskStatus, TaskType
from amane.enums import ActorGender, SiteName
from amane.handlers.actor_first_fetch import (
    note_first_fetches,
    note_past_first_fetch_failures,
    refund_unsent,
    requeue_unsent_failures,
)
from amane.handlers.actor_retry import (
    MAX_RETRIES,
    XSLIST_EMPTY_SEARCH_FIXED_AT,
    limit_probes,
    probe_only_sites,
    requeue_lost_requests,
    schedule_actor_retries,
)
from amane.handlers.actor_site_backfill import SITE_BACKFILL_PRIORITY
from amane.handlers.models import ActorScrapePayload
from amane.net.errors import FailureKind, FailureReason, RequestError, RequestFailure
from amane.observability.models import SiteOutcomeKind, SiteOutcomeRecord
from amane.observability.recorder import Recorder, _recorder_ctx
from amane.sources import runtime as sources_runtime
from amane.sources.actor_answers import encode_asked
from amane.sources.store import SourcesStore
from tests.handlers.test_actor_identity_recheck import _Crawler, _Factory, _hot, _run

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
SITE = "av_league"


async def _actor(repo: Repository, name: str, raw: dict[str, dict[str, object]] | None = None) -> int:
    await repo.upsert_metadata(number=f"FF-{name}", actors=[name])
    [actor] = await repo.get_actors_by_names([name])
    actor.raw = raw or {}
    saved = await repo.save_actor(actor)
    assert saved is not None and saved.id is not None
    return saved.id


async def _take_tasks(repo: Repository, *, only: int | None = None) -> list[dict[str, object]]:
    """取走排队中的演员刮削 (当作已跑完), 返回各自的参数. ``only``: 只取这位演员的."""
    async with repo._write_session() as session:
        rows = list((await session.exec(select(Task).where(col(Task.type) == TaskType.ACTOR_SCRAPE))).all())
        rows = [row for row in rows if only is None or row.payload["actor_id"] == only]
        payloads = [dict(row.payload) for row in rows]
        for row in rows:
            await session.delete(row)
        await session.commit()
    return payloads


def _outcome(reason: FailureReason | None) -> SiteOutcomeRecord:
    kind = SiteOutcomeKind.OK if reason is None else SiteOutcomeKind.FAILED
    return SiteOutcomeRecord(site=SITE, outcome=kind, reason=reason)


@pytest.mark.parametrize(
    ("raw", "reason", "noted"),
    [
        ({}, FailureReason.RATE_LIMITED, True),
        ({}, FailureReason.HTTP_ERROR, True),
        ({}, FailureReason.NOT_FOUND, False),
        ({}, FailureReason.NO_USABLE_METADATA, False),
        ({}, None, False),
        ({SITE: {"name": "甲"}}, FailureReason.RATE_LIMITED, False),  # 有旧快照: 失败标在快照上, 不另记
    ],
)
async def test_only_request_failures_without_a_snapshot_are_noted(
    repo: Repository, raw: dict[str, dict[str, object]], reason: FailureReason | None, noted: bool
) -> None:
    actor_id = await _actor(repo, "甲", raw)
    await note_first_fetches(repo, actor_id, raw, [_outcome(reason)])
    assert ((actor_id, SITE) in await repo.actor_site_retry_counts()) is noted


async def test_first_fetch_failure_is_retried_weekly_after_the_quick_ones(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲")
    await repo.note_actor_sites_never_fetched({(actor_id, SITE): NOW})
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW + DEFAULT_COOLDOWN / 2) == 0  # 刚失败过, 先等
    stamp = NOW + DEFAULT_COOLDOWN
    for _ in range(MAX_RETRIES):
        assert await schedule_actor_retries(repo, HotSettings(), now=stamp) == 1
        [payload] = await _take_tasks(repo)
        assert payload["only_sites"] == [SITE]
        await note_first_fetches(repo, actor_id, {}, [_outcome(FailureReason.RATE_LIMITED)])  # 又失败: 不把次数清回 0
        stamp += timedelta(hours=30)
    due = stamp - timedelta(hours=30) + timedelta(days=7)
    assert await schedule_actor_retries(repo, HotSettings(), now=due - timedelta(minutes=1)) == 0
    assert await schedule_actor_retries(repo, HotSettings(), now=due) == 1


@pytest.mark.parametrize(
    ("site", "outcome", "detail", "left"),
    [
        (SITE, SiteOutcomeKind.FAILED, "exits_cooling", 1),
        (SITE, SiteOutcomeKind.FAILED, "exits_down", 1),
        (SITE, SiteOutcomeKind.FAILED, "cooldown", 1),
        (SITE, SiteOutcomeKind.FAILED, "circuit_open", 1),
        (SITE, SiteOutcomeKind.FAILED, "proxy_down: curl: (7) Failed to connect", 1),
        (SITE, SiteOutcomeKind.FAILED, "curl error: curl: (7) Failed to connect", 2),
        (SITE, SiteOutcomeKind.FAILED, "challenge_page", 2),  # 真的请求了
        (SITE, SiteOutcomeKind.FAILED, None, 2),
        (SITE, SiteOutcomeKind.OK, "exits_cooling", 2),
        ("minnano", SiteOutcomeKind.FAILED, "exits_cooling", 2),  # 不是这次点名重试的站
    ],
)
async def test_only_retries_that_sent_a_request_count(
    repo: Repository, site: str, outcome: SiteOutcomeKind, detail: str | None, left: int
) -> None:
    actor_id = await _actor(repo, "甲")
    for name in (SITE, "minnano"):
        for _ in range(2):
            await repo.mark_actor_sites_retried([(actor_id, name)], now=NOW)
    record = SiteOutcomeRecord(site=site, outcome=outcome, reason=FailureReason.RATE_LIMITED, detail=detail)
    await refund_unsent(repo, actor_id, [SITE], [record])
    state = await repo.actor_site_retry_state()
    assert state[(actor_id, SITE)][0] == left
    assert state[(actor_id, "minnano")][0] == 2
    assert state[(actor_id, SITE)][1].replace(tzinfo=UTC) == NOW  # 上次排的时刻不动, 退避照旧


class _Blocked(_Crawler):
    """站点取不到: ``WebClient`` 抛出的失败原样冒上来."""

    def __init__(self, failure: RequestFailure) -> None:
        super().__init__(None)
        self._failure = failure

    async def fetch(self, name: str) -> ActorMetadata | None:
        raise RequestError("https://example.com/", self._failure)


@pytest.mark.parametrize(("message", "left"), [("exits_cooling", 0), ("HTTP 429", 1)])
async def test_scrape_refunds_a_retry_the_cooling_exits_stopped(
    repo: Repository, tmp_path: Path, message: str, left: int
) -> None:
    """出口全在冷却与站点真的答了 429, 状态码和原因都一样, 只有前者退回次数."""
    actor_id = await _actor(repo, "甲")
    await repo.update_actor(actor_id, gender=ActorGender.FEMALE)
    await repo.mark_actor_sites_retried([(actor_id, SITE)], now=NOW)
    failure = RequestFailure(
        kind=FailureKind.HTTP_STATUS, status=429, message=message, reason=FailureReason.RATE_LIMITED
    )
    token = _recorder_ctx.set(Recorder(tmp_path, 1))
    try:
        payload = ActorScrapePayload(actor_id=actor_id, only_sites=[SITE], no_organize=True)
        await _run(repo, _Factory({SITE: _Blocked(failure)}), _hot(SiteName.AV_LEAGUE), payload)
    finally:
        _recorder_ctx.reset(token)
    assert (await repo.actor_site_retry_counts())[(actor_id, SITE)] == left


async def test_refund_never_goes_below_zero_or_adds_a_row(repo: Repository) -> None:
    noted, unknown = await _actor(repo, "甲"), await _actor(repo, "乙")
    await repo.note_actor_sites_never_fetched({(noted, SITE): NOW})
    record = SiteOutcomeRecord(
        site=SITE, outcome=SiteOutcomeKind.FAILED, reason=FailureReason.RATE_LIMITED, detail="exits_cooling"
    )
    for actor_id in (noted, unknown):
        await refund_unsent(repo, actor_id, [SITE], [record])
    assert await repo.actor_site_retry_counts() == {(noted, SITE): 0}


async def test_definite_miss_or_snapshot_ends_the_retries(repo: Repository) -> None:
    missed, found = await _actor(repo, "甲"), await _actor(repo, "乙")
    await repo.note_actor_sites_never_fetched({(missed, SITE): NOW, (found, SITE): NOW})
    await note_first_fetches(repo, missed, {}, [_outcome(FailureReason.NOT_FOUND)])
    actor = await repo.get_actor(found)
    assert actor is not None
    actor.raw = {SITE: {"name": "乙"}}
    await repo.save_actor(actor)
    assert await schedule_actor_retries(repo, HotSettings(), now=NOW + timedelta(days=1)) == 0
    assert await repo.actor_site_retry_counts() == {}


async def test_disabled_site_keeps_its_note_but_is_not_requested(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲")
    await repo.note_actor_sites_never_fetched({(actor_id, SITE): NOW})
    sites = [s for s in HotSettings().actor_scraping.profile_sites if str(s) != SITE]
    without = HotSettings.model_validate({"actor_scraping": {"profile_sites": sites}})
    assert await schedule_actor_retries(repo, without, now=NOW + timedelta(days=1)) == 0
    assert (actor_id, SITE) in await repo.actor_site_retry_counts()


async def test_past_failures_are_noted_from_the_source_library(repo: Repository, tmp_path: Path) -> None:
    raw: dict[str, dict[str, object]] = {SITE: {"name": "丙"}}
    failed, missed, fetched = await _actor(repo, "甲"), await _actor(repo, "乙"), await _actor(repo, "丙", raw)
    store = SourcesStore(tmp_path / "sources.db")
    earlier = NOW - timedelta(days=1)
    for actor_id, outcomes in (
        (failed, [("miss", earlier), ("error", NOW)]),
        (missed, [("error", earlier), ("miss", NOW)]),  # 后来确定查无此人: 不再重试
        (fetched, [("error", NOW)]),
    ):
        await store.record_observations(
            subject_kind="actor",
            subject_key=str(actor_id),
            observations=[],
            attempts=[FetchAttempt(SITE, kind, at, reason="rate_limited") for kind, at in outcomes],
            actor_id=actor_id,
        )
    try:
        assert await note_past_first_fetch_failures(repo, store, [SITE]) == 1
        assert await note_past_first_fetch_failures(repo, store, [SITE]) == 0  # 记过的不重复计数
        assert await note_past_first_fetch_failures(repo, store, ["minnano"]) == 0
        assert await repo.actor_site_retry_counts() == {(failed, SITE): 0}
        assert await note_past_first_fetch_failures(repo, None, [SITE]) == 0
    finally:
        await store.close()


async def test_startup_check_does_not_create_the_source_library(repo: Repository, tmp_path: Path) -> None:
    path = tmp_path / "sources" / "sources.db"
    assert await note_past_first_fetch_failures(repo, SourcesStore(path), [SITE]) == 0
    assert not path.exists()


async def test_blocked_site_is_probed_by_one_actor_until_it_recovers(repo: Repository) -> None:
    ids = [await _actor(repo, name) for name in "甲乙丙丁"]
    await repo.note_actor_sites_never_fetched({(i, SITE): NOW for i in ids})
    last_round: dict[str, set[int]] = {}
    stamp = NOW + timedelta(hours=2)
    assert await schedule_actor_retries(repo, HotSettings(), now=stamp, last_round=last_round) == 4
    await _take_tasks(repo)
    for offset, expected in enumerate(ids[:2]):  # 四位都没取到: 之后每轮只探一位, 换着人探
        stamp += timedelta(hours=30)
        assert await schedule_actor_retries(repo, HotSettings(), now=stamp, last_round=last_round) == 1, offset
        [payload] = await _take_tasks(repo)
        assert payload["actor_id"] == expected
    await note_first_fetches(repo, ids[1], {}, [_outcome(FailureReason.NOT_FOUND)])  # 站点有了确定的答复: 已恢复
    stamp += timedelta(hours=30)
    assert await schedule_actor_retries(repo, HotSettings(), now=stamp, last_round=last_round) == 3


async def test_slow_round_is_not_taken_for_a_blocked_site(repo: Repository) -> None:
    """一位要查十几分钟, 比一轮长: 新排的都没跑完时, 按更早排过的演员后来有没有取到判断."""
    ids = [await _actor(repo, name) for name in "甲乙丙丁戊"]
    await repo.note_actor_sites_never_fetched({(i, SITE): NOW for i in ids})
    last_round: dict[str, set[int]] = {}
    stamp = NOW + timedelta(hours=2)
    for expected in ({ids[0]}, {ids[0], ids[1]}):
        assert await schedule_actor_retries(repo, HotSettings(), now=stamp, limit=1, last_round=last_round) == 1
        assert last_round == {SITE: expected}
        stamp += timedelta(minutes=10)
    assert len(await _take_tasks(repo, only=ids[0])) == 1
    await note_first_fetches(repo, ids[0], {}, [_outcome(FailureReason.NOT_FOUND)])
    assert await schedule_actor_retries(repo, HotSettings(), now=stamp, last_round=last_round) == 3
    assert last_round == {SITE: set(ids[1:])}


async def test_probe_waits_while_last_round_is_still_running() -> None:
    failing = {(1, SITE), (2, SITE)}
    assert probe_only_sites({SITE: {1, 2}}, failing, busy={1, 2}) == {SITE}
    assert probe_only_sites({SITE: {1, 3}}, failing, busy={1}) == set()  # 3 号跑完且取到
    assert probe_only_sites({}, failing, busy=set()) == set()
    due = {1: ["minnano", SITE], 2: [SITE]}
    assert limit_probes(due, {SITE, "wikidata"}, lambda i, _s: 2 - i) == {1: ["minnano"], 2: [SITE]}


async def _finished(repo: Repository, actor_id: int, detail: str | None, *, at: datetime = NOW) -> None:
    """一条做完的演员刮削记录: ``SITE`` 失败."""
    record = SiteOutcomeRecord(
        site=SITE, outcome=SiteOutcomeKind.FAILED, reason=FailureReason.CLOUDFLARE_CHALLENGE, detail=detail
    )
    async with repo._write_session() as session:
        session.add(
            Task(
                type=TaskType.ACTOR_SCRAPE,
                status=TaskStatus.DONE,
                payload={"actor_id": actor_id},
                result={"outcomes": [record.model_dump(mode="json")]},
                finished_at=at,
            )
        )
        await session.commit()


async def _waiting(repo: Repository) -> list[Task]:
    async with repo._session() as session:
        return list((await session.exec(select(Task).where(col(Task.status) == TaskStatus.QUEUED))).all())


async def test_unsent_failures_recorded_by_older_versions_are_requeued_once(repo: Repository) -> None:
    paused, sent, later_sent, fetched = [await _actor(repo, name) for name in "甲乙丙丁"]
    await _take_tasks(repo)  # 建演员时自动排的刮削
    await _finished(repo, paused, None, at=NOW - timedelta(days=1))
    await _finished(repo, paused, "browser_paused")
    await _finished(repo, sent, "challenge_page")
    await _finished(repo, later_sent, "browser_paused", at=NOW - timedelta(days=1))
    await _finished(repo, later_sent, None)  # 之后真的请求过: 照常按次数重试
    await _finished(repo, fetched, "browser_paused")
    actor = await repo.get_actor(fetched)
    assert actor is not None
    actor.raw = {SITE: {"name": "丁"}}
    await repo.save_actor(actor)
    ids = (paused, sent, later_sent, fetched)
    await repo.mark_actor_sites_retried([(i, SITE) for i in ids], now=NOW)

    assert await requeue_unsent_failures(repo, HotSettings()) == 1
    [task] = await _waiting(repo)
    assert task.payload["actor_id"] == paused and task.payload["only_sites"] == [SITE]
    assert task.payload["no_organize"] is True and task.priority == SITE_BACKFILL_PRIORITY
    assert set(await repo.actor_site_retry_counts()) == {(i, SITE) for i in (sent, later_sent, fetched)}

    await repo.mark_actor_sites_retried([(paused, SITE)], now=NOW)
    assert await requeue_unsent_failures(repo, HotSettings()) == 0  # 只做一次
    assert (paused, SITE) in await repo.actor_site_retry_counts()


async def test_unsent_attempts_in_the_source_library_are_not_noted(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "甲")
    await _take_tasks(repo)  # 建演员时自动排的刮削
    await _finished(repo, actor_id, "browser_paused")
    store = SourcesStore(tmp_path / "sources.db")
    await store.record_observations(
        subject_kind="actor",
        subject_key=str(actor_id),
        observations=[],
        attempts=[FetchAttempt(SITE, "error", NOW, reason="cloudflare_challenge")],
        actor_id=actor_id,
    )
    try:
        assert await note_past_first_fetch_failures(repo, store, [SITE]) == 0
        assert await repo.actor_site_retry_counts() == {}
    finally:
        await store.close()


async def test_requeue_skips_a_site_that_already_answered_no(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "甲")
    await _take_tasks(repo)
    await _finished(repo, actor_id, "browser_paused")
    await repo.note_actor_sites_never_fetched({(actor_id, SITE): NOW})
    store = SourcesStore(tmp_path / "sources.db")
    previous = sources_runtime.get_store()
    sources_runtime.set_store(store)
    try:
        note = encode_asked({"name:甲"})
        await store.record_observations(
            subject_kind="actor",
            subject_key=str(actor_id),
            observations=[],
            attempts=[FetchAttempt(SITE, "miss", datetime.now(UTC), reason="not_found", note=note)],
            actor_id=actor_id,
        )
        assert await requeue_unsent_failures(repo, HotSettings()) == 0
    finally:
        sources_runtime.set_store(previous)
        await store.close()
    assert await _waiting(repo) == []
    assert await repo.actor_site_retry_counts() == {}


async def test_a_paused_source_is_noted_without_using_a_retry(repo: Repository) -> None:
    actor_id = await _actor(repo, "甲")
    record = SiteOutcomeRecord(
        site=SITE, outcome=SiteOutcomeKind.FAILED, reason=FailureReason.CLOUDFLARE_CHALLENGE, detail="browser_paused"
    )
    await note_first_fetches(repo, actor_id, {}, [record])
    assert await repo.actor_site_retry_counts() == {(actor_id, SITE): 0}


async def test_full_scrape_of_a_new_actor_is_retried_after_the_source_pause(repo: Repository, tmp_path: Path) -> None:
    actor_id = await _actor(repo, "甲")
    await repo.update_actor(actor_id, gender=ActorGender.FEMALE)
    failure = RequestFailure(
        kind=FailureKind.UNEXPECTED, message="browser_paused", reason=FailureReason.CLOUDFLARE_CHALLENGE
    )
    token = _recorder_ctx.set(Recorder(tmp_path, 1))
    try:
        payload = ActorScrapePayload(actor_id=actor_id, no_organize=True)
        await _run(repo, _Factory({SITE: _Blocked(failure)}), _hot(SiteName.AV_LEAGUE), payload)
    finally:
        _recorder_ctx.reset(token)
    assert await repo.actor_site_retry_counts() == {(actor_id, SITE): 0}
    assert (
        await schedule_actor_retries(repo, HotSettings(), now=datetime.now(UTC) + DEFAULT_COOLDOWN) == 1
    )  # 暂停过后排上


async def test_lost_requests_are_requeued_once(repo: Repository) -> None:
    xslist = str(SiteName.XSLIST)
    paused, spent, recent = [await _actor(repo, name) for name in "甲乙丙"]
    await _take_tasks(repo)  # 建演员时自动排的刮削
    await _finished(repo, paused, "browser_paused")
    before = XSLIST_EMPTY_SEARCH_FIXED_AT - timedelta(hours=1)
    after = XSLIST_EMPTY_SEARCH_FIXED_AT + timedelta(hours=1)
    for actor_id, at in ((spent, before), (recent, after)):
        for _ in range(MAX_RETRIES):
            await repo.mark_actor_sites_retried([(actor_id, xslist)], now=at)
    hot = HotSettings.model_validate({"actor_scraping": {"profile_sites": [SITE, xslist]}})

    assert await requeue_lost_requests(repo, hot) == 2
    queued = {task.payload["actor_id"]: task.payload["only_sites"] for task in await _waiting(repo)}
    assert queued == {paused: [SITE], spent: [xslist]}
    assert await repo.actor_site_retry_counts() == {(recent, xslist): MAX_RETRIES}
    assert await requeue_lost_requests(repo, hot) == 0
