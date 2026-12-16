"""Windows 上把论坛后台浏览器的窗口真的放到屏幕外.

``xulstore.json`` 里写 -32000 在真机上无效 (Firefox 启动时把窗口位置拉回屏幕内, 还最大化), 所以浏览器启动后起一个后台守护:
每 ``SWEEP_INTERVAL_S`` 秒扫一次本进程的后代进程里 ``camoufox.exe`` 且命令行含**本次配置目录**的进程, 把它们可见的顶层窗口
还原并挪到 (-32000, -32000). 别的浏览器窗口 (如 JavLibrary 登录窗口, 配置目录不同) 不碰.

浏览器刚启动到第一次被挪走之间窗口可能在屏幕上闪一下 (最多一个扫描间隔加窗口出现的时间).

进程枚举与 Win32 调用都藏在 ``WindowOps`` 后面, 测试注入假实现; 真实现 ``Win32WindowOps`` 只在 Windows 上用.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from ..enums import ForumWindowMode

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

logger = structlog.get_logger()

SWEEP_INTERVAL_S = 0.08
OFFSCREEN_X = -32000
OFFSCREEN_Y = -32000
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 900
ALREADY_OFFSCREEN_BELOW = -20000
"""窗口左上角在这个值以下就算已经在屏外 (最小化的窗口在 -32000 附近)."""
PROCESS_NAME = "camoufox.exe"


@dataclass(frozen=True, slots=True)
class WindowInfo:
    handle: int
    left: int
    top: int


class WindowOps(Protocol):
    def browser_pids(self, profile_dir: Path) -> set[int]:
        """本进程的后代里可执行名是 ``camoufox.exe``、命令行含 ``profile_dir`` 的进程."""
        ...

    def visible_windows(self, pids: set[int]) -> list[WindowInfo]:
        """这些进程的可见顶层窗口."""
        ...

    def move_offscreen(self, handle: int) -> None:
        """还原 (非最大化 / 最小化) 并挪到屏外."""
        ...


def sweep_once(ops: WindowOps, profile_dir: Path) -> int:
    """扫一次: 把本配置目录的浏览器窗口里还在屏幕上的挪走; 返回挪走的个数."""
    pids = ops.browser_pids(profile_dir)
    if not pids:
        return 0
    moved = 0
    for window in ops.visible_windows(pids):
        if window.left > ALREADY_OFFSCREEN_BELOW:
            ops.move_offscreen(window.handle)
            moved += 1
    return moved


async def guard_loop(ops: WindowOps, profile_dir: Path, *, interval: float = SWEEP_INTERVAL_S) -> None:
    """一直扫, 直到被取消. 每次扫描放进线程 (进程枚举会阻塞), 出任何异常只记日志, 不让守护死掉."""
    while True:
        try:
            await asyncio.to_thread(sweep_once, ops, profile_dir)
        except Exception as exc:
            logger.debug("forum offscreen sweep failed", error_class=type(exc).__name__)
        await asyncio.sleep(interval)


def guard_wanted(mode: ForumWindowMode, platform: str) -> bool:
    return mode is ForumWindowMode.OFFSCREEN and platform == "win32"


@asynccontextmanager
async def guarded(
    inner: AbstractAsyncContextManager[Any],
    profile_dir: Path,
    mode: ForumWindowMode,
    *,
    platform: str | None = None,
    ops_factory: Callable[[], WindowOps] | None = None,
    interval: float = SWEEP_INTERVAL_S,
) -> AsyncGenerator[Any]:
    """进入 ``inner`` (浏览器); ``offscreen`` + Windows 时同时跑守护, 浏览器关闭 (退出) 时停止守护."""
    if not guard_wanted(mode, sys.platform if platform is None else platform):
        async with inner as context:
            yield context
        return
    ops = (ops_factory or Win32WindowOps)()
    async with inner as context:
        task = asyncio.create_task(guard_loop(ops, profile_dir, interval=interval))
        try:
            yield context
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def _norm(text: str) -> str:
    return text.replace("/", "\\").casefold()


class Win32WindowOps:
    """真实现: ``psutil`` 找进程, ``ctypes`` 调 user32. 只在 Windows 上构造."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.EnumWindows.argtypes = [
            ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM),
            wintypes.LPARAM,
        ]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        self._user32 = user32

    def browser_pids(self, profile_dir: Path) -> set[int]:
        import psutil

        wanted = _norm(str(profile_dir))
        found: set[int] = set()
        for child in psutil.Process().children(recursive=True):
            try:
                if child.name().casefold() != PROCESS_NAME:
                    continue
                if wanted in _norm(" ".join(child.cmdline())):
                    found.add(child.pid)
            except psutil.Error:
                continue
        return found

    def visible_windows(self, pids: set[int]) -> list[WindowInfo]:
        ctypes, wintypes, user32 = self._ctypes, self._wintypes, self._user32
        windows: list[WindowInfo] = []

        def callback(hwnd: int, _lparam: int) -> bool:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and user32.IsWindowVisible(hwnd):
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    windows.append(WindowInfo(int(hwnd or 0), rect.left, rect.top))
            return True

        user32.EnumWindows(ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(callback), 0)
        return windows

    def move_offscreen(self, handle: int) -> None:
        swp_nozorder, swp_noactivate, sw_restore = 0x0004, 0x0010, 9
        self._user32.ShowWindow(handle, sw_restore)
        self._user32.SetWindowPos(
            handle, None, OFFSCREEN_X, OFFSCREEN_Y, WINDOW_WIDTH, WINDOW_HEIGHT, swp_nozorder | swp_noactivate
        )
