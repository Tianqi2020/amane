"""(fork) 名字使用时间重叠的演员: 提待审, 不随演员刮削结案, 不重叠了撤下."""

from __future__ import annotations

import pytest

from amane.db.models import ActorFieldReviewStatus
from amane.db.repos.actor_field_reviews import NAME_OVERLAP_FIELD, ActorIdentityDraft
from amane.db.repository import Repository
from amane.handlers.actor_name_overlap import record_name_overlap
from amane.handlers.rule_targets import actor_targets

OLD, NEW = "架空旧名", "架空新名"


async def _actor(repo: Repository, solo: dict[str, list[list[str]]]) -> int:
    created = await repo.get_actors_by_names([OLD])
    if created:
        actor = created[0]
    else:
        await repo.upsert_metadata("ZZZ-001", actors=[OLD])
        actor = (await repo.get_actors_by_names([OLD]))[0]
    actor.raw = {"avbase": {"name": OLD, "solo_credits": solo}, "minnano": {"name": OLD, "aliases": [NEW]}}
    await repo.save_actor(actor)
    assert actor.id is not None
    await repo.replace_actor_identity_records(
        actor.id, [ActorIdentityDraft(site, "films", "accepted", 1, 1, "", {}, None) for site in ("avbase", "minnano")]
    )
    return actor.id


@pytest.mark.asyncio
async def test_overlap_review_is_written_kept_and_closed(repo: Repository) -> None:
    both = {
        OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]],
        NEW: [["2024-05-01", "ZZA-002"], ["2024-06-01", "ZZA-004"]],
    }
    actor_id = await _actor(repo, both)

    await record_name_overlap(repo, actor_id, None)
    await repo.replace_actor_field_reviews(actor_id, [])

    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.field == NAME_OVERLAP_FIELD and row.status is ActorFieldReviewStatus.PENDING
    assert OLD in row.reason and NEW in row.reason and "ZZA-002" in row.reason

    await repo.resolve_actor_field_review(row.id or 0)
    await record_name_overlap(repo, actor_id, None)
    [row] = await repo.list_actor_field_reviews(actor_id=actor_id)
    assert row.status is ActorFieldReviewStatus.RESOLVED

    await _actor(repo, {OLD: [["2022-01-01", "ZZA-001"]], NEW: [["2024-05-01", "ZZA-002"]]})
    await record_name_overlap(repo, actor_id, None)
    assert not await repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING)


@pytest.mark.asyncio
async def test_an_overlap_made_by_one_lone_work_is_not_reviewed(repo: Repository) -> None:
    lone = {OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]], NEW: [["2024-05-01", "ZZA-002"]]}
    actor_id = await _actor(repo, lone)

    await record_name_overlap(repo, actor_id, None)

    assert not await repo.list_actor_field_reviews(actor_id=actor_id)


@pytest.mark.asyncio
async def test_rule_targets_read_the_sougouwiki_page(repo: Repository) -> None:
    both = {
        OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]],
        NEW: [["2024-05-01", "ZZA-002"], ["2024-06-01", "ZZA-004"]],
    }
    actor_id = await _actor(repo, both)
    actor = await repo.get_actor(actor_id)
    assert actor is not None
    actor.raw = {"avbase": {"name": OLD, "solo_credits": both}, "sougouwiki": {"name": OLD, "aliases": [NEW]}}
    await repo.save_actor(actor)
    await repo.replace_actor_identity_records(
        actor_id,
        [ActorIdentityDraft(site, "films", "accepted", 1, 1, "", {}, None) for site in ("avbase", "sougouwiki")],
    )

    assert await actor_targets(["actor-name-usage"], repo, [actor_id]) == [actor_id]
