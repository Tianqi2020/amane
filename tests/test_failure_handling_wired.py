"""(fork) 失败处理接上了没有: 启动、任务执行器、115 循环与重发."""

import asyncio
from contextlib import suppress
from pathlib import Path

import pytest
from pydantic import BaseModel
from starlette.testclient import TestClient

from amane.cloud115 import retry_notice
from amane.cloud115.api import Unreachable
from amane.cloud115.jobs.service import JobService
from amane.cloud115.repack.service import RepackService
from amane.cloud115.web_api import WebApi
from amane.config.manager import HotSettings
from amane.db import Repository
from amane.db.models import TaskStatus, TaskType
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.api.conftest import make_app
from tests.helpers import LOAD_TOLERANT_TIMEOUT


class _Handler(TaskHandler):
    payload_type = dict

    def __init__(self, outcome: object) -> None:
        self.outcome = outcome

    async def handle(self, payload: dict):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class _Upscaled(BaseModel):
    upscaled: int = 0
    failed: int = 3


async def _run_once(repo: Repository, task_type: TaskType, outcome: object, *, task_id: int | None = None):
    if task_id is None:
        created = await repo.create_task(task_type, {"actor_id": 1})
        task_id = created.id
    assert task_id is not None
    worker = AsyncWorker(repo, {task_type: _Handler(outcome)}, poll_interval=0.02)
    worker.start()
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            await worker._done_queue.get()
    finally:
        worker.retire()
        await worker.wait_stopped()
        with suppress(Exception):
            await worker.drain()
    saved = await repo.get_task(task_id)
    assert saved is not None
    return saved


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_defers_a_network_failure(repo: Repository) -> None:
    saved = await _run_once(repo, TaskType.ACTOR_SCRAPE, TimeoutError())
    assert saved.status is TaskStatus.QUEUED


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_records_nothing_done_as_failed(repo: Repository) -> None:
    saved = await _run_once(repo, TaskType.UPSCALE, TaskResult(True, result=_Upscaled()))
    assert saved.status is TaskStatus.FAILED


@pytest.mark.parametrize("service_type", [JobService, RepackService])
@pytest.mark.asyncio(loop_scope="function")
async def test_transfer_loops_retry_before_stopping(service_type: type) -> None:
    from amane.cloud115.backoff import Backoff

    class _State:
        stopped = None

    class _Repo:
        async def cloud115_job_state(self) -> _State:
            return _State()

        async def cloud115_repack_state(self) -> _State:
            return _State()

    service = object.__new__(service_type)
    stopped: list[str] = []
    steps = 0
    second = asyncio.Event()

    async def step() -> None:
        nonlocal steps
        steps += 1
        if steps == 1:
            raise TimeoutError
        second.set()

    async def stop(reason: object, detail: object) -> None:
        stopped.append(str(detail))
        second.set()

    service._repo, service._step, service._stop = _Repo(), step, stop
    service._wake, service._poll, service._backoff = asyncio.Event(), 0.01, Backoff((0.0,))
    loop = asyncio.create_task(service._loop())
    try:
        async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
            await second.wait()
    finally:
        loop.cancel()
    assert stopped == []


@pytest.mark.asyncio(loop_scope="function")
async def test_read_retry_reaches_task_progress() -> None:
    api = object.__new__(WebApi)
    seen: list[str] = []
    calls = 0

    async def sleep(seconds: float) -> None:
        return None

    async def read() -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise Unreachable("timeout")
        return calls

    async def report(current: int, total: int, message: str) -> None:
        seen.append(message)

    api._retry_waits, api._sleep = (5.0,), sleep
    with retry_notice.reporting(report):
        assert await api.again(read) == 2
    assert seen == ["连不上 115, 第 1/1 次重发, 5 秒后再试"]


def test_broken_startup_step_still_boots_with_automation_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_args: object) -> None:
        raise OSError("database is locked")

    monkeypatch.setattr("amane.app.bootstrap.align_queued_priorities", broken)
    app = make_app(HotSettings(), tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        response = client.get("/api/tasks/worker")
        assert response.json().get("paused") is True, (response.status_code, response.text)
