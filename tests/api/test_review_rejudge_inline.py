"""(fork, Q222) 重审预估超时转后台: 同一个计算接着跑 (不重判), 取消 / 失败 / 并发 / 关闭各路径."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest
from httpx2 import ASGITransport, AsyncClient
from structlog.testing import capture_logs

from amane.api.routes import API_PREFIX, review_rejudge
from amane.api.support import inline_task
from amane.db.engine import create_async_engine_from_path
from amane.db.models import ImageReviewKind, TaskStatus, TaskType
from amane.db.repos import ImageFinding
from amane.db.repository import Repository
from amane.reviews.rejudge import service
from amane.scheduler.worker import CANCEL_ERROR, REQUEUE_ON_SHUTDOWN

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

    from amane.db.models import Task

pytestmark = pytest.mark.asyncio(loop_scope="function")

URL = "reviews/image/rejudge"


async def _low_res_review(repo: Repository) -> None:
    meta = await repo.upsert_metadata("API-1", thumb_urls=["http://x/a.jpg"])
    assert meta.id is not None
    cand = {"url": "http://x/a.jpg", "site": "s", "role": "primary", "width": 800, "height": 500, "distance": 0}
    await repo.replace_image_reviews(
        meta.id,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "r", [cand])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )


class Gate:
    """让预估停在判定上, 测试放行; 记下判定跑了几次."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = asyncio.Event()
        self.calls = 0
        self.error: Exception | None = None
        real = service.preview

        async def slow(*args: Any, **kwargs: Any) -> service.RejudgePreview:
            self.calls += 1
            await self.release.wait()
            if self.error is not None:
                raise self.error
            return await real(*args, **kwargs)

        monkeypatch.setattr(service, "preview", slow)
        monkeypatch.setattr(review_rejudge, "ASYNC_PREVIEW_SECONDS", 0.05)


async def _finished(repo: Repository, task_id: int) -> Task:
    for _ in range(500):
        task = await repo.get_task(task_id)
        assert task is not None
        if task.status != TaskStatus.RUNNING and not inline_task._runs:
            return task
        await asyncio.sleep(0.01)
    raise AssertionError("任务没结束")


async def test_slow_preview_keeps_computing_in_a_running_task(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _low_res_review(repo)
    sync = (await client.post(URL, json={})).json()["preview"]  # 时限内: 直接返回, 不建任务
    assert sync is not None and await repo.list_tasks(task_types=[TaskType.REVIEW_REJUDGE], limit=5) == []

    gate = Gate(monkeypatch)
    body = (await client.post(URL, json={})).json()
    assert body["preview"] is None and body["task_id"] is None
    task = await repo.get_task(body["preview_task_id"])
    assert task is not None and task.status == TaskStatus.RUNNING and task.started_at is not None
    assert task.priority == 1 and task.payload["dry_run"] is True
    assert await repo.claim_next_task() is None  # worker 认领不到它

    again = (await client.post(URL, json={})).json()  # 相同请求并入
    assert again["preview_task_id"] == task.id

    gate.release.set()
    assert task.id is not None
    done = await _finished(repo, task.id)
    assert done.status == TaskStatus.DONE and gate.calls == 1
    assert done.result is not None and done.result["task_id"] == task.id
    preview = done.result["preview"]
    assert preview["token"] == sync["token"] and preview["counts"] == sync["counts"]
    assert preview["samples"] == sync["samples"]
    if sync["preview_id"] is not None:
        assert preview["preview_id"] is not None


async def test_other_scope_is_a_separate_computation(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _low_res_review(repo)
    gate = Gate(monkeypatch)
    first = (await client.post(URL, json={})).json()["preview_task_id"]
    other = (await client.post(URL, json={"all_samples": True})).json()["preview_task_id"]
    assert first != other
    gate.release.set()
    await _finished(repo, first)
    await _finished(repo, other)
    assert gate.calls == 2


async def test_cancelled_task_stays_failed_and_the_next_request_starts_over(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _low_res_review(repo)
    gate = Gate(monkeypatch)
    first = (await client.post(URL, json={})).json()["preview_task_id"]
    res = await client.post("tasks/batch", json={"action": "cancel", "task_ids": [first]})
    assert res.status_code == 200 and res.json()["affected"] == 1

    [old] = [run.compute for run in inline_task._runs.values()]
    second = (await client.post(URL, json={})).json()["preview_task_id"]
    assert second != first
    await asyncio.sleep(0.01)
    assert old.cancelled()  # 旧计算停掉, 不叠着算
    gate.release.set()
    assert (await _finished(repo, second)).status == TaskStatus.DONE
    cancelled = await repo.get_task(first)
    assert cancelled is not None and cancelled.status == TaskStatus.FAILED and cancelled.error == CANCEL_ERROR
    assert cancelled.result is None


async def test_failing_computation_fails_the_task(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _low_res_review(repo)
    gate = Gate(monkeypatch)
    gate.error = RuntimeError("boom")
    task_id = (await client.post(URL, json={})).json()["preview_task_id"]
    gate.release.set()
    task = await _finished(repo, task_id)
    assert task.status == TaskStatus.FAILED and task.error == "boom"


async def test_shutdown_cancels_the_computation_and_the_sweep_fails_the_row(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _low_res_review(repo)
    Gate(monkeypatch)
    task_id = (await client.post(URL, json={})).json()["preview_task_id"]
    await inline_task.cancel_inline_tasks(repo)
    assert not inline_task._live and not inline_task._runs
    task = await repo.get_task(task_id)
    assert task is not None and task.status == TaskStatus.RUNNING  # 取消本身不写行
    assert await repo.recover_interrupted_tasks(REQUEUE_ON_SHUTDOWN) == (0, 1)  # 不放回队列重跑


async def test_failure_status_write_is_retried_and_logged(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """写 DONE 抛错、写 FAILED 头两次也抛错: 重试到写成, 行不会停在 RUNNING."""
    await _low_res_review(repo)
    gate = Gate(monkeypatch)
    monkeypatch.setattr(inline_task, "FAIL_RETRY_SECONDS", (0.0, 0.0, 0.0))
    real_fail = repo.fail_running_task
    attempts: list[int] = []

    async def broken_complete(*_a: object, **_k: object) -> bool:
        raise RuntimeError("database is locked")

    async def flaky_fail(task_id: int, error: str) -> bool:
        attempts.append(task_id)
        if len(attempts) < 3:
            raise RuntimeError("database is locked")
        return await real_fail(task_id, error=error)

    monkeypatch.setattr(repo, "complete_task", broken_complete)
    monkeypatch.setattr(repo, "fail_running_task", flaky_fail)
    task_id = (await client.post(URL, json={})).json()["preview_task_id"]
    with capture_logs() as logs:
        gate.release.set()
        task = await _finished(repo, task_id)
    assert task.status == TaskStatus.FAILED and task.error == "database is locked" and len(attempts) == 3
    assert sum(entry["event"] == "inline task failure not recorded" for entry in logs) == 2


async def test_app_shutdown_cancels_the_computation_before_the_sweep(
    app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实关闭顺序 (``AppSession.aclose``): 计算被取消, 任务行由 worker 关停时的清扫标失败."""
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    closed = False
    try:
        repo: Repository = app.state.runtime.repo
        await _low_res_review(repo)
        gate = Gate(monkeypatch)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url=f"http://test{API_PREFIX}/") as http:
            task_id = (await http.post(URL, json={})).json()["preview_task_id"]
        closed = True
        await lifespan.__aexit__(None, None, None)
    finally:
        if not closed:
            await lifespan.__aexit__(None, None, None)
    assert not inline_task._live and not inline_task._runs and not gate.release.is_set()
    engine = await create_async_engine_from_path(tmp_path / "data" / "amane.db")
    try:
        task = await Repository(engine).get_task(task_id)
    finally:
        await engine.dispose()
    assert task is not None and task.status == TaskStatus.FAILED
    assert task.error == "Task marked as failed due to application restart"
