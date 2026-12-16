"""屏外守护: 假进程枚举与假 Win32, 不碰真实窗口."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.enums import ForumWindowMode
from amane.forum.offscreen import WindowInfo, guard_loop, guard_wanted, guarded, sweep_once

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.asyncio(loop_scope="function")

PROFILE = Path("C:/data/browser-profiles/forum-x999x")


class FakeOps:
    def __init__(self) -> None:
        # pid -> (命令行里的配置目录, 窗口列表)
        self.processes: dict[int, tuple[Path, list[WindowInfo]]] = {}
        self.moved: list[int] = []
        self.sweeps = 0

    def browser_pids(self, profile_dir: Path) -> set[int]:
        self.sweeps += 1
        return {pid for pid, (profile, _) in self.processes.items() if profile == profile_dir}

    def visible_windows(self, pids: set[int]) -> list[WindowInfo]:
        return [w for pid in pids for w in self.processes[pid][1]]

    def move_offscreen(self, handle: int) -> None:
        self.moved.append(handle)
        for _, windows in self.processes.values():
            for index, window in enumerate(windows):
                if window.handle == handle:
                    windows[index] = WindowInfo(handle, -32000, -32000)


def test_only_windows_of_this_profile_are_moved() -> None:
    ops = FakeOps()
    ops.processes = {
        1: (PROFILE, [WindowInfo(101, 100, 50)]),
        2: (Path("C:/data/browser-profiles/javlibrary"), [WindowInfo(202, 100, 50)]),  # 别的浏览器窗口
    }
    assert sweep_once(ops, PROFILE) == 1
    assert ops.moved == [101]


def test_window_already_offscreen_is_not_moved_again() -> None:
    ops = FakeOps()
    ops.processes = {
        1: (PROFILE, [WindowInfo(101, -32000, -32000), WindowInfo(102, -19000, 0), WindowInfo(103, -20001, 0)])
    }
    assert sweep_once(ops, PROFILE) == 1
    assert ops.moved == [102]
    assert sweep_once(ops, PROFILE) == 0  # 第二次不重复挪


def test_no_browser_process_no_window_scan() -> None:
    ops = FakeOps()
    assert sweep_once(ops, PROFILE) == 0 and ops.moved == []


@pytest.mark.parametrize(
    ("mode", "platform", "wanted"),
    [
        (ForumWindowMode.OFFSCREEN, "win32", True),
        (ForumWindowMode.VISIBLE, "win32", False),
        (ForumWindowMode.HEADLESS, "win32", False),
        (ForumWindowMode.OFFSCREEN, "linux", False),
        (ForumWindowMode.OFFSCREEN, "darwin", False),
    ],
)
def test_guard_wanted_only_offscreen_on_windows(mode: ForumWindowMode, platform: str, wanted: bool) -> None:
    assert guard_wanted(mode, platform) is wanted


def _browser(events: list[str]):
    @asynccontextmanager
    async def session() -> AsyncIterator[str]:
        events.append("open")
        try:
            yield "context"
        finally:
            events.append("close")

    return session()


async def test_guard_runs_while_browser_open_and_stops_after_close() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [WindowInfo(101, 100, 50)])}
    events: list[str] = []
    async with guarded(
        _browser(events), PROFILE, ForumWindowMode.OFFSCREEN, platform="win32", ops_factory=lambda: ops, interval=0.005
    ) as context:
        assert context == "context"
        for _ in range(200):
            if ops.moved:
                break
            await asyncio.sleep(0.005)
    assert ops.moved == [101]
    count = ops.sweeps
    await asyncio.sleep(0.05)
    assert ops.sweeps == count  # 浏览器关闭后守护停了
    assert events == ["open", "close"]


@pytest.mark.parametrize(
    ("mode", "platform"),
    [(ForumWindowMode.VISIBLE, "win32"), (ForumWindowMode.HEADLESS, "win32"), (ForumWindowMode.OFFSCREEN, "linux")],
)
async def test_guard_not_started_for_other_modes_or_platforms(mode: ForumWindowMode, platform: str) -> None:
    def boom() -> FakeOps:
        raise AssertionError("守护不该启动")

    events: list[str] = []
    async with guarded(_browser(events), PROFILE, mode, platform=platform, ops_factory=boom) as context:
        assert context == "context"
    assert events == ["open", "close"]


async def test_guard_loop_survives_errors_and_stops_on_cancel() -> None:
    class Flaky(FakeOps):
        def browser_pids(self, profile_dir: Path) -> set[int]:
            self.sweeps += 1
            if self.sweeps == 1:
                raise OSError("boom")
            return set()

    ops = Flaky()
    task = asyncio.create_task(guard_loop(ops, PROFILE, interval=0.005))
    for _ in range(200):
        if ops.sweeps >= 3:
            break
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ops.sweeps >= 3


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_real_win32_ops_smoke_without_matching_processes() -> None:
    from amane.forum.offscreen import Win32WindowOps

    ops = Win32WindowOps()
    assert ops.browser_pids(Path("C:/definitely/not/a/profile")) == set()
    assert ops.visible_windows(set()) == []  # 只枚举, 不碰任何窗口
