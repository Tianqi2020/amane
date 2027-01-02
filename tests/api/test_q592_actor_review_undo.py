"""(fork, Q592) 演员待审的每个处理入口: 操作 -> 撤销 -> 这次碰过的表都回到改前 (含审核项本身)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import text

from amane.db.models import ActorFieldReviewKind
from amane.db.repos.actor_field_reviews import ActorFieldReviewDraft, ActorIdentityDraft
from amane.db.repos.actor_split import SplitPlan
from tests.db.test_actor_split import _seed as seed_split
from tests.db.test_alias_scope import _seed as seed_alias

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_TABLES = (
    "SELECT id, status, resolution, resolved_at FROM actor_field_reviews ORDER BY id",
    "SELECT number, actors FROM metadata ORDER BY number",
    "SELECT metadata_id, actor_id, position FROM metadata_actors ORDER BY metadata_id, actor_id",
    "SELECT actor_id, site, status FROM actor_identity_records ORDER BY actor_id, site",
)


async def _snapshot(repo: Repository) -> list[list[tuple[Any, ...]]]:
    async with repo._session() as session:
        connection = await session.connection()
        return [[tuple(r) for r in await connection.execute(text(sql))] for sql in _TABLES]


async def _source_review(repo: Repository) -> None:
    await repo.upsert_metadata("BU-901", actors=["甲"])
    [actor] = await repo.get_actors_by_names(["甲"])
    assert actor.id is not None
    await repo.replace_actor_identity_records(
        actor.id, [ActorIdentityDraft("minnano", "none", "unverified", 0, 0, "没有作品证据", {}, None)]
    )
    await repo.replace_actor_field_reviews(
        actor.id,
        [
            ActorFieldReviewDraft(
                "source:minnano", ActorFieldReviewKind.UNVERIFIED, {"x": ["minnano"]}, None, "没有作品证据"
            )
        ],
    )


async def _alias_review(repo: Repository) -> None:
    actor_id, _ = await seed_alias(repo, (("AA-001", None), ("CC-001", None)))
    [plan] = await repo.plan_alias_reassign(actor_id)
    await repo.apply_alias_reassign(plan)


async def _split_review(repo: Repository) -> None:
    actor_id, _ = await seed_split(repo)
    await repo.save_actor_split_review(actor_id, SplitPlan("review", "两个编号", evidence={}))


@pytest.mark.parametrize(
    ("seed", "action"),
    [
        (_source_review, "resolve"),
        (_source_review, "adopt"),
        (_alias_review, "reject"),
        (_split_review, "split"),
    ],
    ids=["keep", "adopt", "reject", "split"],
)
async def test_q592_actor_review_action_then_undo_restores_every_table(
    client: AsyncClient, repo: Repository, stop_worker: None, seed: Any, action: str
) -> None:
    await seed(repo)
    [review] = await repo.list_actor_field_reviews()
    before = await _snapshot(repo)

    done = await client.post(f"reviews/actor-field/{review.id}/{action}")
    assert done.status_code == 200, done.text
    assert await _snapshot(repo) != before

    if batch := done.json().get("batch_id"):
        reverted = await client.post(f"actors/withdraw-batches/{batch}/revert")
        assert reverted.json()["reverted"] == 1, reverted.text
    else:
        records, _ = await repo.list_undo_records(kind="review_actor")
        assert (await client.post(f"undo/{records[0].id}/restore")).status_code == 200

    assert await _snapshot(repo) == before
