"""(fork) 用户手动重刮并进等着自动重试的任务: 立刻能跑, 次数清零."""

import asyncio
import time

import pytest

from amane.db import Repository
from amane.db.models import TaskType
from amane.db.task_group_context import as_user_request, is_user_request
from amane.handlers.models import ActorScrapePayload, ScrapePayload


async def _waiting(repo: Repository, task_type: TaskType, payload: ScrapePayload | ActorScrapePayload) -> int:
    task = await repo.create_task(task_type, payload)
    assert task.id is not None
    claimed = await repo.claim_next_task()
    assert claimed is not None
    await repo.defer_task(task.id, count=4, not_before=time.time() + 3600, note="连不上, 约 60 分钟后自动再试")
    assert await repo.claim_next_task() is None
    return task.id


async def _assert_runs_now(repo: Repository, task_id: int) -> None:
    claimed = await repo.claim_next_task()
    assert claimed is not None and claimed.id == task_id
    assert "_transient" not in (claimed.result or {}) and claimed.error is None


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_scrape_runs_now(repo: Repository) -> None:
    payload = ScrapePayload(number="ABC-001", media_file_id=1)
    task_id = await _waiting(repo, TaskType.SCRAPE, payload)
    await repo.submit_scrape_tasks([payload])  # 后台循环并进来不清零
    assert await repo.claim_next_task() is None
    with as_user_request():
        await repo.submit_scrape_tasks([payload])
    await _assert_runs_now(repo, task_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_manual_actor_scrape_runs_now(repo: Repository) -> None:
    payload = ActorScrapePayload(actor_id=1)
    task_id = await _waiting(repo, TaskType.ACTOR_SCRAPE, payload)
    await repo.create_task(TaskType.ACTOR_SCRAPE, payload)
    assert await repo.claim_next_task() is None
    with as_user_request():
        assert (await repo.create_task(TaskType.ACTOR_SCRAPE, payload)).id == task_id
    await _assert_runs_now(repo, task_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_loop_left_by_a_request_is_not_the_user(repo: Repository) -> None:
    """请求里建的后台循环带着请求的上下文: 请求结束后它排重复任务不能清零等待中的重试."""
    payload = ActorScrapePayload(actor_id=1)
    task_id = await _waiting(repo, TaskType.ACTOR_SCRAPE, payload)
    ended = asyncio.Event()

    async def loop() -> int | None:
        await ended.wait()
        return (await repo.create_task(TaskType.ACTOR_SCRAPE, payload)).id

    with as_user_request():
        background = asyncio.create_task(loop())
    ended.set()
    assert await background == task_id
    assert await repo.claim_next_task() is None


@pytest.mark.parametrize(("method", "expected"), [("POST", True), ("GET", False)])
@pytest.mark.asyncio(loop_scope="function")
async def test_write_requests_count_as_the_user(method: str, expected: bool) -> None:
    from amane.api.middleware import UserRequestMiddleware

    seen: list[bool] = []

    async def app(scope: object, receive: object, send: object) -> None:
        seen.append(is_user_request())

    await UserRequestMiddleware(app)({"type": "http", "method": method, "headers": []}, None, None)  # pyright: ignore[reportArgumentType]
    assert seen == [expected] and is_user_request() is False
