"""WatcherService 启动 / 热增删不阻塞事件循环 (假的慢 watcher)."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest

from amane.enums import LibraryAutomation
from amane.events import EventBus
from amane.scheduler.service import WatcherService
from amane.scheduler.watcher import FileWatcher

pytestmark = pytest.mark.asyncio(loop_scope="function")


class SlowWatch:
    """替换 ``FileWatcher.watch``: 阻塞到 ``release`` 被置位, 并记录调用顺序."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()
        self.calls: list[tuple[str, int]] = []
        real_watch = FileWatcher.watch
        real_unwatch = FileWatcher.unwatch
        outer = self

        def watch(watcher: FileWatcher, path: str, library_id: int, **kwargs: object) -> None:
            outer.entered.set()
            outer.release.wait(timeout=20)
            outer.calls.append(("watch", library_id))
            real_watch(watcher, path, library_id, **kwargs)  # type: ignore[arg-type]

        def unwatch(watcher: FileWatcher, library_id: int) -> None:
            outer.calls.append(("unwatch", library_id))
            real_unwatch(watcher, library_id)

        monkeypatch.setattr(FileWatcher, "watch", watch)
        monkeypatch.setattr(FileWatcher, "unwatch", unwatch)


@pytest.fixture
def service(repo) -> WatcherService:
    return WatcherService(repo, EventBus(), use_polling=True, check_interval=0.05, observer_timeout=0.1)


async def _wait_entered(slow: SlowWatch) -> None:
    deadline = time.monotonic() + 10
    while not slow.entered.is_set():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.01)


async def test_start_does_not_wait_for_slow_watch(service, repo, tmp_path: Path, monkeypatch) -> None:
    slow = SlowWatch(monkeypatch)
    lib = await repo.create_library(name="t", path=str(tmp_path), automation=LibraryAutomation.WATCH)
    assert lib.id is not None

    await asyncio.wait_for(service.start(), timeout=5)  # watch 仍被卡住, start 必须已返回
    assert service.is_running
    await _wait_entered(slow)
    # 事件循环没被占住
    ticks = 0
    for _ in range(5):
        await asyncio.sleep(0.01)
        ticks += 1
    assert ticks == 5
    assert service._debounce_task is None  # observer 还没起

    slow.release.set()
    await service.wait_native_ready()
    assert slow.calls == [("watch", lib.id)]
    assert service._watcher is not None
    assert service._watcher.is_running
    assert service._debounce_task is not None
    await service.stop()


async def test_stop_cancels_pending_init(service, repo, tmp_path: Path, monkeypatch) -> None:
    slow = SlowWatch(monkeypatch)
    await repo.create_library(name="a", path=str(tmp_path), automation=LibraryAutomation.WATCH)
    await service.start()
    await _wait_entered(slow)

    await asyncio.wait_for(service.stop(), timeout=5)  # 线程仍卡着, stop 不等它
    assert not service.is_running
    assert not service._native_tasks
    assert service._watcher is None

    slow.release.set()  # 线程放行后不应再起 observer / debounce
    await asyncio.sleep(0.2)
    assert service._debounce_task is None
    assert service._watcher is None


async def test_hot_add_during_init_is_queued_in_order(service, repo, tmp_path: Path, monkeypatch) -> None:
    slow = SlowWatch(monkeypatch)
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    lib1 = await repo.create_library(name="a", path=str(d1), automation=LibraryAutomation.WATCH)
    lib2 = await repo.create_library(name="b", path=str(d2), automation=LibraryAutomation.NONE)
    assert lib1.id is not None and lib2.id is not None
    await service.start()
    await _wait_entered(slow)

    # 初始化期间: 热添加 lib2, 再移除 lib1; 调用立即返回, 都排在初始化之后
    service.add_library(str(d2), lib2.id)
    service.remove_library(lib1.id)
    assert slow.calls == []

    slow.release.set()
    await service.wait_native_ready()
    assert slow.calls == [("watch", lib1.id), ("unwatch", lib2.id), ("watch", lib2.id), ("unwatch", lib1.id)]
    assert service._watcher is not None
    assert {h.library_id for h in service._watcher._handlers} == {lib2.id}
    await service.stop()


async def test_stop_cancels_queued_hot_add(service, repo, tmp_path: Path, monkeypatch) -> None:
    slow = SlowWatch(monkeypatch)
    lib = await repo.create_library(name="a", path=str(tmp_path), automation=LibraryAutomation.WATCH)
    await service.start()
    await _wait_entered(slow)
    service.add_library(str(tmp_path), lib.id + 100)
    assert len(service._native_tasks) == 2

    await asyncio.wait_for(service.stop(), timeout=5)
    assert not service._native_tasks
    slow.release.set()
    await asyncio.sleep(0.2)
    assert slow.calls == [("watch", lib.id)]  # 已在线程里的初始化跑完; 排队的热添加从未执行


def test_poll_interval_setting_defaults_and_bounds() -> None:
    """(fork) 轮询间隔默认 60 秒, 限 1~3600 秒."""
    import pytest
    from pydantic import ValidationError

    from amane.config.manager import WatcherConfig

    assert WatcherConfig().poll_interval_seconds == 60.0
    assert WatcherConfig(poll_interval_seconds=5).poll_interval_seconds == 5.0
    for bad in (0.5, 3601):
        with pytest.raises(ValidationError):
            WatcherConfig(poll_interval_seconds=bad)


def test_poll_interval_reaches_observer_only_in_polling_mode() -> None:
    """(fork) 轮询模式下观察器 timeout 取 ``poll_interval_seconds``; 原生模式保持默认 1 秒."""
    from amane.config.manager import WatcherConfig
    from amane.scheduler.watcher import watcher_observer_timeout

    assert watcher_observer_timeout(WatcherConfig(use_polling=True, poll_interval_seconds=60)) == 60.0
    assert watcher_observer_timeout(WatcherConfig(use_polling=True, poll_interval_seconds=7)) == 7.0
    assert watcher_observer_timeout(WatcherConfig(use_polling=False, poll_interval_seconds=60)) == 1.0
