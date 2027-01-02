"""(fork) 待审里「拆开」返回批次号, 按它能撤销."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import ActorFieldReviewStatus, TaskType
from amane.db.repos.actor_field_reviews import ActorCorrectionDraft
from amane.db.repos.actor_split import SplitPlan
from tests.db.test_actor_split import _seed

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _split(client: AsyncClient, repo: Repository) -> tuple[int, list[int], str]:
    actor_id, films = await _seed(repo)
    await repo.save_actor_split_review(actor_id, SplitPlan("review", "两个编号", evidence={}))
    (review,) = await repo.list_actor_field_reviews()
    split = await client.post(f"reviews/actor-field/{review.id}/split")
    assert split.status_code == 200, split.text
    return actor_id, films, split.json()["batch_id"]


async def _nfo_syncs(repo: Repository) -> list[tuple[list[tuple[str, str]], list[int]]]:
    tasks = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    return [
        ([(r["old"], r["new"]) for r in t.payload["renames"]], t.payload["metadata_ids"])
        for t in sorted(tasks, key=lambda t: t.id or 0)
    ]


@pytest.mark.parametrize("enabled", [True, False])
async def test_split_returns_the_batch_that_reverts_it(
    app: FastAPI, client: AsyncClient, repo: Repository, stop_worker: None, enabled: bool
) -> None:
    app.state.runtime.config.hot.facet_dedup.sync_nfo = enabled
    actor_id, films, batch = await _split(client, repo)
    assert batch.startswith(f"split-{actor_id}-")
    (review,) = await repo.list_actor_field_reviews()
    assert (review.status, review.resolution) == (ActorFieldReviewStatus.RESOLVED, "split")

    reverted = await client.post(f"actors/withdraw-batches/{batch}/revert")
    assert reverted.json()["reverted"] == 1
    (review,) = await repo.list_actor_field_reviews()  # Q592②B: 撤回以后回到待审
    assert (review.status, review.resolution, review.resolved_at) == (ActorFieldReviewStatus.PENDING, None, None)
    assert await repo.get_actor_aliases(actor_id) == ["甲野みみ", "こうのみみ"]
    split = ([("MIMI", "甲野みみ")], [films[2]])
    back = ([("甲野みみ", "MIMI")], [films[2]])
    assert await _nfo_syncs(repo) == ([split, back] if enabled else [])

    again = await client.post(f"actors/withdraw-batches/{batch}/revert")
    assert again.json()["reverted"] == 0
    assert len(await _nfo_syncs(repo)) == (2 if enabled else 0)


async def test_reverting_an_ordinary_batch_leaves_nfo_alone(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    actor_id, _ = await _seed(repo)
    await repo.apply_actor_corrections(
        "withdraw-1", [ActorCorrectionDraft("alias", actor_id, "こうのみみ", None, "r", {})], applied_by="test"
    )
    reverted = await client.post("actors/withdraw-batches/withdraw-1/revert")
    assert reverted.json()["reverted"] == 1
    assert await _nfo_syncs(repo) == []
