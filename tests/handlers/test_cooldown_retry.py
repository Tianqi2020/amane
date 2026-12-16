"""额度冷却结束后自动重裁因额度失败的旧 NFO 审核条目: 只挑额度失败的、不排整理、节流与每轮上限、重启后接得上."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.db.models import (
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
)
from amane.enums import FAILURE_REASON_PREFIX, QUOTA_FAILURE_REASONS, MetadataField
from amane.handlers.cooldown_retry import CooldownRetryScheduler
from amane.handlers.review_retry import ReviewRetryService
from amane.llm.adjudicator import Choice, Ruling
from tests.api.test_nfo_review_retry import FakeAdjudicator

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio

F = MetadataField
COOLING, EXHAUSTED = QUOTA_FAILURE_REASONS
OTHER = FAILURE_REASON_PREFIX + "找不到 claude"


async def _title_row(
    repo: Repository, number: str, reason: str, *, confidence: float | None = None, auto_organize: bool = False
) -> int:
    meta = await repo.upsert_metadata(number, title="中文标题", runtime=120, field_sources={"title": "local_nfo"})
    assert meta.id is not None
    await repo.replace_nfo_reviews(
        meta.id,
        [
            NfoFieldReview(
                metadata_id=0,
                field=F.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="中文标题",
                online_value="日本語",
                evidence={"dmm": "日本語"},
                reason=reason,
                confidence=confidence,
            )
        ],
    )
    if auto_organize:
        library = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}", auto_organize=True)
        assert library.id is not None
        await repo.create_media_file(library_id=library.id, path=f"/lib-{number}/{number}.mp4", metadata_id=meta.id)
    rows, _ = await repo.list_nfo_reviews(metadata_id=meta.id, limit=5)
    [row] = rows
    assert row.review.id is not None
    return row.review.id


async def _identity_row(repo: Repository, number: str, reason: str, verdict: IdentityVerdict) -> int:
    meta = await repo.upsert_metadata(number, runtime=120)
    library = await repo.create_library(name=f"id-{number}", path=f"/id-{number}")
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library.id, path=f"/id-{number}/{number}.mp4", metadata_id=meta.id)
    assert media.id is not None
    async with repo._write_session() as session:
        row = IdentityReview(
            media_file_id=media.id,
            kind=IdentityReviewKind.NFO,
            metadata_id=meta.id,
            verdict=verdict,
            status=IdentityReviewStatus.PENDING,
            reason=reason,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        assert row.id is not None
        return row.id


async def test_only_quota_failures_are_picked(repo: Repository) -> None:
    cooling = await _title_row(repo, "Q-1", COOLING)
    exhausted = await _title_row(repo, "Q-2", EXHAUSTED)
    await _title_row(repo, "Q-3", OTHER)  # 其它失败原因: 重问不会有变化
    await _title_row(repo, "Q-4", "")  # 裁决器缺失
    await _title_row(repo, "Q-5", "模型自己写的理由", confidence=0.3)
    await _title_row(repo, "Q-6", COOLING, confidence=0.4)  # 已有把握度 = 模型答过
    ident = await _identity_row(repo, "Q-7", EXHAUSTED, IdentityVerdict.UNAVAILABLE)
    await _identity_row(repo, "Q-8", OTHER, IdentityVerdict.UNAVAILABLE)
    await _identity_row(repo, "Q-9", COOLING, IdentityVerdict.UNDECIDED)

    fields, identities = await repo.list_quota_failed_reviews()

    assert fields == [cooling, exhausted]
    assert identities == [ident]


def _service(repo: Repository, fake: FakeAdjudicator) -> ReviewRetryService:
    return ReviewRetryService(repo, lambda: fake, lambda: 0.5)


async def test_automatic_retry_settles_without_queueing_organize(repo: Repository) -> None:
    row_id = await _title_row(repo, "A-1", COOLING, auto_organize=True)
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站一致")})

    submission = await _service(repo, fake).submit(field_review_ids=[row_id], automatic=True)

    row = await repo.get_nfo_review(row_id)
    assert row is not None and row.status is NfoReviewStatus.LLM and row.choice is NfoReviewChoice.ONLINE
    assert row.reason == "多站一致"  # 旧失败理由被覆盖
    assert submission.organize_task_ids == []  # 库开着自动整理, 自动重裁也不排整理
    assert await repo.list_quota_failed_reviews() == ([], [])


async def test_manual_retry_still_queues_organize(repo: Repository) -> None:
    row_id = await _title_row(repo, "A-2", COOLING, auto_organize=True)
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="多站一致")})

    submission = await _service(repo, fake).submit(field_review_ids=[row_id])

    assert len(submission.organize_task_ids) == 1


async def test_still_failing_field_gets_the_new_failure_reason(repo: Repository) -> None:
    row_id = await _title_row(repo, "A-3", COOLING)
    fake = FakeAdjudicator()
    fake.fail = True  # 请求失败 (try_adjudicate 返回 None)

    await _service(repo, fake).submit(field_review_ids=[row_id], automatic=True)

    row = await repo.get_nfo_review(row_id)
    assert row is not None and row.status is NfoReviewStatus.PENDING
    assert row.reason.startswith(FAILURE_REASON_PREFIX)
    assert row.reason != COOLING  # 换成这次的失败理由
    # 手动重试的老行为不变: 请求失败不动记录.
    manual_id = await _title_row(repo, "A-4", COOLING)
    await _service(repo, fake).submit(field_review_ids=[manual_id])
    manual = await repo.get_nfo_review(manual_id)
    assert manual is not None and manual.reason == COOLING


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Cooldown:
    def __init__(self) -> None:
        self.until: datetime | None = None

    def __call__(self) -> datetime | None:
        return self.until


def _scheduler(
    repo: Repository,
    fake: FakeAdjudicator,
    cooldown: _Cooldown,
    clock: _Clock,
    *,
    batch_limit: int = 50,
    ready: bool = True,
) -> CooldownRetryScheduler:
    service = _service(repo, fake)
    return CooldownRetryScheduler(
        repo, lambda: service, cooldown, lambda: ready, min_interval=60.0, batch_limit=batch_limit, clock=clock
    )


async def test_startup_check_retries_once_then_goes_quiet(repo: Repository) -> None:
    row_id = await _title_row(repo, "S-1", COOLING)
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    scheduler = _scheduler(repo, fake, _Cooldown(), _Clock())

    first = await scheduler.tick()  # 启动后的第一次检查 (没有冷却)
    assert first is not None and first.submitted_fields == 1
    row = await repo.get_nfo_review(row_id)
    assert row is not None and row.status is NfoReviewStatus.LLM
    assert await scheduler.tick() is None  # 没有冷却、也没有余下的: 不再查
    assert len(fake.calls) == 1


async def test_waits_for_the_cooldown_to_end_then_checks_again(repo: Repository) -> None:
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    cooldown, clock = _Cooldown(), _Clock()
    scheduler = _scheduler(repo, fake, cooldown, clock)
    assert await scheduler.tick() is None  # 启动检查: 没有条目

    cooldown.until = datetime.now().astimezone() + timedelta(minutes=30)
    row_id = await _title_row(repo, "S-2", COOLING)  # 冷却期间失败的条目
    assert await scheduler.tick() is None  # 冷却中: 不动
    assert fake.calls == []

    cooldown.until = None  # 冷却结束
    clock.now += 600
    result = await scheduler.tick()
    assert result is not None and result.submitted_fields == 1
    row = await repo.get_nfo_review(row_id)
    assert row is not None and row.status is NfoReviewStatus.LLM


async def test_throttle_and_batch_limit(repo: Repository) -> None:
    ids = [await _title_row(repo, f"B-{i}", COOLING) for i in range(3)]
    fake = FakeAdjudicator({F.TITLE: Ruling(choice=Choice.ONLINE, confidence=0.9, reason="ok")})
    clock = _Clock()
    scheduler = _scheduler(repo, fake, _Cooldown(), clock, batch_limit=2)

    first = await scheduler.tick()
    assert first is not None and first.submitted_fields == 2 and first.remaining == 1
    assert await scheduler.tick() is None  # 两轮之间至少隔 min_interval
    await scheduler._get_service().wait_idle()  # 上一批在后台跑完前不叠加, 这里等它跑完
    clock.now += 61
    second = await scheduler.tick()
    assert second is not None and second.submitted_fields == 1 and second.remaining == 0
    for row_id in ids:
        row = await repo.get_nfo_review(row_id)
        assert row is not None and row.status is NfoReviewStatus.LLM


async def test_tried_rows_are_not_resubmitted_within_a_round(repo: Repository) -> None:
    await _title_row(repo, "T-1", COOLING)
    await _title_row(repo, "T-2", COOLING)
    fake = FakeAdjudicator()
    fake.fail = True  # 重问仍失败 (理由换了, 但不是模型答的)
    clock = _Clock()
    scheduler = _scheduler(repo, fake, _Cooldown(), clock, batch_limit=1)

    assert (first := await scheduler.tick()) is not None and first.remaining == 1
    clock.now += 61
    assert (second := await scheduler.tick()) is not None and second.remaining == 0
    clock.now += 61
    assert await scheduler.tick() is None
    assert len(fake.calls) == 2  # 每条只问一次


async def test_no_adjudicator_means_no_attempt(repo: Repository) -> None:
    await _title_row(repo, "N-1", COOLING)
    fake = FakeAdjudicator()
    scheduler = _scheduler(repo, fake, _Cooldown(), _Clock(), ready=False)

    assert await scheduler.tick() is None
    assert fake.calls == []
