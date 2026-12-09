"""WatchSuspension: 暂停期间目录下的路径被忽略, 退出后按宽限期恢复, 嵌套 / 重叠计数."""

import asyncio
from pathlib import Path

import pytest

from amane.library.watch_suspension import WatchSuspension


@pytest.mark.asyncio(loop_scope="function")
async def test_suspend_and_release(tmp_path: Path) -> None:
    s = WatchSuspension()
    root = str(tmp_path / "lib")
    assert not s.is_suspended(root + "/a.mp4")
    async with s.suspend([root], grace=0):
        assert s.is_suspended(root + "/sub/a.mp4")
        assert not s.is_suspended(str(tmp_path / "other" / "a.mp4"))
        async with s.suspend([root], grace=0):
            pass
        assert s.is_suspended(root + "/a.mp4")  # 内层退出不影响外层
    assert not s.active


@pytest.mark.asyncio(loop_scope="function")
async def test_grace_keeps_suspension_briefly(tmp_path: Path) -> None:
    s = WatchSuspension()
    root = str(tmp_path / "lib")
    async with s.suspend([root], grace=0.05):
        pass
    assert s.is_suspended(root + "/a.mp4")
    await asyncio.sleep(0.15)
    assert not s.active
