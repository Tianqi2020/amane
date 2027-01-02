"""(fork, Q627①) 影片身份待审: 用户处理过的行被程序改回待审时, 原结论留痕; 输入改回时恢复."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import (
    IdentityResolution,
    IdentityReview,
    IdentityReviewStatus,
    IdentityVerdict,
    MediaFile,
)
from amane.db.review_rejudge_models import ReviewRejudgeLog
from tests.db.test_identity_reviews import _hold, _seed

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _logs(repo: Repository) -> list[ReviewRejudgeLog]:
    async with repo._session() as session:
        stmt = select(ReviewRejudgeLog).where(col(ReviewRejudgeLog.row_table) == "identity_reviews")
        return list((await session.exec(stmt)).all())


async def _state(repo: Repository, review_id: int) -> tuple[IdentityReviewStatus, IdentityResolution | None]:
    row = await repo.get_identity_review(review_id)
    assert row is not None
    return row.status, row.resolution


_PENDING = (IdentityReviewStatus.PENDING, None)
_CONFIRMED = (IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)


async def _confirmed_nfo(repo: Repository) -> tuple[int, int, int]:
    media_id, meta_id = await _seed(repo)
    first = await _hold(repo, media_id, meta_id, IdentityVerdict.UNDECIDED)
    assert first.id is not None
    await repo.resolve_identity(first.id, IdentityResolution.CONFIRMED)
    return first.id, media_id, meta_id


async def test_q627_identity_reopened_decision_returns_when_inputs_change_back(repo: Repository) -> None:
    review_id, media_id, meta_id = await _confirmed_nfo(repo)

    await _hold(repo, media_id, meta_id, IdentityVerdict.NO)
    assert await _state(repo, review_id) == _PENDING
    [log] = await _logs(repo)
    assert (log.outcome, log.before["resolution"]) == ("reopen", IdentityResolution.CONFIRMED.value)

    await _hold(repo, media_id, meta_id, IdentityVerdict.UNDECIDED)
    assert await _state(repo, review_id) == _CONFIRMED


async def test_q627_identity_undoing_the_reopen_keeps_the_decision(repo: Repository) -> None:
    review_id, media_id, meta_id = await _confirmed_nfo(repo)
    await _hold(repo, media_id, meta_id, IdentityVerdict.NO)
    [log] = await _logs(repo)
    assert log.id is not None

    await repo.undo_rejudge_columns(log.id)
    await _hold(repo, media_id, meta_id, IdentityVerdict.NO)

    assert await _state(repo, review_id) == _CONFIRMED


async def _set_duration(repo: Repository, media_id: int, meta_id: int, seconds: float) -> None:
    async with repo._write_session() as session:
        media = await session.get(MediaFile, media_id)
        assert media is not None
        media.duration, media.metadata_id = seconds, meta_id
        session.add(media)
        await session.commit()


async def test_q627_identity_duration_decision_returns_with_the_old_duration(repo: Repository) -> None:
    media_id, meta_id = await _seed(repo)
    await repo.upsert_metadata("AIAV-001", runtime=120)
    sync = {"tolerance_percent": 10.0, "tolerance_minutes": 5.0}
    await _set_duration(repo, media_id, meta_id, 3600)
    await repo.sync_duration_review(meta_id, **sync)
    async with repo._session() as session:
        [review] = (await session.exec(select(IdentityReview))).all()
    assert review.id is not None
    await repo.resolve_identity(review.id, IdentityResolution.CONFIRMED)

    await _set_duration(repo, media_id, meta_id, 1800)
    await repo.sync_duration_review(meta_id, **sync)
    assert await _state(repo, review.id) == _PENDING

    await _set_duration(repo, media_id, meta_id, 3600)
    await repo.sync_duration_review(meta_id, **sync)
    assert await _state(repo, review.id) == _CONFIRMED
