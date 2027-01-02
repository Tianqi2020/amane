"""屏外守护: 假进程枚举与假 Win32, 不碰真实窗口."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import pytest

from amane.config.manager import ForumConfig
from amane.enums import ForumWindowMode
from amane.forum import offscreen
from amane.forum.offscreen import (
    FAST_INTERVAL_S,
    NO_MATCH_WARN_S,
    PID_REFRESH_S,
    SLOW_INTERVAL_S,
    STABLE_SWEEPS,
    Guard,
    GuardThread,
    WindowGate,
    WindowInfo,
    cmdline_matches,
    corner_position,
    guard_wanted,
    guarded,
)
from tests.helpers import LOAD_TOLERANT_TIMEOUT, wait_for, wait_until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

PROFILE = Path("C:/data/browser-profiles/forum-x999x").resolve()


def win(handle: int, left: int, top: int, width: int = 800, height: int = 600, maximized: bool = False) -> WindowInfo:
    return WindowInfo(handle, left, top, left + width, top + height, maximized)


class FakeOps:
    def __init__(self) -> None:
        self.virtual_left = 0
        self.virtual_right = 1920
        self.stuck: set[int] = set()  # 挪不走的窗口
        self.foreground: tuple[int, int] = (9001, 4242)  # 用户的窗口 (进程 4242)
        # pid -> (命令行里的配置目录, 窗口列表)
        self.processes: dict[int, tuple[Path, list[WindowInfo]]] = {}
        self.moved: list[int] = []
        self.cornered: list[int] = []
        self.area: tuple[int, int, int, int] | None = (0, 0, 1920, 1080)
        self.corner_stuck: set[int] = set()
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
        if handle in self.stuck:
            return
        for _, windows in self.processes.values():
            for index, window in enumerate(windows):
                if window.handle == handle:
                    windows[index] = win(handle, -32000, -32000, window.right - window.left, window.bottom - window.top)

    def window_info(self, handle: int) -> WindowInfo | None:
        for _, windows in self.processes.values():
            for window in windows:
                if window.handle == handle:
                    return window
        return None

    def virtual_screen_bounds(self) -> tuple[int, int]:
        return self.virtual_left, self.virtual_right

    def foreground_window(self) -> tuple[int, int]:
        return self.foreground

    def work_area(self) -> tuple[int, int, int, int] | None:
        return self.area

    def move_to_corner(self, handle: int) -> None:
        self.cornered.append(handle)
        if handle in self.corner_stuck:
            return
        for _, windows in self.processes.values():
            for index, window in enumerate(windows):
                if window.handle == handle:
                    windows[index] = win(handle, 1240, 560, 680, 520)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_only_windows_of_this_profile_are_moved() -> None:
    ops = FakeOps()
    ops.processes = {
        1: (PROFILE, [win(101, 100, 50)]),
        2: (Path("C:/data/browser-profiles/javlibrary"), [win(202, 100, 50)]),  # 别的浏览器窗口
    }
    Guard(ops, PROFILE, Clock()).sweep()
    assert ops.moved == [101]


def test_window_already_offscreen_is_not_moved_again() -> None:
    ops = FakeOps()
    ops.processes = {
        1: (
            PROFILE,
            [
                win(101, -32000, -32000),
                win(102, -500, 0),  # 右边缘 300 > 0: 还有一部分在屏内
                win(103, -801, 0),  # 右边缘 -1: 完全在左边
                win(104, 1920, 0),  # 左边缘 >= 虚拟屏幕最右边: 在右边屏外
                win(105, 1919, 0),
            ],
        )
    }
    guard = Guard(ops, PROFILE, Clock())
    guard.sweep()
    assert ops.moved == [102, 105]
    guard.sweep()
    assert ops.moved == [102, 105]  # 第二次不重复挪


def test_offscreen_judgement_uses_virtual_screen_extent() -> None:
    from amane.forum.offscreen import is_offscreen

    assert is_offscreen(win(1, -800, 0), (0, 1920))  # 右边缘正好 0
    assert not is_offscreen(win(1, -799, 0), (0, 1920))
    assert is_offscreen(win(1, 3000, 0), (0, 2560))  # 两块屏: 在第二块右边
    assert not is_offscreen(win(1, 2000, 0), (0, 3840))  # 在第二块屏上, 不能算屏外
    # 主屏左边还有一块屏: 虚拟屏幕从 -1920 开始, 那块屏上的窗口不算屏外
    assert not is_offscreen(win(1, -1500, 0), (-1920, 1920))
    assert is_offscreen(win(1, -32000, -32000), (-1920, 1920))


def test_move_failure_warns_once_and_backs_off() -> None:
    from structlog.testing import capture_logs

    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 100, 50)])}
    ops.stuck = {101}
    clock = Clock()
    guard = Guard(ops, PROFILE, clock)
    with capture_logs() as logs:
        guard.sweep()  # 第一次: 挪, 核对发现还在屏内
        assert ops.moved == [101]
        clock.now += FAST_INTERVAL_S
        guard.sweep()  # 退避期内不再调
        assert ops.moved == [101]
        clock.now += offscreen.MOVE_RETRY_S
        guard.sweep()  # 第一次退避到期: 重试 (间隔翻倍到 1.0)
        assert ops.moved == [101, 101]
        clock.now += offscreen.MOVE_RETRY_S
        guard.sweep()
        assert ops.moved == [101, 101]
        clock.now += offscreen.MOVE_RETRY_S
        guard.sweep()
        assert ops.moved == [101, 101, 101]
        for _ in range(10):
            clock.now += offscreen.MOVE_RETRY_MAX_S
            guard.sweep()
    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert [entry["event"] for entry in warnings] == ["forum offscreen guard could not move window"]
    assert warnings[0]["left"] == 100 and warnings[0]["right"] == 900
    assert "title" not in warnings[0]


def test_move_failure_recovers_when_window_finally_moves() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 100, 50)])}
    ops.stuck = {101}
    clock = Clock()
    guard = Guard(ops, PROFILE, clock)
    guard.sweep()
    ops.stuck.clear()
    clock.now += offscreen.MOVE_RETRY_S
    guard.sweep()
    assert ops.processes[1][1][0].left == -32000
    assert guard.move_retry == {}


def test_browser_taking_foreground_is_only_logged_once_and_never_restored() -> None:
    from structlog.testing import capture_logs

    ops = FakeOps()
    ops.processes = {7: (PROFILE, [win(101, -32000, -32000)])}
    guard = Guard(ops, PROFILE, Clock())
    with capture_logs() as logs:
        guard.sweep()
        ops.foreground = (101, 7)  # 浏览器抢了前台
        guard.sweep()
        guard.sweep()
    infos = [entry for entry in logs if entry["log_level"] == "info"]
    assert [entry["event"] for entry in infos] == ["forum browser took the foreground"]
    assert ops.foreground == (101, 7)  # 不还焦点
    assert not hasattr(offscreen.Win32WindowOps, "restore_foreground")


def test_hold_keeps_window_in_place_then_release_moves_it_offscreen() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 1240, 560, 680, 520)])}  # 启动时就在角落
    gate = WindowGate()  # 一开始是保持
    guard = Guard(ops, PROFILE, Clock(), gate)
    for _ in range(5):
        guard.sweep()
    assert ops.moved == [] and ops.cornered == []  # 保持期间不挪
    gate.release()
    guard.sweep()
    assert ops.moved == [101]
    assert ops.processes[1][1][0].left == -32000


def test_hold_again_moves_window_back_to_corner_then_release_moves_it_away() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, -32000, -32000)])}  # 已经在屏外 (通过验证之后)
    gate = WindowGate(held=False)
    guard = Guard(ops, PROFILE, Clock(), gate)
    guard.sweep()
    assert ops.moved == [] and ops.cornered == []
    gate.hold()  # 又出现验证页
    guard.sweep()
    assert ops.cornered == [101] and ops.processes[1][1][0].left == 1240
    guard.sweep()
    assert ops.cornered == [101]  # 到位了不重复挪
    gate.release()
    guard.sweep()
    assert ops.moved == [101] and ops.processes[1][1][0].left == -32000


def test_corner_move_failure_warns_once_and_backs_off() -> None:
    from structlog.testing import capture_logs

    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, -32000, -32000)])}
    ops.corner_stuck = {101}
    clock = Clock()
    guard = Guard(ops, PROFILE, clock, WindowGate())
    with capture_logs() as logs:
        guard.sweep()
        clock.now += FAST_INTERVAL_S
        guard.sweep()  # 退避期内不再调
        assert ops.cornered == [101]
        clock.now += offscreen.MOVE_RETRY_S
        guard.sweep()
        assert ops.cornered == [101, 101]
    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert len(warnings) == 1 and warnings[0]["to"] == "corner"


@pytest.mark.parametrize(
    ("work_area", "expected"),
    [
        ((0, 0, 1920, 1040), (1240, 520)),  # 任务栏在下面
        ((48, 0, 1920, 1080), (1240, 560)),  # 任务栏在左边: 工作区从 48 开始
        ((0, 40, 2560, 1440), (1880, 920)),  # 任务栏在上面
        ((-1920, 0, 0, 1040), (-680, 520)),  # 主屏不在原点
        ((0, 0, 600, 400), (0, 0)),  # 工作区比窗口小: 贴左上
    ],
)
def test_corner_position_follows_work_area(work_area: tuple[int, int, int, int], expected: tuple[int, int]) -> None:
    assert corner_position(work_area) == expected


def test_no_browser_process_means_no_window_scan() -> None:
    ops = FakeOps()
    Guard(ops, PROFILE, Clock()).sweep()
    assert ops.window_calls == 0 and ops.moved == []


def test_pids_are_cached_and_refreshed_only_when_due() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, -32000, -32000)])}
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
    ops.processes[1][1].append(win(101, 0, 0))  # 窗口出现了
    clock.now += SLOW_INTERVAL_S
    guard.sweep()
    assert ops.moved == [101]


def test_interval_relaxes_when_stable_and_returns_to_fast_for_new_window() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, -32000, -32000)])}
    clock = Clock()
    guard = Guard(ops, PROFILE, clock)
    delays = [guard.sweep() for _ in range(STABLE_SWEEPS + 1)]
    assert delays[0] == FAST_INTERVAL_S
    assert delays[-1] == SLOW_INTERVAL_S
    ops.processes[1][1].append(win(102, 50, 50))  # 稳定后又冒出屏内窗口 (弹出页)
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
async def test_guard_starts_before_browser_and_stops_after_close() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 100, 50)])}
    events: list[str] = []
    seen_at_open: list[int] = []

    @asynccontextmanager
    async def slow_browser() -> AsyncIterator[str]:
        # 浏览器启动期间 (还没进入 with 体) 守护就该已经在扫: 窗口在启动期间已被挪走
        await wait_until(lambda: ops.moved)
        seen_at_open.extend(ops.moved)
        events.append("open")
        try:
            yield "context"
        finally:
            events.append("close")

    async with guarded(
        slow_browser(), PROFILE, ForumWindowMode.OFFSCREEN, platform="win32", ops_factory=lambda: ops, scale=0.05
    ) as context:
        assert context == "context"
    assert seen_at_open == [101]
    assert ops.moved == [101]
    count = ops.window_calls
    await asyncio.sleep(0.1)
    assert ops.window_calls == count  # 浏览器关闭后守护停了
    assert events == ["open", "close"]
    assert not any(t.name == "forum-offscreen-guard" and t.is_alive() for t in threading.enumerate())


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_scans_while_event_loop_is_blocked() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 100, 50)])}
    async with guarded(
        _browser([]), PROFILE, ForumWindowMode.OFFSCREEN, platform="win32", ops_factory=lambda: ops, scale=0.05
    ):
        deadline = time.monotonic() + LOAD_TOLERANT_TIMEOUT
        while not ops.moved and time.monotonic() < deadline:
            time.sleep(0.01)  # noqa: ASYNC251 事件循环被占住: 守护在自己的线程里照样扫
        assert ops.moved == [101]


@pytest.mark.asyncio(loop_scope="function")
async def test_guard_stops_when_browser_start_fails() -> None:
    ops = FakeOps()

    @asynccontextmanager
    async def failing() -> AsyncIterator[str]:
        raise RuntimeError("no display")
        yield "never"

    with pytest.raises(RuntimeError):
        async with guarded(
            failing(), PROFILE, ForumWindowMode.OFFSCREEN, platform="win32", ops_factory=lambda: ops, scale=0.05
        ):
            pass
    assert not any(t.name == "forum-offscreen-guard" and t.is_alive() for t in threading.enumerate())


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


def test_guard_thread_survives_errors_and_stops_on_event() -> None:
    class Flaky(FakeOps):
        def browser_pids(self, profile_dir: Path) -> set[int]:
            self.pid_calls += 1
            if self.pid_calls == 1:
                raise OSError("boom")
            return set()

    ops = Flaky()
    thread = GuardThread(ops, PROFILE, scale=0.05)
    thread.start()
    wait_for(lambda: ops.pid_calls >= 3, interval=0.005)
    thread.stop()
    assert ops.pid_calls >= 3
    assert not thread._thread.is_alive()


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


def test_guard_thread_error_uses_the_slow_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(FakeOps):
        def browser_pids(self, profile_dir: Path) -> set[int]:
            raise OSError("boom")

    waits: list[float] = []
    thread = GuardThread(Broken(), PROFILE)

    def fake_wait(timeout: float | None = None) -> bool:
        waits.append(timeout or 0.0)
        return True

    monkeypatch.setattr(thread._stop, "wait", fake_wait)
    thread._run()
    assert waits == [SLOW_INTERVAL_S] and SLOW_INTERVAL_S == 0.25


@pytest.mark.asyncio(loop_scope="function")
async def test_guarded_holds_until_gate_is_released() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 1240, 560, 680, 520)])}
    gate = WindowGate()
    async with guarded(
        _browser([]),
        PROFILE,
        ForumWindowMode.OFFSCREEN,
        platform="win32",
        ops_factory=lambda: ops,
        scale=0.05,
        gate=gate,
    ):
        await wait_until(lambda: ops.window_calls >= 3)  # 扫过几轮了
        assert ops.moved == []  # 保持期间守护在扫但不挪
        gate.release()
        await wait_until(lambda: ops.moved)
        assert ops.moved == [101]


def test_hold_moves_main_window_back_when_maximized_or_far_from_corner_but_not_popups() -> None:
    ops = FakeOps()
    main = win(101, 100, 100, 680, 520)  # 偏离角落 (目标 1240, 560)
    popup = win(102, 300, 300, 200, 100)  # 弹出层 (面积小): 不动
    ops.processes = {1: (PROFILE, [main, popup])}
    guard = Guard(ops, PROFILE, Clock(), WindowGate())
    guard.sweep()
    assert ops.cornered == [101]
    assert ops.processes[1][1][1] == popup
    ops.processes = {1: (PROFILE, [win(101, 1240, 560, 680, 520, maximized=True)])}  # 最大化的主窗口
    guard.sweep()
    assert ops.cornered == [101, 101]
    guard.sweep()
    assert ops.cornered == [101, 101]  # 到位后不再挪


def test_hold_moves_window_larger_than_work_area_back_to_corner() -> None:
    """比工作区大的主窗口 (小屏上按屏外尺寸放过) 贴左上时 ``corner_position`` 也是左上, 仍要挪 (改回角落尺寸)."""
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 0, 0, 2000, 1200)])}
    guard = Guard(ops, PROFILE, Clock(), WindowGate())
    guard.sweep()
    assert ops.cornered == [101]


def test_hold_tolerates_small_deviation_and_unknown_work_area() -> None:
    ops = FakeOps()
    ops.processes = {1: (PROFILE, [win(101, 1240 - 30, 560 + 30, 680, 520)])}
    guard = Guard(ops, PROFILE, Clock(), WindowGate())
    guard.sweep()
    assert ops.cornered == []  # 在容差内
    ops.area = None
    ops.processes = {1: (PROFILE, [win(101, 10, 10, 680, 520)])}
    guard.sweep()
    assert ops.cornered == []  # 读不到工作区: 不判偏离


def _blocker(
    mode: ForumWindowMode = ForumWindowMode.OFFSCREEN,
    minutes: int = 10,
    *,
    platform: str = "win32",
    idle: float | None = 3600.0,
    state: Literal["ok", "locked", "busy"] = "ok",
):
    from amane.forum.offscreen import launch_blocker

    return launch_blocker(mode, minutes, platform=platform, idle_seconds=lambda: idle, state=lambda: state)


def test_launch_blocker_decisions() -> None:
    from amane.forum.errors import StopReason

    assert _blocker() is None
    assert _blocker(idle=599.0) is StopReason.USER_ACTIVE
    assert _blocker(idle=600.0) is None
    assert _blocker(state="locked") is StopReason.SCREEN_LOCKED
    assert _blocker(state="locked", idle=0.0) is StopReason.SCREEN_LOCKED  # 锁屏优先
    assert _blocker(state="busy") is StopReason.USER_ACTIVE  # 全屏 / 演示模式
    assert _blocker(idle=None) is StopReason.USER_ACTIVE  # 读不到空闲时长: 不放行


def test_zero_idle_minutes_skips_only_the_idle_duration_check() -> None:
    from amane.forum.errors import StopReason

    assert _blocker(minutes=0, idle=0.0) is None  # 刚有输入也放行
    assert _blocker(minutes=0, idle=None) is None  # 读不到空闲时长也无所谓
    assert _blocker(minutes=0, state="locked", idle=0.0) is StopReason.SCREEN_LOCKED  # 锁屏照常判
    assert _blocker(minutes=0, state="busy", idle=3600.0) is StopReason.USER_ACTIVE  # 全屏照常判


@pytest.mark.parametrize(
    ("mode", "platform", "minutes"),
    [
        (ForumWindowMode.OFFSCREEN, "linux", 10),
        (ForumWindowMode.VISIBLE, "win32", 10),
        (ForumWindowMode.HEADLESS, "win32", 10),
    ],
)
def test_launch_blocker_only_applies_to_offscreen_on_windows(
    mode: ForumWindowMode, platform: str, minutes: int
) -> None:
    assert _blocker(mode, minutes, platform=platform, idle=0.0, state="locked") is None


def test_launch_blocker_postpones_when_a_query_raises() -> None:
    from amane.forum.errors import StopReason
    from amane.forum.offscreen import launch_blocker

    def boom() -> float:
        raise OSError

    assert (
        launch_blocker(ForumWindowMode.OFFSCREEN, 10, platform="win32", idle_seconds=boom, state=lambda: "ok")
        is StopReason.USER_ACTIVE
    )


def test_forum_search_does_not_wait_for_the_user_to_leave_by_default() -> None:
    """Q588: 默认不要求离开电脑多久 (锁屏 / 全屏仍推迟)."""
    assert ForumConfig().idle_minutes == 0
