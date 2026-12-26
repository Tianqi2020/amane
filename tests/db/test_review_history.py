"""(fork) 审核记录不物理删除: 重算换掉或撤掉的行留作历史."""

import pytest

from amane.db.models import (
    ActorFieldReviewKind,
    ActorFieldReviewStatus,
    MetadataField,
    NfoFieldReview,
    NfoReviewStatus,
)
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


def _draft(value: str, field: MetadataField = MetadataField.STUDIO) -> NfoFieldReview:
    return NfoFieldReview(
        metadata_id=0, field=field, status=NfoReviewStatus.LLM, nfo_value=value, online_value="B", reason="理由"
    )


async def _history(repo: Repository) -> list[NfoFieldReview]:
    rows, _ = await repo.list_nfo_reviews(status=NfoReviewStatus.SUPERSEDED)
    return [row.review for row in rows]


async def test_nfo_rows_are_kept_as_history(repo: Repository) -> None:
    meta_id = (await repo.upsert_metadata(number="ABC-001", title="t")).id
    assert meta_id is not None
    await repo.replace_nfo_reviews(meta_id, [_draft("A")])
    await repo.replace_nfo_reviews(meta_id, [_draft("A")])
    assert await _history(repo) == []  # 内容没变不产生历史

    await repo.replace_nfo_reviews(meta_id, [_draft("C")])
    await repo.replace_nfo_reviews(meta_id, [])
    reasons = sorted(row.reason[:6] for row in await _history(repo))
    assert reasons == sorted(["被新一条替代", "重算后不再有"])
    assert await repo.list_nfo_reviews(metadata_id=meta_id) == ([], 0)

    await repo.replace_nfo_reviews(meta_id, [_draft("D")])  # 历史行不占唯一位
    await repo.clear_stale_field_reviews([meta_id])
    assert len(await _history(repo)) == 3


async def test_dropped_costar_row_is_withdrawn_not_deleted(repo: Repository) -> None:
    meta_id = (await repo.upsert_metadata(number="ABC-002", title="t")).id
    assert meta_id is not None
    entry = {"name": "甲", "status": "pending", "reason": "single_source", "sources": ["a"], "written": {}}
    await repo.replace_costar_records(meta_id, [entry])
    await repo.replace_costar_records(meta_id, [])
    [row] = await repo.list_costar_records(meta_id)
    assert (row.status.value, row.reason) == ("withdrawn", "no_longer_conflict")
    await repo.replace_costar_records(meta_id, [entry])  # 又出现: 重新待审
    [row] = await repo.list_costar_records(meta_id)
    assert (row.status.value, row.reason) == ("pending", "single_source")


async def test_dropped_actor_field_row_is_closed_not_deleted(repo: Repository) -> None:
    await repo.upsert_metadata(number="ABC-003", actors=["花子"])
    actor_id = (await repo.actor_ids_by_name(["花子"]))["花子"]
    draft = ActorFieldReviewDraft(
        kind=ActorFieldReviewKind.CONFLICT,
        field="birthday",
        candidates={"2000-01-01": ["a"], "2001-01-01": ["b"]},
        kept_value=None,
        reason="r",
    )
    await repo.replace_actor_field_reviews(actor_id, [draft])
    await repo.replace_actor_field_reviews(actor_id, [])
    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.RESOLVED, "auto_no_conflict")
    assert await repo.replace_actor_field_reviews(actor_id, [draft]) == 1  # 又出现: 重开
    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert (row.status, row.resolution) == (ActorFieldReviewStatus.PENDING, None)
