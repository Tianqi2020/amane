"""配置变更时的 worker 替换与退役行为 (经 FastAPI lifespan)."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import structlog
from httpx2 import ASGITransport, AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

import amane.app.bootstrap as bootstrap_module
import amane.app.runtime as runtime_module
import amane.db.shielded as shielded
from amane.api.routes import API_PREFIX
from amane.config import HotSettings
from amane.config.manager import DEFAULT_MAX_PARKED, WorkerConfig
from amane.db.models import Task, TaskStatus, TaskType
from amane.db.repository import Repository
from amane.db.task_group_context import as_user_request, is_user_request
from amane.handlers.models import RefreshPayload, RefreshResult
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import CANCEL_ERROR, AsyncWorker
from tests.api.conftest import make_app, ui_headers
from tests.helpers import LOAD_TOLERANT_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from fastapi import FastAPI

    from amane.app.runtime import AppRuntime


@dataclass
class BlockingRefresh:
    """替换 REFRESH handler 为阻塞实现; 每一代记录构造期 HotSettings 与事件."""

    generations: list[tuple[HotSettings, asyncio.Event, asyncio.Event]] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original = runtime_module.build_handlers

        def wrapped(*args: Any, **kwargs: Any) -> dict[TaskType, TaskHandler[Any, Any]]:
            handlers = original(*args, **kwargs)
            hot: HotSettings = args[4]
            started = asyncio.Event()
            release = asyncio.Event()
            self.generations.append((hot, started, release))

            class BlockingHandler(TaskHandler[RefreshPayload, RefreshResult]):
                def __init__(self) -> None:
                    super().__init__(payload_t=RefreshPayload, result_t=RefreshResult)

                async def handle(self, payload: RefreshPayload) -> TaskResult[RefreshResult]:
                    started.set()
                    await release.wait()
                    return TaskResult(success=True)

            handlers[TaskType.REFRESH] = BlockingHandler()
            return handlers

        monkeypatch.setattr(runtime_module, "build_handlers", wrapped)
        monkeypatch.setattr(bootstrap_module, "build_handlers", wrapped)


@pytest.fixture
def app(tmp_path: Path) -> FastAPI:
    """本文件的 handler 永不自行结束, 用例要的是关停立即取消 (默认会先等 ``worker.shutdown_timeout`` 秒)."""
    hot = HotSettings(worker=WorkerConfig(shutdown_timeout=0))
    return make_app(hot, tmp_path / "data", tmp_path / "logs", tmp_path / "files")


@pytest_asyncio.fixture
async def swap_client(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[AsyncClient, BlockingRefresh, AppRuntime]]:
    blocker = BlockingRefresh()
    blocker.install(monkeypatch)
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url=f"http://test{API_PREFIX}/", headers=await ui_headers(app)
    ) as client:
        yield client, blocker, app.state.runtime
    await ctx.__aexit__(None, None, None)


async def _create_library(client: AsyncClient, path: Path) -> int:
    # scan=False 禁用建库初始刷新任务: 本文件等待的 handler 事件必须对应自己提交的任务
    resp = await client.post("libraries", json={"path": str(path), "scan": False})
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def _create_libraries(client: AsyncClient, base: Path, count: int) -> list[int]:
    """几个互不相同的库: 同一个库的 REFRESH 认领时串行 (Q195), 要几个刷新同时在跑就得各用一个库."""
    ids: list[int] = []
    for index in range(count):
        path = base / f"lib{index}"
        path.mkdir(parents=True, exist_ok=True)
        ids.append(await _create_library(client, path))
    return ids


async def _submit_refresh(client: AsyncClient, library_id: int) -> int:
    resp = await client.post("tasks", json={"type": "refresh", "library_id": library_id})
    assert resp.status_code == 202, resp.text
    return int(resp.json()["id"])


async def _await_status(
    client: AsyncClient, task_id: int, status: str, timeout: float = LOAD_TOLERANT_TIMEOUT
) -> dict[str, Any]:
    async with asyncio.timeout(timeout):
        while True:
            resp = await client.get(f"tasks/{task_id}")
            assert resp.status_code == 200
            body = resp.json()
            if body["status"] == status:
                return body
            await asyncio.sleep(0.02)


@pytest.mark.asyncio(loop_scope="function")
async def test_running_task_survives_config_change(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], safe_path: Path
) -> None:
    """配置变更不取消运行中任务; 新任务由新 worker 用新配置执行."""
    client, blocker, runtime = swap_client
    library_id, other_library = await _create_libraries(client, safe_path, 2)

    first = await _submit_refresh(client, library_id)
    await asyncio.wait_for(blocker.generations[0][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    resp = await client.patch("config", json={"watermark": {"enabled": True}})
    assert resp.status_code == 200
    assert len(blocker.generations) == 2
    first_hot = blocker.generations[0][0]
    second_hot = blocker.generations[1][0]
    assert first_hot.watermark.enabled is False
    assert second_hot.watermark.enabled is True

    # 旧 worker 主循环已经退出 (不再认领), 但原任务仍在运行
    assert runtime._retiring, "旧 worker 未进入退役登记"
    old_worker = runtime._retiring[0].worker
    await asyncio.wait_for(old_worker.wait_stopped(), timeout=LOAD_TOLERANT_TIMEOUT)
    running = await _await_status(client, first, "running")
    assert running["status"] == "running"

    # 新任务由新 worker 认领, 归第二代 handler
    second = await _submit_refresh(client, other_library)
    await asyncio.wait_for(blocker.generations[1][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    # 只放行第二代: 第二个任务完成, 第一个仍在运行
    blocker.generations[1][2].set()
    await _await_status(client, second, "done")
    still_running = await client.get(f"tasks/{first}")
    assert still_running.json()["status"] == "running"

    blocker.generations[0][2].set()
    await _await_status(client, first, "done")


@pytest.mark.asyncio(loop_scope="function")
async def test_cancel_reaches_retiring_worker(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], safe_path: Path
) -> None:
    """退役 worker 的任务仍可经批量接口取消并收敛到终态."""
    client, blocker, runtime = swap_client
    library_id = await _create_library(client, safe_path)

    task_id = await _submit_refresh(client, library_id)
    await asyncio.wait_for(blocker.generations[0][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    resp = await client.patch("config", json={"watermark": {"enabled": True}})
    assert resp.status_code == 200
    old_worker = runtime._retiring[0].worker
    await asyncio.wait_for(old_worker.wait_stopped(), timeout=LOAD_TOLERANT_TIMEOUT)

    cancelled = await client.post(
        "tasks/batch", json={"action": "cancel", "task_ids": [task_id], "status": None, "type": None}
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["affected"] == 1

    failed = await _await_status(client, task_id, "failed")
    assert failed["error"] == CANCEL_ERROR


@pytest.mark.asyncio(loop_scope="function")
async def test_stop_workers_cancels_running(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], safe_path: Path
) -> None:
    """关闭编排取消活跃任务并收敛: 白名单类型 (REFRESH 在内, 重跑无害) 放回 QUEUED, 不加重试次数."""
    client, blocker, runtime = swap_client
    library_id = await _create_library(client, safe_path)

    task_id = await _submit_refresh(client, library_id)
    await asyncio.wait_for(blocker.generations[0][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    await asyncio.wait_for(runtime.stop_workers(closing=False), timeout=LOAD_TOLERANT_TIMEOUT)

    row = await runtime.repo.get_task(task_id)
    assert row is not None
    assert row.status == TaskStatus.QUEUED
    assert row.started_at is None and row.retries == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_stop_workers_requeues_scrape(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], safe_path: Path
) -> None:
    """关闭编排: 运行中的白名单类型放回 QUEUED (不加重试次数); 不在白名单里的标失败 (见 test_worker 的白名单测试)."""
    client, blocker, runtime = swap_client
    library_id = await _create_library(client, safe_path)

    started = asyncio.Event()

    class BlockingScrape(TaskHandler[dict, dict]):
        def __init__(self) -> None:
            super().__init__(payload_t=dict, result_t=dict)

        async def handle(self, payload: dict) -> TaskResult[dict]:
            started.set()
            await asyncio.Event().wait()
            return TaskResult(success=True)

    runtime.worker._handlers[TaskType.SCRAPE] = BlockingScrape()  # type: ignore[index]
    refresh_id = await _submit_refresh(client, library_id)
    await asyncio.wait_for(blocker.generations[0][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)
    scrape = await runtime.repo.create_task(TaskType.SCRAPE, payload={"number": "REQ-1"})
    assert scrape.id is not None
    await asyncio.wait_for(started.wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    await asyncio.wait_for(runtime.stop_workers(closing=False), timeout=LOAD_TOLERANT_TIMEOUT)

    row = await runtime.repo.get_task(scrape.id)
    assert row is not None
    assert row.status == TaskStatus.QUEUED
    assert row.started_at is None and row.retries == 0
    refresh_row = await runtime.repo.get_task(refresh_id)
    assert refresh_row is not None and refresh_row.status == TaskStatus.QUEUED


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_start_interval_triggers_rebuild(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
) -> None:
    """改 worker.start_interval 会重建 worker, 新值传入新 worker."""
    _client, _blocker, runtime = swap_client
    old = runtime.worker
    assert old._start_interval == 2
    runtime.config.update({"worker": {"start_interval": 3}})
    await runtime.apply_rebuild()
    assert runtime.worker is not old
    assert runtime.worker._start_interval == 3
    assert old.is_main is False


@pytest.mark.asyncio(loop_scope="function")
async def test_claim_hold_carries_over_to_rebuilt_worker(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
) -> None:
    """(fork) 正在清除数据时改了设置: 换上的 worker 一样不认领, 放开后两边都放开."""
    _client, _blocker, runtime = swap_client
    old = runtime.worker
    async with old.claim_gate.hold():
        runtime.config.update({"worker": {"start_interval": 3}})
        await runtime.apply_rebuild()
        assert runtime.worker is not old and runtime.worker.claim_gate.held
    assert not runtime.worker.claim_gate.held


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_max_parked_defaults_to_200_and_rebuilds(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
) -> None:
    """(fork) 工作位软让位: 留空 = ``DEFAULT_MAX_PARKED`` (200, 本 fork 默认打开), 显式 0 = 关 (同上游); 改动重建 worker."""
    _client, _blocker, runtime = swap_client
    old = runtime.worker
    hot = runtime.config.hot.worker
    assert hot.max_parked is None and hot.effective_max_parked == DEFAULT_MAX_PARKED == 200
    assert runtime.worker._parks.max_parked == DEFAULT_MAX_PARKED
    runtime.config.update({"worker": {"max_parked": 0}})
    await runtime.apply_rebuild()
    assert runtime.worker is not old and runtime.worker._parks.max_parked == 0
    runtime.config.update({"worker": {"max_parked": 3}})
    await runtime.apply_rebuild()
    assert runtime.worker._parks.max_parked == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_minnano_reuse_setting_reaches_factory_at_startup_and_on_rebuild(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
) -> None:
    """(fork) scraping.minnano_film_page_reuse_days: 启动 (bootstrap) 与热重载重建 (_rebuild) 两处都把库与天数交给爬虫工厂."""
    _client, _blocker, runtime = swap_client
    first = runtime.factory._minnano_reuse
    assert first is not None and first.days == 30
    runtime.config.update({"scraping": {"minnano_film_page_reuse_days": 7}})
    await runtime.apply_rebuild()
    assert runtime.factory._minnano_reuse is not None and runtime.factory._minnano_reuse.days == 7
    runtime.config.update({"scraping": {"minnano_film_page_reuse_days": 0}})
    await runtime.apply_rebuild()
    assert runtime.factory._minnano_reuse is None


@pytest.mark.asyncio(loop_scope="function")
async def test_library_locks_shared_across_workers(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
) -> None:
    """同库 ORGANIZE / DELETE 的串行锁跨 worker 共享."""
    client, _blocker, runtime = swap_client
    locks = runtime.library_locks
    old_worker = runtime.worker
    assert old_worker._handlers[TaskType.ORGANIZE]._library_locks is locks
    assert old_worker._handlers[TaskType.DELETE]._library_locks is locks

    resp = await client.patch("config", json={"watermark": {"enabled": True}})
    assert resp.status_code == 200

    # 新 worker 与退役 worker 的 handlers 必须共用同一把锁
    assert runtime.worker._handlers[TaskType.ORGANIZE]._library_locks is locks
    assert runtime.worker._handlers[TaskType.DELETE]._library_locks is locks
    assert old_worker._handlers[TaskType.ORGANIZE]._library_locks is locks
    assert old_worker._handlers[TaskType.DELETE]._library_locks is locks


@pytest.mark.asyncio(loop_scope="function")
async def test_consecutive_changes_keep_each_task(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], safe_path: Path
) -> None:
    """连续两次变更: 两个退役 worker 并存, 各代任务都继续运行."""
    client, blocker, runtime = swap_client
    library_ids = await _create_libraries(client, safe_path, 3)

    first = await _submit_refresh(client, library_ids[0])
    await asyncio.wait_for(blocker.generations[0][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    resp = await client.patch("config", json={"watermark": {"enabled": True}})
    assert resp.status_code == 200
    await asyncio.wait_for(runtime._retiring[-1].worker.wait_stopped(), timeout=LOAD_TOLERANT_TIMEOUT)

    second = await _submit_refresh(client, library_ids[1])
    await asyncio.wait_for(blocker.generations[1][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    resp = await client.patch("config", json={"agent": {"model": "gpt-5"}})
    assert resp.status_code == 200
    await asyncio.wait_for(runtime._retiring[-1].worker.wait_stopped(), timeout=LOAD_TOLERANT_TIMEOUT)

    third = await _submit_refresh(client, library_ids[2])
    await asyncio.wait_for(blocker.generations[2][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)
    assert len(runtime._retiring) == 2

    for task_id in (first, second, third):
        resp = await client.get(f"tasks/{task_id}")
        assert resp.json()["status"] == "running"

    for _hot, _started, release in blocker.generations:
        release.set()
    for task_id in (first, second, third):
        await _await_status(client, task_id, "done")
    await asyncio.gather(*list(runtime._retire_tasks), return_exceptions=True)
    assert runtime._retiring == []


@pytest.mark.asyncio(loop_scope="function")
async def test_stop_workers_bounds_stuck_claim(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
    safe_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """认领事务的提交被阻塞时, stop_workers 有界返回并取消主循环."""
    client, _blocker, runtime = swap_client
    library_id = await _create_library(client, safe_path)

    # 标记须按任务隔离: 主循环认领期间, 提交任务的请求会同时落库.
    in_claim: ContextVar[bool] = ContextVar("in_claim", default=False)
    real_claim = Repository.claim_next_task
    commit_started = asyncio.Event()
    release_commit = asyncio.Event()
    real_commit = AsyncSession.commit
    blocked = False

    async def marked_claim(self: Repository, *args: Any, **kwargs: Any) -> Task | None:
        in_claim.set(True)
        try:
            return await real_claim(self, *args, **kwargs)
        finally:
            in_claim.set(False)

    async def blocked_commit(self: AsyncSession) -> None:
        nonlocal blocked
        if in_claim.get() and not blocked:
            blocked = True
            commit_started.set()
            await release_commit.wait()
        await real_commit(self)

    monkeypatch.setattr(runtime_module, "MAIN_LOOP_STOP_TIMEOUT", 0.1)
    # 被替换的提交永不结束 (真实语句总会结束): 取消屏蔽的等待上限压到很短, 才轮得到取消
    monkeypatch.setattr(shielded, "CANCEL_GRACE_S", 0.05)
    monkeypatch.setattr(shielded, "CANCEL_WAIT_LIMIT_S", 0.1)
    monkeypatch.setattr(Repository, "claim_next_task", marked_claim)
    monkeypatch.setattr(AsyncSession, "commit", blocked_commit)
    # 阻塞须在提交任务前生效: 提交返回时主循环可能已经认领, 被阻塞的就不是该提交.
    task_id = await _submit_refresh(client, library_id)
    await asyncio.wait_for(commit_started.wait(), timeout=LOAD_TOLERANT_TIMEOUT)

    await asyncio.wait_for(runtime.stop_workers(closing=False), timeout=LOAD_TOLERANT_TIMEOUT)

    # 认领事务未提交, 行停留在 QUEUED, 不残留 RUNNING
    resp = await client.get(f"tasks/{task_id}")
    assert resp.json()["status"] == "queued"


@pytest.mark.asyncio(loop_scope="function")
async def test_r18_handle_released_after_retire(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
) -> None:
    """r18 配置变更后旧句柄在旧 worker 释放后关闭, 新句柄指向当前引擎."""
    client, _blocker, runtime = swap_client
    first = await client.patch(
        "config", json={"r18": {"dsn": "postgresql://u:p@127.0.0.1:5432/postgres", "db_name": "r18a"}}
    )
    assert first.status_code == 200
    handle_a = runtime.r18_handle
    assert handle_a is not None
    assert handle_a.engine is runtime.r18_db

    second = await client.patch(
        "config", json={"r18": {"dsn": "postgresql://u:p@127.0.0.1:5432/postgres", "db_name": "r18b"}}
    )
    assert second.status_code == 200
    handle_b = runtime.r18_handle
    assert handle_b is not None and handle_b is not handle_a
    assert runtime.r18_db is handle_b.engine

    await asyncio.gather(*list(runtime._retire_tasks), return_exceptions=True)
    assert handle_a.closed is True


@pytest.mark.asyncio(loop_scope="function")
async def test_unrelated_config_change_does_not_rebuild_worker(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], safe_path: Path
) -> None:
    """只改日志级别 / 提交相同的值: 不重建 worker, 在跑的任务与认领不受影响; 改相关设置才重建."""
    client, blocker, runtime = swap_client
    library_id = await _create_library(client, safe_path)
    task_id = await _submit_refresh(client, library_id)
    await asyncio.wait_for(blocker.generations[0][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)
    worker = runtime.worker

    resp = await client.patch("config", json={"logging": {"level": "DEBUG"}})
    assert resp.status_code == 200
    assert runtime.worker is worker and not runtime._retiring
    assert len(blocker.generations) == 1

    # worker 每次认领时现读的几项: 改了也不重建 (runtime._hot_key 按键名排除, 键名写错会静默失效)
    for worker_patch in (
        {"held_types": ["actor_scrape"]},
        {"start_interval_exempt_types": ["organize"]},
        {"type_concurrency": {"organize": 2}},
        {"offline_scrape_concurrency": 2},  # (fork)
    ):
        resp = await client.patch("config", json={"worker": worker_patch})
        assert resp.status_code == 200
        assert runtime.worker is worker and not runtime._retiring, worker_patch

    resp = await client.patch("config", json={"watermark": {"enabled": False}})  # 与当前值相同
    assert resp.status_code == 200
    assert runtime.worker is worker

    resp = await client.patch("config", json={"watermark": {"enabled": True}})
    assert resp.status_code == 200
    assert runtime.worker is not worker and len(blocker.generations) == 2
    assert (await client.get(f"tasks/{task_id}")).json()["status"] == "running"
    blocker.generations[0][2].set()
    await _await_status(client, task_id, "done")


async def _running_count(client: AsyncClient, task_ids: list[int]) -> int:
    statuses = [(await client.get(f"tasks/{task_id}")).json()["status"] for task_id in task_ids]
    return statuses.count("running")


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_concurrency_caps_running_tasks(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], safe_path: Path
) -> None:
    """worker.concurrency: 取 1 时三个阻塞任务只有一个在跑; 改为 3 重建后三个同时在跑 (旧代任务计入上限)."""
    client, blocker, runtime = swap_client
    library_ids = await _create_libraries(client, safe_path, 3)

    runtime.config.update({"worker": {"concurrency": 1}})
    await runtime.apply_rebuild()
    task_ids = [await _submit_refresh(client, library_id) for library_id in library_ids]
    await asyncio.wait_for(blocker.generations[-1][1].wait(), timeout=LOAD_TOLERANT_TIMEOUT)
    # 否定判断: 多给认领循环几轮机会, 仍不得有第二个任务开始.
    await asyncio.sleep(0.5)
    assert await _running_count(client, task_ids) == 1

    runtime.config.update({"worker": {"concurrency": 3}})
    await runtime.apply_rebuild()
    async with asyncio.timeout(LOAD_TOLERANT_TIMEOUT):
        while await _running_count(client, task_ids) != 3:
            await asyncio.sleep(0.02)

    for _hot, _started, release in blocker.generations:
        release.set()
    for task_id in task_ids:
        await _await_status(client, task_id, "done")


@pytest.mark.asyncio(loop_scope="function")
async def test_genre_handler_is_wired_with_the_data_dir(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], tmp_path: Path
) -> None:
    """标签收敛真跑前的备份靠 handler 拿到数据目录; 接线断了就悄悄不备份."""
    _client, _blocker, runtime = swap_client
    handler = runtime.worker.handler(TaskType.GENRE_CANONICALIZE)
    assert handler is not None
    assert handler._state_dir == tmp_path / "data"  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_token_saved_at_runtime_starts_the_actor_backfill(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime],
) -> None:
    """(fork) 保存设置会重建抓取器工厂: 定时检查要用新的那个, 刚填好令牌的资料站不必重启就开始补抓."""
    client, _, runtime = swap_client
    assert runtime.actor_retry is not None
    await runtime.actor_retry.tick()
    assert "tmdb" not in await runtime.repo.site_backfill_origins()

    patch = {"scraping": {"site_config": {"tmdb": {"api_token": "aaa.bbb.ccc"}}}}
    resp = await client.patch("config", json=patch)
    assert resp.status_code == 200, resp.text
    await runtime.actor_retry.tick()
    assert "tmdb" in await runtime.repo.site_backfill_origins()


@pytest.mark.asyncio(loop_scope="function")
async def test_rebuild_during_a_request_starts_clean(
    swap_client: tuple[AsyncClient, BlockingRefresh, AppRuntime], monkeypatch: pytest.MonkeyPatch
) -> None:
    """改设置时换上的执行器不带那次请求的任何上下文 (用户发起标记、请求号)."""
    _, _, runtime = swap_client
    seen: list[tuple[bool, dict[str, Any]]] = []
    ran = asyncio.Event()
    original = AsyncWorker._run_loop

    async def run_loop(worker: AsyncWorker) -> None:
        seen.append((is_user_request(), structlog.contextvars.get_contextvars()))
        ran.set()
        await original(worker)

    monkeypatch.setattr(AsyncWorker, "_run_loop", run_loop)
    with as_user_request(), structlog.contextvars.bound_contextvars(request_id="abc"):
        await runtime.reload_plugins()
        await asyncio.wait_for(ran.wait(), LOAD_TOLERANT_TIMEOUT)
        assert is_user_request() is True
    assert seen == [(False, {})]
