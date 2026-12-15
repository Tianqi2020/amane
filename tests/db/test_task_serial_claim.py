"""同一个库的刷新 (REFRESH) 不同时跑 (台账 Q195): 前一个在跑时后一个留在队列, 不挡别的库和别的任务."""

import pytest

from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _refresh(library_id: object, *, scrape: bool = False) -> dict[str, object]:
    return {"library_id": library_id, "path": "/lib", "scrape": ["metadata"] if scrape else []}


@pytest.mark.parametrize(
    ("second_library", "other_type_queued", "expect"),
    [
        pytest.param(4, False, None, id="same-library-waits"),
        pytest.param(5, False, "refresh", id="other-library-runs"),
        pytest.param(4, True, "scrape", id="other-type-not-blocked"),
    ],
)
async def test_same_library_refresh_waits(
    repo: Repository, second_library: int, other_type_queued: bool, expect: str | None
) -> None:
    first = await repo.create_task(TaskType.REFRESH, _refresh(4))
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == first.id
    second = await repo.create_task(TaskType.REFRESH, _refresh(second_library, scrape=True))
    if other_type_queued:
        await repo.create_task(TaskType.SCRAPE, {})
    nxt = await repo.claim_next_task()
    if expect is None:
        assert nxt is None
        row = await repo.get_task(second.id or 0)
        assert row is not None and row.status is TaskStatus.QUEUED
    else:
        assert nxt is not None and nxt.type.value == expect


async def test_queued_refresh_runs_after_first_finishes(repo: Repository) -> None:
    first = await repo.create_task(TaskType.REFRESH, _refresh(4))
    await repo.claim_next_task()
    second = await repo.create_task(TaskType.REFRESH, _refresh(4, scrape=True))
    assert await repo.claim_next_task() is None
    assert first.id is not None and await repo.complete_task(first.id)
    nxt = await repo.claim_next_task()
    assert nxt is not None and nxt.id == second.id
    # 两次刷新各跑各的: 后一个的选项原样保留.
    assert nxt.payload == _refresh(4, scrape=True)


async def test_excluded_refresh_type_skips_serial_check(repo: Repository) -> None:
    await repo.create_task(TaskType.REFRESH, _refresh(4))
    await repo.claim_next_task()
    await repo.create_task(TaskType.REFRESH, _refresh(4))
    assert await repo.claim_next_task(exclude_types=[TaskType.REFRESH]) is None
