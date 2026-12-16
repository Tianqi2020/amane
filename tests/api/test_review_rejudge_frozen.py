"""重审冻结预估范围 (``reviews.rejudge_frozen_scope``): 预估之后新出现的行不让整批作废, 变动的行只跳过它自己."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import ImageReviewKind, ImageReviewResolution, ImageReviewStatus
from amane.db.repos import ImageFinding
from amane.handlers import ReviewRejudgeHandler, ReviewRejudgePayload
from amane.reviews.rejudge.protocol import RejudgeKind

from .test_review_rejudge import _low_res_review

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _second_review(repo: Repository) -> int:
    meta = await repo.upsert_metadata("API-2", thumb_urls=["http://x/b.jpg"])
    assert meta.id is not None
    cand = {"url": "http://x/b.jpg", "site": "s", "role": "primary", "width": 800, "height": 500, "distance": 0}
    await repo.replace_image_reviews(
        meta.id,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "r", [cand])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    rows, _ = await repo.page_image_reviews(metadata_id=meta.id)
    assert rows[0].review.id is not None
    return rows[0].review.id


async def test_row_added_after_preview_does_not_void_frozen_run(
    app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    first = await _low_res_review(repo)
    body = (await client.post("reviews/image/rejudge", json={})).json()
    preview = body["preview"]
    assert preview["preview_id"] is not None
    late = await _second_review(repo)  # 预估之后批量刮削又排出一行

    done = await client.post(
        "reviews/image/rejudge",
        json={"dry_run": False, "confirm": True, "token": preview["token"], "preview_id": preview["preview_id"]},
    )
    assert done.status_code == 200

    result = await ReviewRejudgeHandler(repo, HotSettings()).handle(
        ReviewRejudgePayload(kind=RejudgeKind.IMAGE, preview_id=preview["preview_id"])
    )
    assert result.success and result.result is not None
    assert result.result.applied == {"withdraw": 1}
    assert not result.result.stale
    row_first = await repo.get_image_review(first)
    row_late = await repo.get_image_review(late)
    assert row_first is not None and row_first.status is not ImageReviewStatus.PENDING
    assert row_late is not None and row_late.status is ImageReviewStatus.PENDING  # 不在冻结范围里, 不动


async def test_row_changed_after_preview_is_skipped_alone(
    app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    first = await _low_res_review(repo)
    second = await _second_review(repo)
    preview = (await client.post("reviews/image/rejudge", json={})).json()["preview"]
    assert preview["total"] == 2
    await repo.settle_image_review(second, ImageReviewResolution.KEPT)  # 预估之后这一行被人结案

    result = await ReviewRejudgeHandler(repo, HotSettings()).handle(
        ReviewRejudgePayload(kind=RejudgeKind.IMAGE, preview_id=preview["preview_id"])
    )
    assert result.success and result.result is not None
    assert result.result.applied == {"withdraw": 1}
    assert result.result.skipped_ids == [second]
    row = await repo.get_image_review(first)
    assert row is not None and row.status is not ImageReviewStatus.PENDING


async def test_expired_or_unknown_preview_id_is_409(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    await _low_res_review(repo)
    res = await client.post(
        "reviews/image/rejudge", json={"dry_run": False, "confirm": True, "token": "x", "preview_id": 99999}
    )
    assert res.status_code == 409


async def test_switch_off_keeps_whole_batch_check(
    app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    app.state.runtime.config.hot.reviews.rejudge_frozen_scope = False
    await _low_res_review(repo)
    preview = (await client.post("reviews/image/rejudge", json={})).json()["preview"]
    assert preview["preview_id"] is None
