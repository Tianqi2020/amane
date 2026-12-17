"""真 Win32 测试: 只在 ``CreateDesktopW`` 建的**隐藏桌面**上建窗口, 绝不碰用户的默认桌面.

``SetThreadDesktop`` 之前不建任何窗口 (在测试线程里先切到隐藏桌面再建); 桌面建不出来就 skip, 不退回默认桌面.
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from amane.forum.offscreen import (
    Guard,
    Win32WindowOps,
    desktop_state,
    is_offscreen,
    primary_work_area,
    user_idle_seconds,
)

if TYPE_CHECKING:
    from collections.abc import Callable

PROFILE = Path("x")

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Win32 only")

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
SW_MAXIMIZE = 3
GENERIC_ALL = 0x10000000


class _OwnPidOps(Win32WindowOps):
    """只把本进程当作浏览器进程 (测试里没有 camoufox)."""

    def browser_pids(self, profile_dir: Path) -> set[int]:
        return {os.getpid()}


def _on_hidden_desktop(body: Callable[[Any, Any, Any], None]) -> None:
    """在新线程里建隐藏桌面并切过去, 跑 ``body(user32, ops, make_window)``; 线程里的异常带回来; 桌面建不出来就 skip."""
    import ctypes
    from ctypes import wintypes

    outcome: dict[str, Any] = {}

    def run() -> None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.CreateDesktopW.restype = wintypes.HANDLE
        user32.CreateDesktopW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
        ]
        user32.SetThreadDesktop.argtypes = [wintypes.HANDLE]
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        desktop = user32.CreateDesktopW(f"amane-forum-test-{os.getpid()}", None, None, 0, GENERIC_ALL, None)
        if not desktop:
            outcome["skip"] = f"CreateDesktopW failed: {ctypes.get_last_error()}"
            return
        windows: list[int] = []
        try:
            if not user32.SetThreadDesktop(desktop):
                outcome["skip"] = f"SetThreadDesktop failed: {ctypes.get_last_error()}"
                return

            def make_window(*, maximized: bool = False) -> int:
                handle = user32.CreateWindowExW(
                    0, "STATIC", "t", WS_OVERLAPPEDWINDOW | WS_VISIBLE, 100, 100, 800, 600, None, None, None, None
                )
                assert handle
                windows.append(int(handle))
                if maximized:
                    user32.ShowWindow(handle, SW_MAXIMIZE)
                return int(handle)

            body(user32, _OwnPidOps(), make_window)
        except BaseException as exc:  # 带回主线程再抛
            outcome["error"] = exc
        finally:
            for handle in windows:
                user32.DestroyWindow(handle)
            user32.CloseDesktop(desktop)

    thread = threading.Thread(target=run, name="hidden-desktop-test")
    thread.start()
    thread.join(30)
    assert not thread.is_alive(), "hidden desktop thread hung"
    if "skip" in outcome:
        pytest.skip(outcome["skip"])
    if "error" in outcome:
        raise outcome["error"]


@pytest.mark.parametrize("maximized", [False, True], ids=["normal", "maximized"])
def test_move_offscreen_really_moves_window_on_hidden_desktop(maximized: bool) -> None:
    def body(_user32: Any, ops: Win32WindowOps, make_window: Callable[..., int]) -> None:
        handle = make_window(maximized=maximized)
        bounds = ops.virtual_screen_bounds()
        before = ops.window_info(handle)
        assert before is not None
        assert not is_offscreen(before, bounds)
        ops.move_offscreen(handle)
        after = ops.window_info(handle)
        assert after is not None
        assert is_offscreen(after, bounds), after

    _on_hidden_desktop(body)


@pytest.mark.parametrize("maximized", [False, True], ids=["normal", "maximized"])
def test_guard_sweep_moves_real_window_found_by_pid(maximized: bool) -> None:
    def body(_user32: Any, ops: Win32WindowOps, make_window: Callable[..., int]) -> None:
        handle = make_window(maximized=maximized)
        found = ops.visible_windows({os.getpid()})
        assert handle in {w.handle for w in found}
        assert ops.visible_windows({os.getpid() + 1}) == []  # 按 pid 过滤
        guard = Guard(ops, PROFILE)
        guard.sweep()
        after = ops.window_info(handle)
        assert after is not None and is_offscreen(after, ops.virtual_screen_bounds()), after
        # 进程里偶尔有输入法的小辅助窗口 (50x50, 挪不动): 只要求被测窗口没进重试表
        assert handle not in guard.move_retry

    _on_hidden_desktop(body)


def test_foreground_query_works_on_hidden_desktop() -> None:
    """隐藏桌面上前台查询不报错; 不断言抢到前台 (隐藏桌面没有用户输入), 只看返回类型."""

    def body(_user32: Any, ops: Win32WindowOps, make_window: Callable[..., int]) -> None:
        make_window()
        foreground, pid = ops.foreground_window()
        assert isinstance(foreground, int) and isinstance(pid, int)

    _on_hidden_desktop(body)


@pytest.mark.parametrize("maximized", [False, True], ids=["normal", "maximized"])
def test_move_to_corner_really_moves_window_on_hidden_desktop(maximized: bool) -> None:
    def body(_user32: Any, ops: Win32WindowOps, make_window: Callable[..., int]) -> None:
        area = primary_work_area()
        assert area is not None and area[2] > area[0] and area[3] > area[1]
        handle = make_window(maximized=maximized)
        ops.move_offscreen(handle)
        ops.move_to_corner(handle)
        after = ops.window_info(handle)
        assert after is not None
        assert abs(after.right - area[2]) <= 16 and abs(after.bottom - area[3]) <= 16, (after, area)  # 贴工作区右下角
        assert not after.maximized
        assert not is_offscreen(after, ops.virtual_screen_bounds())

    _on_hidden_desktop(body)


def test_user_idle_seconds_reads_a_sane_value() -> None:
    idle = user_idle_seconds()
    assert idle is not None and 0 <= idle < 365 * 24 * 3600


def test_desktop_state_is_one_of_the_known_values() -> None:
    """只读查询 (OpenInputDesktop / 屏保 / 通知状态); 不断言具体值 (取决于这台机器当前的桌面状态)."""
    assert desktop_state() in {"ok", "locked", "busy"}
