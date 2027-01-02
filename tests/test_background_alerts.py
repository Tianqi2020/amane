"""(fork) 后台循环一直失败或次数用完时进告警栏, 恢复后撤掉."""

import asyncio
import errno
import socket
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from curl_cffi import CurlError
from starlette.testclient import TestClient

from amane import failures
from amane.app import bootstrap
from amane.app.alerts import AlertBoard
from amane.config.manager import HotSettings
from amane.db import Repository
from amane.db.models import Task, TaskType
from amane.events import EventBus
from amane.library import LibraryScan
from amane.scheduler import worker as worker_module
from amane.scheduler.auto_model_rerun import BACKOFF_BASE_SECONDS, MAX_ATTEMPTS
from amane.scheduler.catch_up import CatchUp, Listing
from amane.scheduler.post_batch_dedup import settled_hooks
from amane.scheduler.removals import RemovalQueue, _Pending
from amane.scheduler.service import WatcherService
from amane.scheduler.worker import AsyncWorker
from amane.write_errors import disk_reason
from tests.api.conftest import make_app
from tests.helpers import LOAD_TOLERANT_TIMEOUT, await_for
from tests.scheduler.test_auto_model_rerun import (  # noqa: F401
    _Clock,
    _rerun,
    pending_translate,
    pending_unmask,
)
from tests.semantic.test_service import _service


@pytest.fixture
def board() -> Iterator[AlertBoard]:
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


def _keys(board: AlertBoard) -> list[str]:
    return [a.key.split(":", 1)[1] for a in board.items()]


@pytest.mark.asyncio(loop_scope="function")
async def test_worker_loop_keeps_crashing(repo: Repository, board: AlertBoard, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_module, "LOOP_RESTART_DELAY", 0.01)
    monkeypatch.setattr(worker_module, "LOOP_RESTART_MAX_DELAY", 0.02)
    broken = True
    real_claim = repo.claim_next_task

    async def claim(*args: Any, **kwargs: Any) -> Task | None:
        if broken:
            raise OSError("database is locked")
        return await real_claim(*args, **kwargs)

    monkeypatch.setattr(repo, "claim_next_task", claim)
    worker = AsyncWorker(repo=repo, handlers={}, poll_interval=0.05)
    worker.start()

    async def alerted() -> bool:
        return _keys(board) == ["worker_loop"]

    async def cleared() -> bool:
        return _keys(board) == []

    assert await await_for(alerted, timeout=LOAD_TOLERANT_TIMEOUT)
    broken = False
    assert await await_for(cleared, timeout=LOAD_TOLERANT_TIMEOUT)
    worker.retire()
    await worker.wait_stopped()


@pytest.mark.asyncio
async def test_missing_file_check_keeps_failing(board: AlertBoard, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = True

    async def check(*_args: object) -> tuple[set[str], dict[str, int]]:
        if broken:
            raise OSError("database is locked")
        return set(), {}

    queue = RemovalQueue.__new__(RemovalQueue)
    monkeypatch.setattr(queue, "_check", check, raising=False)
    queue._pending = {1: _Pending(recheck=1.0)}
    for _ in range(failures.THRESHOLD):
        queue._pending[1].paths.add("a")
        await queue._settle(1)
    assert _keys(board) == ["removals:1"]
    broken = False
    await queue._settle(1)
    assert _keys(board) == []


@pytest.mark.asyncio
async def test_semantic_reload_keeps_failing(
    repo: Repository, tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    from amane.media import ResourceStore

    service = _service(repo, ResourceStore(engine=repo._engine, base_dir=tmp_path, write_lock=asyncio.Lock()))

    async def broken() -> None:
        raise OSError("disk read failed")

    monkeypatch.setattr(service, "_ensure_model", broken)
    for _ in range(failures.THRESHOLD):
        with pytest.raises(OSError):
            await service._reload_once()
    assert _keys(board) == ["semantic_reload"]


@pytest.mark.asyncio
async def test_model_rerun_gives_up(repo: Repository, board: AlertBoard, pending_translate: list[int]) -> None:  # noqa: F811
    clock = _Clock()
    rerun = _rerun(repo, clock=clock)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert await rerun.tick() is not None
        await rerun.tick()  # 这一次还在队列里: 先不报
        assert _keys(board) == []
        for task in await repo.find_tasks(task_types=[TaskType.RECOMPUTE]):
            assert task.id is not None
            await repo.delete_task(task.id)
        clock.now += BACKOFF_BASE_SECONDS * 2 ** (attempt - 1) + 1
    assert await rerun.tick() is None
    assert _keys(board) == ["auto_model_rerun_exhausted"]
    pending_translate.clear()
    await rerun.tick()
    assert _keys(board) == []


def test_requeue_of_transient_failures_fails_at_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(*_args: object) -> int:
        raise OSError("database is locked")

    monkeypatch.setattr(bootstrap, "revive_transient_failed", broken)
    app = make_app(HotSettings(), tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    with TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as client:
        assert "startup:revive_transient" in client.get("/api/system/alerts").text


@pytest.mark.asyncio
async def test_group_hook_keeps_failing(board: AlertBoard) -> None:
    """Q388."""
    broken = True
    ran: list[int] = []

    async def failing(_ids: Sequence[int]) -> None:
        if broken:
            raise ValueError("bad row")

    async def following(_ids: Sequence[int]) -> None:
        ran.append(1)

    run = settled_hooks(("自动查重", failing), ("空条目清理", following))
    for _ in range(failures.THRESHOLD):
        await run([])
    assert _keys(board) == ["group_hook:自动查重"]
    assert len(ran) == failures.THRESHOLD
    broken = False
    await run([])
    assert _keys(board) == []


class _StubWatcher:
    def __init__(self) -> None:
        self.fail_watch = False
        self.fail_start = False

    def watch(self, *_args: object, **_kwargs: object) -> None:
        if self.fail_watch:
            raise OSError("inotify watch limit reached")

    def start(self) -> None:
        if self.fail_start:
            raise OSError("observer start failed")

    def unwatch(self, _library_id: int) -> None:
        return None

    def stop(self) -> None:
        return None


@pytest.mark.asyncio(loop_scope="function")
async def test_native_watch_not_started(
    repo: Repository, board: AlertBoard, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q388."""
    library = await repo.create_library(name="甲", path=str(tmp_path))
    assert library.id is not None
    service = WatcherService(repo, EventBus())
    stub = _StubWatcher()
    monkeypatch.setattr(service, "_new_watcher", lambda: stub)

    stub.fail_watch = True
    await service._init_native([library], threading.Event())
    assert _keys(board) == ["native_watch"]
    stub.fail_watch, stub.fail_start = False, True
    await service._add_native([str(tmp_path)], library.id, True, None, None, 0, threading.Event())
    assert sorted(_keys(board)) == ["native_watch", f"native_watch:{library.id}"]
    stub.fail_start = False
    await service._init_native([library], threading.Event())
    assert _keys(board) == []
    stub.fail_watch = True  # 观察器已在跑, 再挂一个库失败
    await service._add_native([str(tmp_path)], library.id, True, None, None, 0, threading.Event())
    assert _keys(board) == [f"native_watch:{library.id}"]
    stub.fail_watch = False
    await service._add_native([str(tmp_path)], library.id, True, None, None, 0, threading.Event())
    assert _keys(board) == []
    await service.stop()


@pytest.mark.asyncio(loop_scope="function")
async def test_file_listing_not_saved(repo: Repository, board: AlertBoard, tmp_path: Path) -> None:
    """Q388."""
    root = tmp_path / "lib"
    library = await repo.create_library(name="甲", path=str(root))
    assert library.id is not None

    async def register(_path: Path, _library_id: int) -> None:
        return None

    directory = tmp_path / "manifest"
    directory.write_text("挡住目录", "utf-8")
    catch_up = CatchUp(repo, directory, register)
    listing = Listing([str(root / "ABC-001.mp4")], [], False)
    await catch_up.observe(library.id, str(root), listing, LibraryScan())
    assert _keys(board) == [f"catch_up_save:{library.id}"]
    directory.unlink()
    await catch_up.observe(library.id, str(root), listing, LibraryScan())  # 同一份清单也要重写
    assert _keys(board) == []


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(errno.ECONNRESET, "reset"),
        ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
        TimeoutError(),
        socket.gaierror(11001, "getaddrinfo failed"),
        CurlError("curl: (7) Failed to connect"),
    ],
)
def test_network_errors_are_not_disk_errors(error: OSError) -> None:
    """Q388."""
    assert disk_reason(error) is None
    assert "磁盘" not in failures.reason_of(error)
