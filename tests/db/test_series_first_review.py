"""(fork, 12-21 补认第一部) 相似点只有 1 项的系列候选落成规则待审行 (复用旧 NFO 字段待审的 ``规则:`` 行), 人工选「网上」补认、选「NFO」不补认."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import (
    RULE_REASON_PREFIX,
    RULE_REVIEW_SERIES_FIRST,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
)
from amane.enums import MetadataField
from amane.handlers.legacy_nfo import chosen_value, metadata_update
from amane.handlers.review_retry import is_rule_review

if TYPE_CHECKING:
    from amane.db.repository import Repository


def _review() -> NfoFieldReview:
    return NfoFieldReview(
        metadata_id=0,
        field=MetadataField.SERIES,
        status=NfoReviewStatus.PENDING,
        nfo_value="",
        online_value="第一部系列",
        evidence={"javdb": "第一部系列", "相似点": "同片商 (对照官方同名系列的 ZZZ-002)"},
        reason=f"{RULE_REASON_PREFIX} {RULE_REVIEW_SERIES_FIRST}: 只有 1 项相似点",
    )


async def _setup(repo: Repository) -> tuple[int, int]:
    meta = await repo.upsert_metadata("SSIS-001", title="片名")
    assert meta.id is not None
    await repo.sync_rule_reviews(meta.id, [_review()], managed=[MetadataField.SERIES])
    rows, total = await repo.list_nfo_reviews(metadata_id=meta.id)
    assert total == 1 and is_rule_review(rows[0].review)
    assert rows[0].review.id is not None
    return meta.id, rows[0].review.id


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_online_adopts_the_series(repo: Repository) -> None:
    _, review_id = await _setup(repo)
    review = await repo.get_nfo_review(review_id)
    assert review is not None and review.nfo_value is not None and review.online_value is not None
    value = chosen_value(NfoReviewChoice.ONLINE, review.nfo_value, review.online_value)
    done = await repo.resolve_nfo_review(
        review_id, NfoReviewChoice.ONLINE, metadata_update(MetadataField.SERIES, value)
    )
    assert done is not None and done[0].series == "第一部系列"


@pytest.mark.asyncio(loop_scope="function")
async def test_choose_nfo_keeps_the_series_empty(repo: Repository) -> None:
    _, review_id = await _setup(repo)
    review = await repo.get_nfo_review(review_id)
    assert review is not None and review.nfo_value is not None and review.online_value is not None
    value = chosen_value(NfoReviewChoice.NFO, review.nfo_value, review.online_value)
    done = await repo.resolve_nfo_review(review_id, NfoReviewChoice.NFO, metadata_update(MetadataField.SERIES, value))
    assert done is not None and not done[0].series


@pytest.mark.asyncio(loop_scope="function")
async def test_the_review_goes_away_when_it_no_longer_applies(repo: Repository) -> None:
    meta_id, _ = await _setup(repo)
    await repo.sync_rule_reviews(meta_id, [], managed=[MetadataField.SERIES])
    _, total = await repo.list_nfo_reviews(metadata_id=meta_id)
    assert total == 0
