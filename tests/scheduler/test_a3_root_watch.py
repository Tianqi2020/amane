"""(fork) 库目录打不开进告警栏; 停机期间放进来的文件启动后补登记."""

from pathlib import Path

import pytest

from amane import failures
from amane.app.alerts import AlertBoard
from amane.db import Repository
from amane.events import EventBus
from amane.scheduler.root_watch import THRESHOLD, check_roots
from amane.scheduler.service import WatcherService


@pytest.mark.asyncio(loop_scope="function")
async def test_unreachable_root_is_alerted_then_cleared(repo: Repository, tmp_path: Path) -> None:
    root = tmp_path / "lib"
    await repo.create_library(name="甲", path=str(root))
    board = AlertBoard()
    failures.bind(board)
    try:
        for _ in range(THRESHOLD):
            await check_roots(repo)
        assert len(board.items()) == 1
        root.mkdir()
        await check_roots(repo)
        assert not board.items()
    finally:
        failures.bind(None)


@pytest.mark.asyncio(loop_scope="function")
async def test_catch_up_registers_files_added_while_stopped(repo: Repository, tmp_path: Path) -> None:
    (tmp_path / "ABC-001.mp4").write_bytes(b"0")
    library = await repo.create_library(name="甲", path=str(tmp_path))
    service = WatcherService(repo, EventBus())
    await service.catch_up([library])
    await service.catch_up([library])
    assert [Path(f.path).name for f in await repo.list_media_files(limit=None)] == ["ABC-001.mp4"]
