"""屏外守护: 假进程枚举与假 Win32, 不碰真实窗口."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.enums import ForumWindowMode
from amane.forum import offscreen
from amane.forum.offscreen import (
    FAST_INTERVAL_S,
    NO_MATCH_WARN_S,
    PID_REFRESH_S,
    SLOW_INTERVAL_S,
    STABLE_SWEEPS,
    Guard,
    WindowInfo,
    cmdline_matches,
    guard_loop,
    guard_wanted,
    guarded,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

PROFILE = Path("C:/data/browser-profiles/forum-x999x").resolve()


class FakeOps:
    def __init__(self) -> None:
        # pid -> (命令行里的配置目录, 窗口列表)
        self.processes: dict[int, tuple[Path, list[WindowInfo]]] = {}
        self.moved: list[int] = []
        self.pid_calls = 0
        self.window_calls = 0

    def browser_pids(self, profile_dir: Path) -> set[int]:
        self.pid_calls += 1
        return {pid for pid, (profile, _) in self.processes.items() if profile == profile_dir}

    def visible_windows(self, pids: set[int]) -> list[WindowInfo]:
        self.window_calls += 1
        return [w for pid in pids for w in self.processes.get(pid, (PROFILE, []))[1]]

    def move_offscreen(self, handle: int) -> None:
        self.moved.append(handle)
        for _, windows in self.processes.values():
            for index, window in enumerate(windows):
                if window.handle == handle:
                    windows[index] = WindowInfo(handle, -32000, -32000)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_only_windows_of_this_profile_are_moved() -> None:
    ops = FakeOps()
    ops.processes = {
        1: (PROFILE, [WindowInfo(101, 100, 50)]),
        2: (Path("C:/data/browser-profiles/javlibrary"), [WindowInfo(202, 100, 50)]),  # 别的浏览器窗口
    }
    Guard(ops, PROFILE, Clock()).sweep()
    assert ops.moved == [101]


def test_window_already_offscreen_is_not_moved_again() -> None:
    ops = FakeOps()
    ops.processes = {
        1: (PROFILE, [WindowInfo(101, -32000, -32000), WindowInfo(102, -19000, 0), WindowInfo(103, -20001, 0)])
    }
    guard = Guard(ops, PROFILE, Clock())
    guard.sweep()
    assert ops.moved == [102]
    guard.sweep()
    assert ops.moved == [102]  # 第二次不重复挪


def test_no_browser_process_means_no_window_scan() -> None:
    ops = FakeOps()
    Guard(ops, PROFILE, Clock()).sweep()
    assert ops.window_calls == 0 and ops.moved == []


def test_pids_are_cached_and_refreshed_only_when_due() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [WindowInfo(101, -32000, -32000)])}
    clock = Clock()
    guard = Guard(ops, PROFILE, clock)
    for _ in range(30):
        clock.now += FAST_INTERVAL_S
        guard.sweep()
    # 30 次扫描 (约 2.4 秒) 只枚举了一次进程, 窗口扫描每次都跑
    assert ops.pid_calls == 1
    assert ops.window_calls == 30
    clock.now += PID_REFRESH_S
    guard.sweep()
    assert ops.pid_calls == 2


def test_startup_without_windows_retries_fast_then_backs_off() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [])}  # 进程在, 窗口还没出现
    clock = Clock()
    guard = Guard(ops, PROFILE, clock)
    assert guard.sweep() == FAST_INTERVAL_S
    clock.now = offscreen.STARTUP_WINDOW_S + 1
    assert guard.sweep() == SLOW_INTERVAL_S  # 头几秒过了: 别每 80 ms 枚举一次进程
    ops.processes[1][1].append(WindowInfo(101, 0, 0))  # 窗口出现了
    clock.now += SLOW_INTERVAL_S
    guard.sweep()
    assert ops.moved == [101]


def test_interval_relaxes_when_stable_and_returns_to_fast_for_new_window() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [WindowInfo(101, -32000, -32000)])}
    clock = Clock()
    guard = Guard(ops, PROFILE, clock)
    delays = [guard.sweep() for _ in range(STABLE_SWEEPS + 1)]
    assert delays[0] == FAST_INTERVAL_S
    assert delays[-1] == SLOW_INTERVAL_S
    ops.processes[1][1].append(WindowInfo(102, 50, 50))  # 稳定后又冒出屏内窗口 (弹出页)
    assert guard.sweep() == FAST_INTERVAL_S
    assert ops.moved == [102]


def test_warns_once_when_no_process_matches_for_a_long_time() -> None:
    from structlog.testing import capture_logs

    ops = FakeOps()
    clock = Clock()
    guard = Guard(ops, PROFILE, clock)
    with capture_logs() as logs:
        guard.sweep()
        clock.now = NO_MATCH_WARN_S + 1
        guard.sweep()
        guard.sweep()
    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert len(warnings) == 1
    assert warnings[0]["matches"] == 0
    assert str(PROFILE) not in str(warnings[0])


def test_first_error_is_a_warning_later_ones_are_debug() -> None:
    from structlog.testing import capture_logs

    guard = Guard(FakeOps(), PROFILE, Clock())
    with capture_logs() as logs:
        guard.note_error(OSError("boom"))
        guard.note_error(OSError("boom"))
    assert [entry["log_level"] for entry in logs] == ["warning", "debug"]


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


@pytest.mark.parametrize(
    ("cmdline", "expected"),
    [
        (["camoufox.exe", "-profile", "C:\\data\\browser-profiles\\forum-x999x"], True),
        (["camoufox.exe", "-profile", "c:/DATA/Browser-Profiles/FORUM-X999X"], True),  # 大小写与斜杠
        ('camoufox.exe -profile "C:\\data\\browser-profiles\\forum-x999x" -no-remote', True),
        ("camoufox.exe --user-data-dir=C:\\data\\browser-profiles\\forum-x999x", True),
        ("camoufox.exe -profile C:\\data\\browser-profiles\\forum-x999x\\cache", True),  # 配置目录里的子路径
        ("camoufox.exe -profile C:\\data\\browser-profiles\\forum-x999x-old", False),  # 同前缀的别的目录
        ("camoufox.exe -profile C:\\data\\browser-profiles\\forum-x999x2", False),
        ("camoufox.exe -profile C:\\other\\data\\browser-profiles\\forum-x999x", False),
        ("camoufox.exe -profile C:\\data\\browser-profiles\\javlibrary", False),
        ("", False),
    ],
)
def test_cmdline_matches_on_path_boundaries(cmdline: str | list[str], expected: bool) -> None:
    # 用 Windows 写法的字面路径: 在 Linux 上 Path("C:/...").resolve() 会变成相对路径拼接
    assert cmdline_matches("C:/data/browser-profiles/forum-x999x", cmdline) is expected


def test_cmdline_matches_ignores_trailing_separator_of_profile() -> None:
    assert cmdline_matches(
        "C:/data/browser-profiles/forum-x999x/", "x -profile C:\\data\\browser-profiles\\forum-x999x"
    )


def _browser(events: list[str]):
    @asynccontextmanager
    async def session() -> AsyncIterator[str]:
        events.append("open")
        try:
            yield "context"
        finally:
            events.append("close")

    return session()


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_runs_while_browser_open_and_stops_after_close() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [WindowInfo(101, 100, 50)])}
    events: list[str] = []
    async with guarded(
        _browser(events), PROFILE, ForumWindowMode.OFFSCREEN, platform="win32", ops_factory=lambda: ops, scale=0.05
    ) as context:
        assert context == "context"
        for _ in range(200):
            if ops.moved:
                break
            await asyncio.sleep(0.005)
    assert ops.moved == [101]
    await asyncio.sleep(0.05)  # 取消时线程里那次扫描还会跑完: 等计数稳定后再比
    count = ops.window_calls
    await asyncio.sleep(0.1)
    assert ops.window_calls == count  # 浏览器关闭后守护停了
    assert events == ["open", "close"]


@pytest.mark.asyncio(loop_scope="function")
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


@pytest.mark.asyncio(loop_scope="function")
async def test_ops_factory_failure_degrades_without_guard_and_warns() -> None:
    from structlog.testing import capture_logs

    def broken() -> FakeOps:
        raise OSError("no user32")

    events: list[str] = []
    with capture_logs() as logs:
        async with guarded(
            _browser(events), PROFILE, ForumWindowMode.OFFSCREEN, platform="win32", ops_factory=broken
        ) as context:
            assert context == "context"
    assert events == ["open", "close"]
    assert [entry["log_level"] for entry in logs] == ["warning"]


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_loop_survives_errors_and_stops_on_cancel() -> None:
    class Flaky(FakeOps):
        def browser_pids(self, profile_dir: Path) -> set[int]:
            self.pid_calls += 1
            if self.pid_calls == 1:
                raise OSError("boom")
            return set()

    ops = Flaky()
    task = asyncio.create_task(guard_loop(ops, PROFILE, scale=0.05))
    for _ in range(300):
        if ops.pid_calls >= 3:
            break
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ops.pid_calls >= 3


@pytest.mark.asyncio(loop_scope="function")
async def test_cancelling_the_outer_task_is_not_swallowed_by_guard_shutdown() -> None:
    ops = FakeOps()
    entered = asyncio.Event()

    async def run() -> None:
        async with guarded(
            _browser([]), PROFILE, ForumWindowMode.OFFSCREEN, platform="win32", ops_factory=lambda: ops, scale=0.05
        ):
            entered.set()
            await asyncio.sleep(10)

    task = asyncio.create_task(run())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_real_win32_ops_smoke_without_matching_processes() -> None:
    from amane.forum.offscreen import Win32WindowOps

    ops = Win32WindowOps()
    assert ops.browser_pids(Path("C:/definitely/not/a/profile")) == set()
    assert ops.visible_windows(set()) == []  # 只枚举, 不碰任何窗口


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")
def test_window_placement_struct_has_the_documented_size() -> None:
    from amane.forum.offscreen import Win32WindowOps

    ops = Win32WindowOps()
    assert ops._ctypes.sizeof(ops._placement_type) == 44


def test_relative_profile_dir_is_resolved_before_matching(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    seen: list[Path] = []

    class Recording(FakeOps):
        def browser_pids(self, profile_dir: Path) -> set[int]:
            seen.append(profile_dir)
            return set()

    Guard(Recording(), Path("data/browser-profiles/forum-x999x"), Clock()).sweep()
    absolute = (tmp_path / "data" / "browser-profiles" / "forum-x999x").resolve()
    assert seen == [absolute]
    assert cmdline_matches(seen[0], ["camoufox.exe", f"--user-data-dir={absolute}"])


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_loop_error_uses_the_slow_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(FakeOps):
        def browser_pids(self, profile_dir: Path) -> set[int]:
            raise OSError("boom")

    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr("amane.forum.offscreen.asyncio.sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await guard_loop(Broken(), PROFILE)
    assert delays == [SLOW_INTERVAL_S] and SLOW_INTERVAL_S == 0.25
