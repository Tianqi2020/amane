"""额度冷却结束后自动重试因额度失败的审核条目: 只挑额度失败的、不排整理、节流与每轮上限、重启后接得上.

(fork, 2026-12-19) 旧 NFO 字段待审的重试 = 提交一次不联网的缓存重刮 (不再问大模型), 所以这里看提交的任务, 不看条目状态."""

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
    NfoReviewStatus,
)
from amane.enums import FAILURE_REASON_PREFIX, QUOTA_FAILURE_REASONS, MetadataField
from amane.handlers.cooldown_retry import CooldownRetryScheduler
from amane.handlers.review_retry import ReviewRetryService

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


def _service(repo: Repository) -> ReviewRetryService:
    return ReviewRetryService(repo)


async def _scrape_tasks(repo: Repository) -> list:
    from amane.db.models import TaskType

    return await repo.list_tasks(task_types=[TaskType.SCRAPE])


async def test_automatic_retry_rescrapes_without_queueing_organize(repo: Repository) -> None:
    row_id = await _title_row(repo, "A-1", COOLING, auto_organize=True)

    submission = await _service(repo).submit(field_review_ids=[row_id], automatic=True)

    assert submission.organize_task_ids == []  # 库开着自动整理, 自动重试也不排整理
    [task] = await _scrape_tasks(repo)
    assert task.payload["no_organize"] is True and not task.payload.get("legacy_nfo")


async def test_manual_retry_rescrape_is_not_marked_no_organize(repo: Repository) -> None:
    row_id = await _title_row(repo, "A-2", COOLING, auto_organize=True)

    await _service(repo).submit(field_review_ids=[row_id])

    [task] = await _scrape_tasks(repo)
    assert not task.payload.get("no_organize")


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
    cooldown: _Cooldown,
    clock: _Clock,
    *,
    batch_limit: int = 50,
    ready: bool = True,
) -> CooldownRetryScheduler:
    service = _service(repo)
    return CooldownRetryScheduler(
        repo, lambda: service, cooldown, lambda: ready, min_interval=60.0, batch_limit=batch_limit, clock=clock
    )


async def test_startup_check_retries_once_then_goes_quiet(repo: Repository) -> None:
    await _title_row(repo, "S-1", COOLING)
    scheduler = _scheduler(repo, _Cooldown(), _Clock())

    first = await scheduler.tick()  # 启动后的第一次检查 (没有冷却)
    assert first is not None and first.submitted_fields == 1
    assert len(await _scrape_tasks(repo)) == 1
    assert await scheduler.tick() is None  # 没有冷却、也没有余下的: 不再查


async def test_waits_for_the_cooldown_to_end_then_checks_again(repo: Repository) -> None:
    cooldown, clock = _Cooldown(), _Clock()
    scheduler = _scheduler(repo, cooldown, clock)
    assert await scheduler.tick() is None  # 启动检查: 没有条目

    cooldown.until = datetime.now().astimezone() + timedelta(minutes=30)
    await _title_row(repo, "S-2", COOLING)  # 冷却期间失败的条目
    assert await scheduler.tick() is None  # 冷却中: 不动
    assert await _scrape_tasks(repo) == []

    cooldown.until = None  # 冷却结束
    clock.now += 600
    result = await scheduler.tick()
    assert result is not None and result.submitted_fields == 1


async def test_throttle_and_batch_limit(repo: Repository) -> None:
    for i in range(3):
        await _title_row(repo, f"B-{i}", COOLING)
    clock = _Clock()
    scheduler = _scheduler(repo, _Cooldown(), clock, batch_limit=2)

    first = await scheduler.tick()
    assert first is not None and first.submitted_fields == 2 and first.remaining == 1
    assert await scheduler.tick() is None  # 两轮之间至少隔 min_interval
    await scheduler._get_service().wait_idle()  # 上一批在后台跑完前不叠加, 这里等它跑完
    clock.now += 61
    second = await scheduler.tick()
    assert second is not None and second.submitted_fields == 1 and second.remaining == 0


async def test_tried_rows_are_not_resubmitted_within_a_round(repo: Repository) -> None:
    await _title_row(repo, "T-1", COOLING)
    await _title_row(repo, "T-2", COOLING)
    clock = _Clock()
    scheduler = _scheduler(repo, _Cooldown(), clock, batch_limit=1)

    assert (first := await scheduler.tick()) is not None and first.remaining == 1
    clock.now += 61
    assert (second := await scheduler.tick()) is not None and second.remaining == 0
    clock.now += 61
    assert await scheduler.tick() is None
    assert len(await _scrape_tasks(repo)) == 2  # 每条只提交一次


async def test_no_adjudicator_means_no_attempt(repo: Repository) -> None:
    await _title_row(repo, "N-1", COOLING)
    scheduler = _scheduler(repo, _Cooldown(), _Clock(), ready=False)

    assert await scheduler.tick() is None
    assert await _scrape_tasks(repo) == []


# --- 审核修补第 1 轮 ---


async def _held_identity(
    repo: Repository,
    number: str,
    reason: str,
    differences: list[dict[str, object]],
    *,
    auto_organize: bool = True,
) -> tuple[int, int, int]:
    meta = await repo.upsert_metadata(number, title=number)
    library = await repo.create_library(name=f"hl-{number}", path=f"/hl-{number}", auto_organize=auto_organize)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library_id=library.id, path=f"/hl-{number}/{number}.mp4", metadata_id=meta.id)
    assert media.id is not None
    held = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.UNAVAILABLE,
        confidence=None,
        reason=reason,
        file_duration=7200.0,
        difference_reasons=["file_runtime"],
        differences=differences,
    )
    assert held.id is not None
    return meta.id, media.id, held.id


async def _assert_no_organize_even_after_rescrape(
    repo: Repository, resource_store: object, submission: object, media_id: int
) -> None:
    from amane.db.models import TaskType
    from amane.handlers.models import ScrapePayload
    from tests.handlers.test_legacy_nfo_import import _handler

    task_ids = submission.rescrape_task_ids  # type: ignore[attr-defined]
    assert len(task_ids) == 1
    task = await repo.get_task(task_ids[0])
    assert task is not None and task.payload["no_organize"] is True
    payload = ScrapePayload.model_validate(task.payload)
    media = await repo.get_media_file(media_id)
    followups = await _handler(repo, resource_store, object(), None)._auto_organize_followups(payload, media)  # type: ignore[arg-type]
    assert followups == []  # 刮完也不链整理
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []


async def test_automatic_identity_rescrape_never_chains_organize(repo: Repository, resource_store: object) -> None:
    from amane.db.models import TaskType

    # 摘要不足: 重建不了问题, 退回带旧 NFO 的重刮.
    old = [{"field": "runtime", "nfo": 120, "online": 90}]
    _, media_id, review_id = await _held_identity(repo, "R-1", COOLING, old)
    service = _service(repo)
    submission = await service.submit(identity_review_ids=[review_id], automatic=True)
    await _assert_no_organize_even_after_rescrape(repo, resource_store, submission, media_id)

    # 手动重试: 维持原样 (重刮不带 no_organize).
    _, _, manual_id = await _held_identity(repo, "R-2", COOLING, old)
    manual = await service.submit(identity_review_ids=[manual_id])
    [tid] = manual.rescrape_task_ids
    task = await repo.get_task(tid)
    assert task is not None and task.type is TaskType.SCRAPE and not task.payload.get("no_organize")


async def _true(*args: object, **kwargs: object) -> bool:
    return True


async def test_quota_reasons_with_suffix_are_picked(repo: Repository) -> None:
    field_id = await _title_row(repo, "X-1", COOLING + " [采纳过的 男優 有男性证据, 不补入]")
    _, _, ident = await _held_identity(repo, "X-2", EXHAUSTED + "\n另一段说明", [], auto_organize=False)
    await _title_row(repo, "X-3", "裁决请求失败：额度没了之类的别的话")

    fields, identities = await repo.list_quota_failed_reviews()

    assert fields == [field_id] and identities == [ident]


async def test_paused_worker_skips_the_round(repo: Repository) -> None:
    await _title_row(repo, "P-1", COOLING)
    service = _service(repo)
    paused = [True]
    scheduler = CooldownRetryScheduler(
        repo, lambda: service, _Cooldown(), lambda: True, lambda: paused[0], min_interval=60.0, clock=_Clock()
    )

    assert await scheduler.tick() is None and await _scrape_tasks(repo) == []
    paused[0] = False  # 恢复后接着查 (保持待查)
    result = await scheduler.tick()
    assert result is not None and result.submitted_fields == 1
