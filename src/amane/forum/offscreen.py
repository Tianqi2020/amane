"""Windows 上把论坛后台浏览器的窗口真的放到屏幕外.

``xulstore.json`` 里写 -32000 在真机上无效 (Firefox 启动时把窗口位置拉回屏幕内, 还最大化), 所以浏览器启动后起一个后台守护:
找出本进程的后代进程里 ``camoufox.exe`` 且命令行含**本次配置目录**的进程, 把它们可见的顶层窗口用 ``SetWindowPos``
(``SWP_NOACTIVATE`` + 屏外坐标) 一步挪到 (-32000, -32000): 不激活窗口, 最大化的窗口也不先还原, 所以不闪.
(``SetWindowPlacement`` 不行: 目标位置完全在屏外时系统会把窗口拉回可见区域, 真机实测.) 别的浏览器窗口 (如 JavLibrary 登录窗口, 配置目录不同) 不碰.

开销: 枚举后代进程 (``psutil``) 很贵 (实测约 25 ms), 所以进程号缓存起来, 只在刚启动的头几秒 / 找不到窗口时 / 每 ``PID_REFRESH_S`` 秒重新枚举;
平时每 ``FAST_INTERVAL_S`` 只跑一次 ``EnumWindows``; 窗口稳定在屏外一阵之后间隔放宽到 ``SLOW_INTERVAL_S``, 又出现屏内窗口时回到快档.
守护在浏览器启动**之前**就起, 跑在独立的 daemon 线程里 (``threading.Event`` 停止), 不依赖事件循环: 浏览器启动期间与事件循环忙时照样扫描.
窗口一出现最多一个扫描间隔就被挪走. 挪完用 ``GetWindowRect`` 核对, 挪不走时记一次 warning, 之后按退避间隔重试.

信号: 守护第一次出异常记 warning; 浏览器开了超过 ``NO_MATCH_WARN_S`` 秒还匹配不到进程也记 warning (只记计数, 不记命令行);
``ops_factory()`` 构造失败时不起守护 (记 warning), 不让整个任务停掉.

进程枚举与 Win32 调用都藏在 ``WindowOps`` 后面, 测试注入假实现; 真实现 ``Win32WindowOps`` 只在 Windows 上用.
"""

from __future__ import annotations

import sys
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from ..enums import ForumWindowMode

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

logger = structlog.get_logger()

FAST_INTERVAL_S = 0.08
SLOW_INTERVAL_S = 0.25
STABLE_SWEEPS = 5
"""连续这么多次扫描窗口都已在屏外、没有要挪的, 就算稳定, 间隔放宽."""
PID_REFRESH_S = 3.0
STARTUP_WINDOW_S = 5.0
"""浏览器启动后的头几秒: 找不到窗口就每次重新枚举进程."""
NO_MATCH_WARN_S = 10.0
OFFSCREEN_X = -32000
OFFSCREEN_Y = -32000
WINDOW_WIDTH = 1280
WINDOW_HEIGHT = 900
FOCUS_RETRY_S = 1.0
"""还不回焦点时的重试间隔 (别每 80 毫秒调一次)."""
MOVE_RETRY_S = 0.5
MOVE_RETRY_MAX_S = 8.0
"""挪不走的窗口: 第一次 0.5 秒后重试, 之后每次翻倍, 最多 8 秒."""
PROCESS_NAME = "camoufox.exe"
SW_SHOWNOACTIVATE = 4
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200
SM_XVIRTUALSCREEN = 76
SM_CXVIRTUALSCREEN = 78


@dataclass(frozen=True, slots=True)
class WindowInfo:
    handle: int
    left: int
    top: int
    right: int
    bottom: int


def is_offscreen(window: WindowInfo, bounds: tuple[int, int]) -> bool:
    """窗口整个在所有显示器合起来的左右范围 ``bounds = (left, right)`` 之外就算在屏外: 右边缘 ≤ 最左边, 或左边缘 ≥ 最右边.

    最左边不一定是 0: 主屏左边还有显示器时虚拟屏幕从负数开始, 那块屏上的窗口不能当成屏外 (最小化的窗口在 -32000 附近).
    """
    left, right = bounds
    return window.right <= left or window.left >= right


class WindowOps(Protocol):
    def browser_pids(self, profile_dir: Path) -> set[int]:
        """本进程的后代里可执行名是 ``camoufox.exe``、命令行含 ``profile_dir`` 的进程 (开销大: 调用方缓存)."""
        ...

    def visible_windows(self, pids: set[int]) -> list[WindowInfo]:
        """这些进程的可见顶层窗口 (只跑 ``EnumWindows``, 开销小)."""
        ...

    def move_offscreen(self, handle: int) -> None:
        """不激活地挪到屏外 (最大化的窗口保持最大化, 整个挪走)."""
        ...

    def window_info(self, handle: int) -> WindowInfo | None:
        """这个窗口现在的位置 (``GetWindowRect``); 窗口没了为 ``None``."""
        ...

    def virtual_screen_bounds(self) -> tuple[int, int]:
        """所有显示器合起来的左右范围: (虚拟屏幕的 x, x + 宽)."""
        ...

    def foreground_window(self) -> tuple[int, int]:
        """当前前台窗口与它所属的进程号; 没有前台窗口为 ``(0, 0)``."""
        ...

    def is_window(self, handle: int) -> bool:
        """这个窗口句柄还有效 (``IsWindow``)."""
        ...

    def restore_foreground(self, handle: int) -> bool:
        """把前台还给 ``handle`` (``AttachThreadInput`` + ``SetForegroundWindow``); 返回系统是否接受."""
        ...


def _norm(text: str) -> str:
    return text.replace("/", "\\").casefold()


_BEFORE = frozenset(" \t\"'=")
_AFTER = frozenset(" \t\"'\\")


def cmdline_matches(profile_dir: Path | str, cmdline: Sequence[str] | str) -> bool:
    """命令行里是否含这个配置目录的路径, 按路径边界匹配: 前面是开头 / 空白 / 引号 / ``=``, 后面是结尾 / 空白 / 引号 / 分隔符.

    ``forum-x999x`` 不匹配 ``forum-x999x-old``; 忽略大小写与斜杠方向.
    """
    wanted = _norm(str(profile_dir)).rstrip("\\")
    if not wanted:
        return False
    text = _norm(cmdline if isinstance(cmdline, str) else " ".join(cmdline))
    start = text.find(wanted)
    while start >= 0:
        end = start + len(wanted)
        if (start == 0 or text[start - 1] in _BEFORE) and (end == len(text) or text[end] in _AFTER):
            return True
        start = text.find(wanted, start + 1)
    return False


def _absolute(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


class Guard:
    """守护的状态机 (时间可注入): 缓存进程号, 决定何时重新枚举与下一次睡多久."""

    def __init__(self, ops: WindowOps, profile_dir: Path, clock: Callable[[], float] = time.monotonic) -> None:
        self.ops = ops
        self.profile_dir = _absolute(
            profile_dir
        )  # Playwright 把相对路径转成绝对再放进命令行 (data_dir 默认 ``./data``)
        self.clock = clock
        self.started = clock()
        self.pids: set[int] = set()
        self.refreshed_at = self.started - PID_REFRESH_S - 1
        self.stable = 0
        self.saw_window = False
        self.warned_no_match = False
        self.warned_error = False
        self.warned_move = False
        self.logged_focus = False
        self.warned_focus = False
        self.focus_retry_at = 0.0
        self.prev_foreground, self.prev_pid = self._initial_foreground()
        """原来的前台窗口 (浏览器启动前记下; 之后跟着最新的非浏览器前台窗口走)."""
        self.move_retry: dict[int, tuple[float, float]] = {}
        """挪不走的窗口: handle -> (下次可重试的时刻, 当前退避间隔)."""
        self.pid_enumerations = 0

    def _initial_foreground(self) -> tuple[int, int]:
        """守护起动 (浏览器启动前) 时的前台窗口与进程号 (没有为 ``(0, 0)``). 属于浏览器进程的在 ``_check_focus`` 里排除 (那时才知道进程号)."""
        try:
            return self.ops.foreground_window()
        except Exception as exc:
            self.note_error(exc)
            return 0, 0

    def _check_focus(self, now: float) -> None:
        """前台窗口属于浏览器进程时把焦点还给原来的窗口 (原窗口没了就什么都不做); 前台是别的窗口时记下它."""
        handle, pid = self.ops.foreground_window()
        if not handle:
            return
        if pid not in self.pids:
            self.prev_foreground, self.prev_pid = handle, pid
            return
        if self.prev_pid in self.pids:
            self.prev_foreground = 0  # 记下的 "原前台窗口" 其实是浏览器自己的: 不还
        if now < self.focus_retry_at or not self.prev_foreground or not self.ops.is_window(self.prev_foreground):
            return
        self.ops.restore_foreground(self.prev_foreground)
        if self.ops.foreground_window()[1] in self.pids:
            self.focus_retry_at = now + FOCUS_RETRY_S
            if not self.warned_focus:
                self.warned_focus = True
                logger.warning("forum offscreen guard could not restore focus")
        elif not self.logged_focus:
            self.logged_focus = True
            logger.info("forum offscreen guard restored focus from browser window")

    def _refresh_due(self, now: float) -> bool:
        if not self.pids or now - self.refreshed_at >= PID_REFRESH_S:
            return True
        return not self.saw_window and now - self.started < STARTUP_WINDOW_S

    def sweep(self) -> float:
        """扫一次, 返回到下一次扫描的睡眠秒数."""
        now = self.clock()
        if self._refresh_due(now):
            self.pids = self.ops.browser_pids(self.profile_dir)
            self.pid_enumerations += 1
            self.refreshed_at = now
        if self.pids:
            self._check_focus(now)
        if not self.pids:
            self._maybe_warn_no_match(now)
            self.stable = 0
            return self._idle_delay(now)
        windows = self.ops.visible_windows(self.pids)
        self.saw_window = self.saw_window or bool(windows)
        if not windows:
            self.pids = set()  # 进程可能换了 (浏览器重启): 下次重新枚举
            self.stable = 0
            self.move_retry.clear()
            return self._idle_delay(now)
        bounds = self.ops.virtual_screen_bounds()
        moved = 0
        waiting = 0
        for window in windows:
            if is_offscreen(window, bounds):
                self.move_retry.pop(window.handle, None)
                continue
            retry = self.move_retry.get(window.handle)
            if retry is not None and now < retry[0]:
                waiting += 1
                continue
            self.ops.move_offscreen(window.handle)
            moved += 1
            self._check_moved(window.handle, bounds, now)
        if moved:
            self.stable = 0
            return FAST_INTERVAL_S
        if waiting:
            self.stable = 0
            return SLOW_INTERVAL_S
        self.stable += 1
        return SLOW_INTERVAL_S if self.stable >= STABLE_SWEEPS else FAST_INTERVAL_S

    def _check_moved(self, handle: int, bounds: tuple[int, int], now: float) -> None:
        """挪完用 ``GetWindowRect`` 核对. 还在屏内: 第一次记 warning (只记位置, 不记标题), 之后按退避间隔重试."""
        after = self.ops.window_info(handle)
        if after is None or is_offscreen(after, bounds):
            self.move_retry.pop(handle, None)
            return
        previous = self.move_retry.get(handle)
        interval = MOVE_RETRY_S if previous is None else min(previous[1] * 2, MOVE_RETRY_MAX_S)
        self.move_retry[handle] = (now + interval, interval)
        if not self.warned_move:
            self.warned_move = True
            logger.warning(
                "forum offscreen guard could not move window",
                left=after.left,
                top=after.top,
                right=after.right,
                bottom=after.bottom,
            )

    def _idle_delay(self, now: float) -> float:
        """没找到进程 / 窗口: 刚启动的头几秒快速重试, 之后放慢 (别每 80 ms 枚举一次进程)."""
        return FAST_INTERVAL_S if now - self.started < STARTUP_WINDOW_S else SLOW_INTERVAL_S

    def _maybe_warn_no_match(self, now: float) -> None:
        if not self.warned_no_match and now - self.started >= NO_MATCH_WARN_S:
            self.warned_no_match = True
            logger.warning("forum offscreen guard found no browser process", seconds=int(now - self.started), matches=0)

    def note_error(self, exc: Exception) -> None:
        if not self.warned_error:
            self.warned_error = True
            logger.warning("forum offscreen guard failed", error_class=type(exc).__name__)
        else:
            logger.debug("forum offscreen guard failed", error_class=type(exc).__name__)


class GuardThread:
    """守护线程 (daemon): 自己的线程里按 ``Guard.sweep`` 返回的间隔一直扫, ``stop()`` 用 ``threading.Event`` 停止.
    不依赖事件循环. 出任何异常只记日志, 不让守护死掉. ``scale`` 只给测试压缩间隔."""

    def __init__(
        self, ops: WindowOps, profile_dir: Path, *, clock: Callable[[], float] = time.monotonic, scale: float = 1.0
    ) -> None:
        self.guard = Guard(ops, profile_dir, clock)
        self.scale = scale
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="forum-offscreen-guard", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread.is_alive() and threading.current_thread() is not self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            delay = SLOW_INTERVAL_S  # 扫描出异常时按慢档走, 不回快档 (每次全量进程枚举)
            try:
                delay = self.guard.sweep()
            except Exception as exc:
                self.guard.note_error(exc)
            if self._stop.wait(delay * self.scale):
                return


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
    scale: float = 1.0,
) -> AsyncGenerator[Any]:
    """进入 ``inner`` (浏览器); ``offscreen`` + Windows 时在**进入之前**先起守护线程, 浏览器关闭 (退出) 时停止守护. 守护造不出来时只记 warning, 浏览器照常用."""
    if not guard_wanted(mode, sys.platform if platform is None else platform):
        async with inner as context:
            yield context
        return
    try:
        ops = (ops_factory or Win32WindowOps)()
    except Exception as exc:
        logger.warning("forum offscreen guard not started", error_class=type(exc).__name__)
        async with inner as context:
            yield context
        return
    guard = GuardThread(ops, profile_dir, scale=scale)
    guard.start()  # 先起守护再启动浏览器: 启动期间窗口一出现就被挪走
    try:
        async with inner as context:
            try:
                yield context
            finally:
                guard.stop()
    finally:
        guard.stop()


class Win32WindowOps:
    """真实现: ``psutil`` 找进程, ``ctypes`` 调 user32. 只在 Windows 上构造."""

    # 在类上声明: 非 Windows 上类型检查认为 __init__ 在赋值前就 raise, 不声明会报属性不存在
    _ctypes: Any
    _wintypes: Any
    _user32: Any
    _kernel32: Any
    _enum_proc: Any

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        if sys.platform != "win32":  # 也让类型检查在非 Windows 上认得 WinDLL / WINFUNCTYPE
            raise OSError("Win32WindowOps 只在 Windows 上可用")
        self._ctypes = ctypes
        self._wintypes = wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [self._enum_proc, wintypes.LPARAM]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.IsZoomed.argtypes = [wintypes.HWND]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetForegroundWindow.argtypes = []
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        kernel32.GetCurrentThreadId.argtypes = []
        self._kernel32 = kernel32
        self._user32 = user32

    def browser_pids(self, profile_dir: Path) -> set[int]:
        import psutil

        found: set[int] = set()
        for child in psutil.Process().children(recursive=True):
            try:
                if child.name().casefold() == PROCESS_NAME and cmdline_matches(profile_dir, child.cmdline()):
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
                    windows.append(WindowInfo(int(hwnd or 0), rect.left, rect.top, rect.right, rect.bottom))
            return True

        user32.EnumWindows(self._enum_proc(callback), 0)
        return windows

    def move_offscreen(self, handle: int) -> None:
        """``SetWindowPos`` 挪走: 不激活 (``SWP_NOACTIVATE``), 不动 Z 序. 最大化的窗口先不还原, 整个挪走 (本机实测可行, 不闪);
        有的系统 (CI 的 Windows Server) 不许挪最大化的窗口, 这时还原成普通窗口 (``SW_SHOWNOACTIVATE``, 不激活) 再挪一次."""
        self._set_pos(handle)
        if self._user32.IsZoomed(handle):
            info = self.window_info(handle)
            if info is not None and info.left > OFFSCREEN_X + 1000:
                self._user32.ShowWindow(handle, SW_SHOWNOACTIVATE)
                self._set_pos(handle)

    def _set_pos(self, handle: int) -> None:
        self._user32.SetWindowPos(
            handle,
            None,
            OFFSCREEN_X,
            OFFSCREEN_Y,
            WINDOW_WIDTH,
            WINDOW_HEIGHT,
            SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER,
        )

    def window_info(self, handle: int) -> WindowInfo | None:
        rect = self._wintypes.RECT()
        if not self._user32.GetWindowRect(handle, self._ctypes.byref(rect)):
            return None
        return WindowInfo(handle, rect.left, rect.top, rect.right, rect.bottom)

    def virtual_screen_bounds(self) -> tuple[int, int]:
        left = int(self._user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
        return left, left + int(self._user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))

    def foreground_window(self) -> tuple[int, int]:
        handle = self._user32.GetForegroundWindow()
        if not handle:
            return 0, 0
        pid = self._wintypes.DWORD()
        self._user32.GetWindowThreadProcessId(handle, self._ctypes.byref(pid))
        return int(handle), int(pid.value)

    def is_window(self, handle: int) -> bool:
        return bool(self._user32.IsWindow(handle))

    def restore_foreground(self, handle: int) -> bool:
        """前台线程与本线程连上输入队列再 ``SetForegroundWindow`` (否则系统多半不让后台线程抢前台), 用完断开."""
        user32 = self._user32
        current = self._kernel32.GetCurrentThreadId()
        foreground = user32.GetForegroundWindow()
        thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        attached = bool(thread) and thread != current and bool(user32.AttachThreadInput(current, thread, True))
        try:
            return bool(user32.SetForegroundWindow(handle))
        finally:
            if attached:
                user32.AttachThreadInput(current, thread, False)
