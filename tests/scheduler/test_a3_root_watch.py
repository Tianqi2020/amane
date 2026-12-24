"""(fork) 库目录打不开进告警栏; 启动后只登记上次关闭之后才出现的文件."""

import asyncio
from pathlib import Path

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db import Repository
from amane.db.models import Library
from amane.events import EventBus
from amane.scheduler.service import WatcherService


@pytest.mark.asyncio(loop_scope="function")
async def test_unreachable_root_is_alerted_then_cleared(repo: Repository, tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "lib"
    await repo.create_library(name="甲", path=str(root))
    board = AlertBoard()
    failures.bind(board)
    real_sleep = asyncio.sleep
    monkeypatch.setattr("amane.scheduler.root_watch.asyncio.sleep", lambda _seconds: real_sleep(0.01))
    service = WatcherService(repo, EventBus())
    await service.start()
    try:
        for expected in (1, 0):
            for _ in range(200):
                if len(board.items()) == expected:
                    break
                await real_sleep(0.02)
            assert len(board.items()) == expected
            root.mkdir(exist_ok=True)
    finally:
        await service.stop()
        failures.bind(None)


async def _start(repo: Repository, data: Path, library: Library) -> None:
    """一次启动时的补扫 (新服务实例)."""
    await WatcherService(repo, EventBus(), manifest_dir=data).catch_up([library])


async def _names(repo: Repository) -> list[str]:
    return sorted(Path(f.path).name for f in await repo.list_media_files(limit=None))


async def _library(repo: Repository, root: Path) -> Library:
    root.mkdir(exist_ok=True)
    return await repo.create_library(name="甲", path=str(root))


def _video(root: Path, name: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"0")
    return path


@pytest.mark.asyncio(loop_scope="function")
async def test_only_files_that_appeared_while_stopped_are_registered(repo: Repository, tmp_path: Path) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "ABC-001.mp4")
    await _start(repo, data, library)
    assert await _names(repo) == []  # 第一次只记清单
    _video(root, "ABC-002.mp4")
    await _start(repo, data, library)
    assert await _names(repo) == ["ABC-002.mp4"]


@pytest.mark.asyncio(loop_scope="function")
async def test_deleted_record_with_file_kept_does_not_come_back(repo: Repository, tmp_path: Path) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "ABC-001.mp4")
    await _start(repo, data, library)
    _video(root, "ABC-002.mp4")
    await _start(repo, data, library)
    for row in await repo.list_media_files(limit=None):
        assert row.id is not None
        await repo.delete_media_file(row.id)
    await _start(repo, data, library)
    assert await _names(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_record_registered_while_running_is_remembered(repo: Repository, tmp_path: Path) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "seed/SEED-000.mp4")  # 空目录第一次不记清单
    await _start(repo, data, library)
    path = _video(root, "ABC-001.mp4")
    assert library.id is not None
    row = await repo.create_media_file(library_id=library.id, path=str(path))
    service = WatcherService(repo, EventBus(), manifest_dir=data)
    assert service._catch_up is not None
    await service._catch_up.remember(library.id)
    assert row.id is not None
    await repo.delete_media_file(row.id)
    await _start(repo, data, library)
    assert await _names(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_offline_parts_keep_the_old_listing(repo: Repository, tmp_path: Path) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "sub/ABC-001.mp4")
    await _start(repo, data, library)
    (root / "sub").rename(tmp_path / "away")  # 掉线: 库目录露出来是空的
    await _start(repo, data, library)
    (tmp_path / "away").rename(root / "sub")
    await _start(repo, data, library)
    assert await _names(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_unreadable_folder_keeps_the_old_listing(repo: Repository, tmp_path: Path) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    old = _video(root, "sub/ABC-001.mp4")
    await _start(repo, data, library)
    from amane.scheduler.catch_up import Listing

    service = WatcherService(repo, EventBus(), manifest_dir=data)
    assert service._catch_up is not None and library.id is not None
    scan = service._scan_for(library)
    await service._catch_up.observe(library.id, str(root), Listing([], [str(root / "sub")], False), scan)
    await _start(repo, data, library)
    assert old.exists() and await _names(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_held_number_is_skipped_until_released(repo: Repository, tmp_path: Path, monkeypatch) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "seed/SEED-000.mp4")  # 空目录第一次不记清单
    await _start(repo, data, library)
    _video(root, "ABC-001.mp4")
    held = {"on": True}

    async def is_held(_repo: Repository, _number: str | None) -> bool:
        return held["on"]

    monkeypatch.setattr(Repository, "is_held", is_held)
    await _start(repo, data, library)
    assert await _names(repo) == []
    held["on"] = False
    await _start(repo, data, library)
    assert await _names(repo) == ["ABC-001.mp4"]


@pytest.mark.asyncio(loop_scope="function")
async def test_polling_watcher_shares_its_own_walk(repo: Repository, tmp_path: Path) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "seed/SEED-000.mp4")  # 空目录第一次不记清单
    await _start(repo, data, library)
    _video(root, "ABC-001.mp4")
    service = WatcherService(repo, EventBus(), use_polling=True, observer_timeout=60, manifest_dir=data)
    await service.start()
    try:
        for _ in range(100):
            if await _names(repo):
                break
            await asyncio.sleep(0.1)
        assert await _names(repo) == ["ABC-001.mp4"]
    finally:
        await service.stop()


@pytest.mark.asyncio(loop_scope="function")
async def test_folder_never_listed_is_recorded_not_registered(repo: Repository, tmp_path: Path) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "sub/ABC-001.mp4")
    from amane.scheduler.catch_up import Listing

    service = WatcherService(repo, EventBus(), manifest_dir=data)
    assert service._catch_up is not None and library.id is not None
    scan = service._scan_for(library)
    await service._catch_up.observe(library.id, str(root), Listing([], [str(root / "sub")], False), scan)
    await _start(repo, data, library)
    assert await _names(repo) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_discarded_folder_is_skipped(repo: Repository, tmp_path: Path, monkeypatch) -> None:
    root, data = tmp_path / "lib", tmp_path / "data"
    library = await _library(repo, root)
    _video(root, "seed/SEED-000.mp4")  # 空目录第一次不记清单
    await _start(repo, data, library)
    _video(root, "gone/ABC-001.mp4")

    async def discarded(_repo: Repository) -> list[str]:
        return [str(root / "gone")]

    monkeypatch.setattr(Repository, "list_discarded_video_dirs", discarded)
    await _start(repo, data, library)
    assert await _names(repo) == []
