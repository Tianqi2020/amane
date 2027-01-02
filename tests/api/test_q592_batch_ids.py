"""(fork, Q592 ⑤) 批量重刮的任务带同一个修改记录批次号."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _batches(repo: Repository, task_ids: list[int]) -> set[str | None]:
    out: set[str | None] = set()
    for task_id in task_ids:
        task = await repo.get_task(task_id)
        assert task is not None
        out.add(task.payload.get("undo_batch"))
    return out


async def _two_films(repo: Repository) -> list[int]:
    films = [await repo.upsert_metadata(number) for number in ("BA-001", "BA-002")]
    return [m.id for m in films if m.id is not None]


@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("metadata/batch/scrape", lambda ids: {"ids": ids}),
        ("lineage/rescrape", lambda ids: {"suspects": {"BA-001": ["javdb"], "BA-002": ["javdb"]}}),
    ],
)
async def test_batch_rescrape_tasks_share_one_batch(
    client: AsyncClient, repo: Repository, stop_worker: None, url: str, body
) -> None:
    ids = await _two_films(repo)

    resp = await client.post(url, json=body(ids))

    assert resp.status_code == 202, resp.text
    batches = await _batches(repo, resp.json()["task_ids"])
    assert len(batches) == 1 and None not in batches, batches
