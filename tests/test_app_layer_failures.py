"""(fork) app 层: 后台与启动步骤失败进告警栏; 广播、图片维护、占位凭据、只取任务 id."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from starlette.testclient import TestClient

from amane import failures
from amane.app import backup_janitor, bootstrap
from amane.app.alerts import AlertBoard
from amane.config import HotSettings
from amane.config.manager import ColdSettings, ConfigManager
from amane.config.secrets import SecretConfigError, _restore_url
from amane.db.backup_retention import CleanupRunner
from amane.db.models import TaskStatus, TaskType
from amane.events import Event, EventBus, EventType
from amane.media import image_upkeep
from tests.api.conftest import make_app

if TYPE_CHECKING:
    from fastapi import WebSocket

    from amane.db.repository import Repository


@pytest.fixture
def board():
    board = AlertBoard()
    failures.bind(board)
    yield board
    failures.bind(None)


def _keys(board: AlertBoard) -> set[str]:
    return {a.key.removeprefix("background_failure:") for a in board.items()}


class _Gone:
    """发送途中连接已被别处移掉, 然后发送失败."""

    def __init__(self, bus: EventBus) -> None:
        self.bus = bus

    async def accept(self) -> None:
        pass

    async def send_json(self, _payload: object) -> None:
        self.bus.disconnect(cast("WebSocket", self))
        raise RuntimeError("closed")


@pytest.mark.asyncio
async def test_broadcast_tolerates_a_connection_removed_elsewhere() -> None:
    bus = EventBus()
    await bus.connect(cast("WebSocket", _Gone(bus)))
    await bus.connect(cast("WebSocket", _Gone(bus)))

    await bus.broadcast(Event(type=EventType.LOG, data={}))

    assert bus.connection_count == 0


@pytest.mark.asyncio
async def test_crashed_background_task_is_reported(board: AlertBoard) -> None:
    async def boom() -> None:
        raise OSError("disk gone")

    task = asyncio.create_task(boom(), name="boom")
    await asyncio.wait({task})
    bootstrap._report_crash(task)

    assert _keys(board) == {"background_task:boom"}


@pytest.mark.asyncio
async def test_startup_background_jobs_report_failures(board: AlertBoard, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> int:
        raise OSError("database is locked")

    async def broken_sync(*_args: object) -> int:
        raise OSError("database is locked")

    monkeypatch.setattr(bootstrap, "sync_all_reparsed", broken_sync)
    monkeypatch.setattr(bootstrap.sources_runtime, "get_store", object)
    monkeypatch.setattr(bootstrap.lineage_runtime, "get_store", object)

    await bootstrap._fill_output_numbers(cast("Any", SimpleNamespace(fill_missing_numbers=broken)), Path("x.db"))
    await bootstrap._backfill_reparsed_raw(cast("Any", None))

    assert _keys(board) == {"startup:outputs_numbers", "startup:reparsed_backfill"}


def test_daily_backup_checks_report_failures(
    tmp_path: Path, board: AlertBoard, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = ConfigManager(cold=ColdSettings(data_dir=tmp_path), hot=HotSettings())

    async def broken_disk(*_args: object) -> None:
        raise OSError("no such volume")

    async def daily() -> None:
        await backup_janitor.run_daily_backup(config, cast("Any", _NoTasks()), AlertBoard())
        raise OSError("unexpected")

    slept = 0

    async def nap(_seconds: float) -> None:
        nonlocal slept
        slept += 1
        if slept > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(backup_janitor, "report_backup_disk", broken_disk)
    monkeypatch.setattr(backup_janitor, "daily_backup", lambda *_a, **_k: "not_due")
    monkeypatch.setattr(backup_janitor.asyncio, "sleep", nap)
    runner = CleanupRunner(tmp_path, lambda: cast("Any", None))
    monkeypatch.setattr(runner, "request", lambda **_kwargs: None)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(backup_janitor.run_backup_cleanup_daily(runner, daily))

    assert _keys(board) == {"backup_disk_check", "daily_backup_check"}


class _NoTasks:
    async def list_tasks(self, **_filters: object) -> list[object]:
        return []


def _client(tmp_path: Path, hot: HotSettings) -> TestClient:
    app = make_app(hot, tmp_path / "data", tmp_path / "logs", tmp_path / "files")
    return TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))


def test_watcher_that_does_not_start_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**_kwargs: object) -> None:
        raise OSError("inotify limit")

    monkeypatch.setattr(bootstrap, "WatcherService", broken)
    with _client(tmp_path, HotSettings()) as client:
        keys = {a.key for a in cast("Any", client.app).state.runtime.alerts.items()}
    assert "background_failure:startup:watcher_service" in keys


def test_failed_restart_of_unfinished_tasks_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def snapshot(_repo: object) -> frozenset[int]:
        return frozenset({1})

    async def summary(*_args: object) -> object:
        return SimpleNamespace(total=1, model_dump=lambda **_kwargs: {})

    async def broken(*_args: object) -> None:
        raise OSError("database is locked")

    monkeypatch.setattr(bootstrap, "snapshot_unfinished", snapshot)
    monkeypatch.setattr(bootstrap, "summarize_unfinished", summary)
    monkeypatch.setattr(bootstrap, "restart_unfinished", broken)
    hot = HotSettings.model_validate({"worker": {"resume_on_start": "restart"}})
    with _client(tmp_path, hot) as client:
        keys = {a.key for a in cast("Any", client.app).state.runtime.alerts.items()}
    assert "background_failure:startup:resume_restart" in keys


@pytest.mark.asyncio
async def test_image_upkeep_reads_the_current_settings_each_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = [HotSettings(), HotSettings()]
    used: list[HotSettings] = []

    async def scan(state: image_upkeep.UpkeepState, *_args: object) -> None:
        state.scanned = True

    async def queue(
        _repo: object, _store: object, config: HotSettings, _ids: object, state: image_upkeep.UpkeepState, _path: Path
    ) -> dict[str, int]:
        used.append(config)
        state.queued = len(used) == 2
        return {"films": 0}

    async def ids() -> set[int]:
        return set()

    monkeypatch.setattr(image_upkeep, "_scan", scan)
    monkeypatch.setattr(image_upkeep, "queue_batch", queue)
    monkeypatch.setattr(image_upkeep, "POLL_SECONDS", 0)

    await image_upkeep.run_image_upkeep(
        cast("Any", SimpleNamespace(live_metadata_ids=ids)),
        cast("Any", None),
        cast("Any", object()),
        lambda: settings[len(used)],
        tmp_path,
        delay=0,
    )

    assert [c is s for c, s in zip(used, settings, strict=True)] == [True, True]


@pytest.mark.parametrize(
    "address", ["http://***@example.invalid:99999/x", "http://***@example.invalid:port/x"], ids=["range", "text"]
)
def test_bad_port_with_a_placeholder_credential_is_a_settings_error(address: str) -> None:
    with pytest.raises(SecretConfigError, match="端口"):
        _restore_url(address, "http://u:p@example.invalid:8080/x")


@pytest.mark.asyncio(loop_scope="function")
async def test_list_task_ids_returns_only_the_asked_statuses(repo: Repository) -> None:
    queued = await repo.create_task(TaskType.REFRESH, {"library_id": 1})
    failed = await repo.create_task(TaskType.REFRESH, {"library_id": 2})
    assert queued.id is not None and failed.id is not None
    await repo.fail_task(failed.id, "x")

    assert await repo.list_task_ids((TaskStatus.QUEUED, TaskStatus.RUNNING)) == {queued.id}
