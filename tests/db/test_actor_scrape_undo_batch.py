"""(fork) 演员刮削的撤销批次号: 并进已有任务时不能丢 (丢了合并加的别名撤不回)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType

if TYPE_CHECKING:
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _add(repo: Repository, **payload: object) -> None:
    await repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 7, **payload})


async def _batches(repo: Repository) -> list[tuple[str, str | None]]:
    tasks = await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    return [(t.status.name, t.payload.get("undo_batch")) for t in sorted(tasks, key=lambda t: t.id or 0)]


async def test_running_task_without_the_batch_gets_a_follower(repo: Repository) -> None:
    await _add(repo)
    assert await repo.claim_next_task() is not None
    await _add(repo, undo_batch="b1")
    assert await _batches(repo) == [("RUNNING", None), ("QUEUED", "b1")]


@pytest.mark.parametrize("queued", [{}, {"only_sites": ["minnano"]}, {"only_changed": True}])
async def test_queued_task_takes_the_batch(repo: Repository, queued: dict[str, object]) -> None:
    await _add(repo, **queued)
    await _add(repo, undo_batch="b1")
    assert await _batches(repo) == [("QUEUED", "b1")]


async def test_request_without_a_batch_keeps_the_queued_one(repo: Repository) -> None:
    await _add(repo, only_sites=["minnano"], undo_batch="b1")
    await _add(repo)
    assert await _batches(repo) == [("QUEUED", "b1")]


async def test_two_different_batches_stay_two_tasks(repo: Repository) -> None:
    await _add(repo, undo_batch="b1")
    await _add(repo, undo_batch="b2")
    assert await _batches(repo) == [("QUEUED", "b1"), ("QUEUED", "b2")]


async def test_queued_offline_recompute_records_too_and_undo_clears_it(repo: Repository) -> None:
    await _add(repo, offline=True)
    await _add(repo, only_sites=["minnano"])
    await _add(repo, undo_batch="b1")
    assert await _batches(repo) == [("QUEUED", "b1"), ("QUEUED", "b1")]
    await repo.clear_queued_undo_batch("b1")
    assert await _batches(repo) == [("QUEUED", None), ("QUEUED", None)]
