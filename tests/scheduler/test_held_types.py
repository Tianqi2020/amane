"""worker.held_types: 被挡类型不被认领, 其余照常; 放行后认领; 热更新即时生效; 重启后仍挡着."""

import asyncio
from pathlib import Path

import pytest

from amane.config import ColdSettings, ConfigManager, HotSettings
from amane.db.models import TaskStatus, TaskType
from amane.db.repository import Repository
from amane.handlers.protocol import TaskHandler, TaskResult
from amane.scheduler.worker import AsyncWorker
from tests.helpers import LOAD_TOLERANT_TIMEOUT
from tests.scheduler.test_worker import Tracker, recv, stop_worker


class _Ok(TaskHandler):
    payload_type = dict

    def __init__(self, tracker: Tracker) -> None:
        self.tracker = tracker

    async def handle(self, payload: dict):
        self.tracker.calls.append(payload)
        return TaskResult(success=True, result={})


def _worker(repo: Repository, config: ConfigManager, tracker: Tracker) -> AsyncWorker:
    handlers = {TaskType.SCRAPE: _Ok(tracker), TaskType.ORGANIZE: _Ok(tracker)}
    return AsyncWorker(repo=repo, handlers=handlers, poll_interval=0.05, get_hot=lambda: config.hot)


def _config(tmp_path: Path) -> ConfigManager:
    config = ConfigManager.with_cold(ColdSettings(data_dir=tmp_path / "data", log_dir=tmp_path / "logs"))
    config.update({"worker": {"held_types": []}})  # 新装默认扣住整理 (D-01), 这里的用例要它能认领
    return config


@pytest.mark.asyncio(loop_scope="function")
async def test_claim_excludes_types_and_keeps_order(repo: Repository) -> None:
    organize = await repo.create_task(TaskType.ORGANIZE, {})  # 先建, 本来排在前面
    scrape = await repo.create_task(TaskType.SCRAPE, {})
    claimed = await repo.claim_next_task(exclude_types=[TaskType.ORGANIZE])
    assert claimed is not None and claimed.id == scrape.id
    assert await repo.claim_next_task(exclude_types=[TaskType.ORGANIZE]) is None
    queued = await repo.get_task(organize.id or 0)
    assert queued is not None and queued.status is TaskStatus.QUEUED
    again = await repo.claim_next_task()
    assert again is not None and again.id == organize.id


@pytest.mark.asyncio(loop_scope="function")
async def test_held_type_not_claimed_then_released_and_hot_applied(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.update({"worker": {"held_types": ["organize"]}})
    tracker = Tracker()
    worker = _worker(repo, config, tracker)
    organize = await repo.create_task(TaskType.ORGANIZE, {"k": "o"})
    await repo.create_task(TaskType.SCRAPE, {"k": "s"})
    worker.start()
    try:
        await recv(worker, 1)
        await asyncio.sleep(0.3)
        assert tracker.calls == [{"k": "s"}]
        held = await repo.get_task(organize.id or 0)
        assert held is not None and held.status is TaskStatus.QUEUED
        # 热更新: 不重建 worker, 放行后即被认领
        config.update({"worker": {"held_types": []}})
        await recv(worker, 1, timeout=LOAD_TOLERANT_TIMEOUT)
        assert {"k": "o"} in tracker.calls
    finally:
        await stop_worker(worker)


@pytest.mark.asyncio(loop_scope="function")
async def test_file_marks_type_can_be_held_and_released(repo: Repository, tmp_path: Path) -> None:
    """(fork) 自动更新文件标记的 FILE_MARKS 任务可被 worker.held_types 暂停, 放行后才执行."""
    config = _config(tmp_path)
    config.update({"worker": {"held_types": ["file_marks"]}})
    tracker = Tracker()
    worker = AsyncWorker(
        repo=repo, handlers={TaskType.FILE_MARKS: _Ok(tracker)}, poll_interval=0.05, get_hot=lambda: config.hot
    )
    task = await repo.create_task(TaskType.FILE_MARKS, {"media_file_id": 1})
    worker.start()
    try:
        await asyncio.sleep(0.4)
        assert tracker.calls == []
        held = await repo.get_task(task.id or 0)
        assert held is not None and held.status is TaskStatus.QUEUED
        config.update({"worker": {"held_types": []}})
        await recv(worker, 1, timeout=LOAD_TOLERANT_TIMEOUT)
        assert tracker.calls == [{"media_file_id": 1}]
    finally:
        await stop_worker(worker)


@pytest.mark.asyncio(loop_scope="function")
async def test_held_types_survive_restart(repo: Repository, tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.update({"worker": {"held_types": ["organize", "actor_scrape"]}})
    # 模拟重启: 从磁盘重新加载配置, 新建 worker
    reloaded = ConfigManager.with_cold(config.cold)
    assert reloaded.hot.worker.held_types == [TaskType.ORGANIZE, TaskType.ACTOR_SCRAPE]
    assert "held_types" in (tmp_path / "data" / "config.toml").read_text(encoding="utf-8")
    tracker = Tracker()
    worker = _worker(repo, reloaded, tracker)
    organize = await repo.create_task(TaskType.ORGANIZE, {"k": "o"})
    await repo.create_task(TaskType.SCRAPE, {"k": "s"})
    worker.start()
    try:
        await recv(worker, 1)
        await asyncio.sleep(0.3)
        assert tracker.calls == [{"k": "s"}]
        held = await repo.get_task(organize.id or 0)
        assert held is not None and held.status is TaskStatus.QUEUED
    finally:
        await stop_worker(worker)


def test_default_held_types_empty() -> None:
    assert HotSettings().worker.held_types == []


@pytest.mark.asyncio(loop_scope="function")
async def test_extra_held_types_are_dynamic(repo: Repository, tmp_path: Path) -> None:
    """(fork) ``extra_held_types`` 是运行时才知道的搁置类型 (翻译后端在等条件时的纯翻译任务): 挡着时留队, 放开后即认领."""
    config = _config(tmp_path)
    tracker = Tracker()
    held: set[TaskType] = {TaskType.ORGANIZE}
    worker = AsyncWorker(
        repo=repo,
        handlers={TaskType.SCRAPE: _Ok(tracker), TaskType.ORGANIZE: _Ok(tracker)},
        poll_interval=0.05,
        get_hot=lambda: config.hot,
        extra_held_types=lambda: held,
    )
    organize = await repo.create_task(TaskType.ORGANIZE, {"k": "o"})
    await repo.create_task(TaskType.SCRAPE, {"k": "s"})
    worker.start()
    try:
        await recv(worker, 1)
        await asyncio.sleep(0.3)
        assert tracker.calls == [{"k": "s"}]
        queued = await repo.get_task(organize.id or 0)
        assert queued is not None and queued.status is TaskStatus.QUEUED
        held.clear()
        await recv(worker, 1, timeout=LOAD_TOLERANT_TIMEOUT)
        assert {"k": "o"} in tracker.calls
    finally:
        await stop_worker(worker)
