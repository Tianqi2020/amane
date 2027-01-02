"""(fork) 审核接口: Q581 (站级说明行的身份待审)、Q176 (内容审核拦截的行不反复重裁) 的验收用例."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import IdentityVerdict, NfoReviewStatus
from amane.enums import BLOCKED_FAILURE_REASON, FAILURE_REASON_PREFIX, MetadataField
from tests.api.test_identity_reviews import NUMBER, _seed
from tests.api.test_nfo_reviews import _review

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_q581_list_without_status_filter_shows_a_rescue_unverified_row(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    review_id, media_id = await _seed(repo, auto_organize=False)
    review = await repo.get_identity_review(review_id)
    assert review is not None
    await repo.hold_identity(
        media_id,
        review.metadata_id,
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="",
        file_duration=None,
        difference_reasons=[],
        differences=[{"site": "wayback_dmm", "field": "rescue_unverified", "nfo": None, "online": NUMBER}],
    )
    for params in ({}, {"status": "pending"}):
        resp = await client.get("identity-reviews", params=params)
        assert resp.status_code == 200, resp.text
        assert resp.json()["items"][0]["differences"][0]["field"] == "rescue_unverified"


@pytest.mark.asyncio(loop_scope="function")
async def test_q176_two_batch_readjudications_never_resend_a_blocked_row(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    meta = await repo.upsert_metadata("BLOCK-176", title="t")
    assert meta.id is not None
    await repo.create_media_file(library_id=library.id, path="/x/BLOCK-176.mp4", metadata_id=meta.id)
    pending = NfoReviewStatus.PENDING
    await repo.replace_nfo_reviews(
        meta.id, [_review(MetadataField.TITLE, pending, reason=FAILURE_REASON_PREFIX + "超时")]
    )
    first = (await client.post("nfo-reviews/readjudicate", json={"dry_run": True})).json()
    assert first["numbers"] == ["BLOCK-176"]
    # 第一次重裁被内容审核拦下, 理由写回这一行
    await repo.replace_nfo_reviews(meta.id, [_review(MetadataField.TITLE, pending, reason=BLOCKED_FAILURE_REASON)])
    for _ in range(2):
        again = (await client.post("nfo-reviews/readjudicate", json={"dry_run": True})).json()
        assert again["numbers"] == []
