"""Windows 上把论坛后台浏览器的窗口真的放到屏幕外.

``xulstore.json`` 里写 -32000 在真机上无效 (Firefox 启动时把窗口位置拉回屏幕内, 还最大化), 所以浏览器启动后起一个后台守护:
找出本进程的后代进程里 ``camoufox.exe`` 且命令行含**本次配置目录**的进程, 把它们可见的顶层窗口用 ``SetWindowPlacement``
(``SW_SHOWNOACTIVATE`` + 屏外坐标) 一步挪到 (-32000, -32000): 不激活窗口, 也不会先在屏内闪一下. 别的浏览器窗口 (如 JavLibrary 登录窗口, 配置目录不同) 不碰.

开销: 枚举后代进程 (``psutil``) 很贵 (实测约 25 ms), 所以进程号缓存起来, 只在刚启动的头几秒 / 找不到窗口时 / 每 ``PID_REFRESH_S`` 秒重新枚举;
平时每 ``FAST_INTERVAL_S`` 只跑一次 ``EnumWindows``; 窗口稳定在屏外一阵之后间隔放宽到 ``SLOW_INTERVAL_S``, 又出现屏内窗口时回到快档.
浏览器刚启动到第一次被挪走之间窗口可能在屏幕上闪一下 (最多一个扫描间隔加窗口出现的时间).

信号: 守护第一次出异常记 warning; 浏览器开了超过 ``NO_MATCH_WARN_S`` 秒还匹配不到进程也记 warning (只记计数, 不记命令行);
``ops_factory()`` 构造失败时不起守护 (记 warning), 不让整个任务停掉.

进程枚举与 Win32 调用都藏在 ``WindowOps`` 后面, 测试注入假实现; 真实现 ``Win32WindowOps`` 只在 Windows 上用.
"""

from __future__ import annotations

import asyncio
import sys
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
        """本进程的后代里可执行名是 ``camoufox.exe``、命令行含 ``profile_dir`` 的进程 (开销大: 调用方缓存)."""
        ...

    def visible_windows(self, pids: set[int]) -> list[WindowInfo]:
        """这些进程的可见顶层窗口 (只跑 ``EnumWindows``, 开销小)."""
        ...

    def move_offscreen(self, handle: int) -> None:
        """不激活地还原并挪到屏外."""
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
        self.pid_enumerations = 0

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
        if not self.pids:
            self._maybe_warn_no_match(now)
            self.stable = 0
            return self._idle_delay(now)
        windows = self.ops.visible_windows(self.pids)
        self.saw_window = self.saw_window or bool(windows)
        moved = 0
        for window in windows:
            if window.left > ALREADY_OFFSCREEN_BELOW:
                self.ops.move_offscreen(window.handle)
                moved += 1
        if not windows:
            self.pids = set()  # 进程可能换了 (浏览器重启): 下次重新枚举
            self.stable = 0
            return self._idle_delay(now)
        if moved:
            self.stable = 0
        else:
            self.stable += 1
        return SLOW_INTERVAL_S if self.stable >= STABLE_SWEEPS else FAST_INTERVAL_S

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


async def guard_loop(
    ops: WindowOps, profile_dir: Path, *, clock: Callable[[], float] = time.monotonic, scale: float = 1.0
) -> None:
    """一直扫, 直到被取消. 每次扫描放进线程 (Win32 与进程枚举会阻塞); 出任何异常只记日志, 不让守护死掉. ``scale`` 只给测试压缩间隔."""
    guard = Guard(ops, profile_dir, clock)
    while True:
        delay = SLOW_INTERVAL_S  # 扫描出异常时按慢档走, 不回快档 (每次全量进程枚举)
        try:
            delay = await asyncio.to_thread(guard.sweep)
        except Exception as exc:
            guard.note_error(exc)
        await asyncio.sleep(delay * scale)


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
    """进入 ``inner`` (浏览器); ``offscreen`` + Windows 时同时跑守护, 浏览器关闭 (退出) 时停止守护. 守护造不出来时只记 warning, 浏览器照常用."""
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
    async with inner as context:
        task = asyncio.create_task(guard_loop(ops, profile_dir, scale=scale))
        try:
            yield context
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise  # 是外层在取消我们, 不能吞掉


class Win32WindowOps:
    """真实现: ``psutil`` 找进程, ``ctypes`` 调 user32. 只在 Windows 上构造."""

    # 在类上声明: 非 Windows 上类型检查认为 __init__ 在赋值前就 raise, 不声明会报属性不存在
    _ctypes: Any
    _wintypes: Any
    _user32: Any
    _enum_proc: Any
    _placement_type: Any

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
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]

        class WindowPlacement(ctypes.Structure):
            _fields_ = (
                ("length", wintypes.UINT),
                ("flags", wintypes.UINT),
                ("showCmd", wintypes.UINT),
                ("ptMinPosition", wintypes.POINT),
                ("ptMaxPosition", wintypes.POINT),
                ("rcNormalPosition", wintypes.RECT),
            )

        self._placement_type = WindowPlacement
        user32.SetWindowPlacement.argtypes = [wintypes.HWND, ctypes.POINTER(WindowPlacement)]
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
                    windows.append(WindowInfo(int(hwnd or 0), rect.left, rect.top))
            return True

        user32.EnumWindows(self._enum_proc(callback), 0)
        return windows

    def move_offscreen(self, handle: int) -> None:
        """``SetWindowPlacement`` 一步到位: ``SW_SHOWNOACTIVATE`` (还原成普通窗口, 不激活) + 屏外的普通位置, 不会先在屏内闪一下."""
        sw_shownoactivate = 4
        placement = self._placement_type()
        placement.length = self._ctypes.sizeof(self._placement_type)
        placement.showCmd = sw_shownoactivate
        placement.rcNormalPosition.left = OFFSCREEN_X
        placement.rcNormalPosition.top = OFFSCREEN_Y
        placement.rcNormalPosition.right = OFFSCREEN_X + WINDOW_WIDTH
        placement.rcNormalPosition.bottom = OFFSCREEN_Y + WINDOW_HEIGHT
        self._user32.SetWindowPlacement(handle, self._ctypes.byref(placement))
