"""Windows 上论坛后台浏览器的窗口管理: 先在屏幕右下角「保持」让站点的人机验证能自己过, 过了再挪到屏幕外.

实测依据 (2026-12-17, x999x 的验证页内嵌 Cloudflare Turnstile): 窗口可见且在前台时约 10 秒自己过; 窗口放在屏外、或放在隐藏的桌面上, 验证都过不了.
过了之后站方给约 30 分钟的通行状态, 之后把窗口挪到屏外继续翻页不再验证. camoufox 启动会抢前台 (去掉 ``-foreground``
也一样; ``AttachThreadInput`` + ``SetForegroundWindow``、最小化再还原都还不回焦点, 最小化还原还会让窗口闪动), 所以不再还焦点, 改为只在用户离开电脑时才启动
浏览器 (``user_idle_seconds`` 与 ``forum.idle_minutes``, 见 ``browser.ForumBrowser``).

两段式守护: 启动时窗口由 ``xulstore.json`` 放在主屏工作区右下角 (``corner_position``), 守护先「保持」(``WindowGate`` 处于 hold) 不挪窗口;
``ForumBrowser`` 在页面通过人机验证 (或本来就不是验证页) 之后 ``release``, 守护才把窗口用 ``SetWindowPos`` (``SWP_NOACTIVATE`` + 屏外坐标) 一步挪到
(-32000, -32000): 不激活窗口, 最大化的窗口也不先还原. 之后又出现验证页 (通行状态过期等) 就 ``hold``: 守护把窗口挪回角落, 过了再 ``release`` 挪走.
(``SetWindowPlacement`` 不行: 目标位置完全在屏外时系统会把窗口拉回可见区域, 真机实测.) 只处理本进程后代里命令行含**本次配置目录**的 ``camoufox.exe`` 的窗口,
别的浏览器窗口 (如 JavLibrary 登录窗口, 配置目录不同) 不碰.

开销: 枚举后代进程 (``psutil``) 很贵 (实测约 25 ms), 所以进程号缓存起来, 只在刚启动的头几秒 / 找不到窗口时 / 每 ``PID_REFRESH_S`` 秒重新枚举;
平时每 ``FAST_INTERVAL_S`` 只跑一次 ``EnumWindows``; 窗口稳定在目标位置一阵之后间隔放宽到 ``SLOW_INTERVAL_S``, 又出现要挪的窗口时回到快档.
守护在浏览器启动**之前**就起, 跑在独立的 daemon 线程里 (``threading.Event`` 停止), 不依赖事件循环. 挪完用 ``GetWindowRect`` 核对, 挪不走时记一次 warning, 之后按退避间隔重试.

信号: 守护第一次出异常记 warning; 浏览器开了超过 ``NO_MATCH_WARN_S`` 秒还匹配不到进程也记 warning (只记计数, 不记命令行);
``ops_factory()`` 构造失败时不起守护 (记 warning), 不让整个任务停掉; 浏览器占了前台只记一次 info.

进程枚举与 Win32 调用都藏在 ``WindowOps`` 后面, 测试注入假实现; 真实现 ``Win32WindowOps`` 只在 Windows 上用.
"""

from __future__ import annotations

import ctypes
import functools
import sys
import threading
import time
from contextlib import asynccontextmanager
from ctypes import wintypes
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

import psutil
import structlog

from .. import failures  # (fork)
from ..enums import CornerAnchor, ForumWindowMode
from ..live_setting import live
from .errors import StopReason

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from ..config import ForumConfig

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
CORNER_WIDTH = 680
CORNER_HEIGHT = 520
"""保持期间窗口外框的大小, 贴主屏工作区的右下角 (系统坐标系里的数值; 进程不是 DPI 感知时系统会按比例换算, 所以核对位置一律用 ``GetWindowRect`` 读到的实际大小)."""
CORNER_TOLERANCE = 40
"""保持期间窗口左上角与角落目标位置相差不超过这么多像素就算到位 (窗口边框、系统调整大小留的余量)."""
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
SPI_GETWORKAREA = 0x0030
SPI_GETSCREENSAVERRUNNING = 0x0072


@dataclass(frozen=True, slots=True)
class WindowInfo:
    handle: int
    left: int
    top: int
    right: int
    bottom: int
    maximized: bool = False

    @property
    def area(self) -> int:
        return max(0, self.right - self.left) * max(0, self.bottom - self.top)


def is_offscreen(window: WindowInfo, bounds: tuple[int, int]) -> bool:
    """窗口整个在所有显示器合起来的左右范围 ``bounds = (left, right)`` 之外就算在屏外: 右边缘 ≤ 最左边, 或左边缘 ≥ 最右边.

    最左边不一定是 0: 主屏左边还有显示器时虚拟屏幕从负数开始, 那块屏上的窗口不能当成屏外 (最小化的窗口在 -32000 附近).
    """
    left, right = bounds
    return window.right <= left or window.left >= right


@dataclass(frozen=True, slots=True)
class CornerSpec:
    """角落窗口的大小与贴靠的角 (论坛守护用默认值; JavLibrary 过盾小窗按设置给)."""

    width: int = CORNER_WIDTH
    height: int = CORNER_HEIGHT
    anchor: CornerAnchor = CornerAnchor.BOTTOM_RIGHT


DEFAULT_CORNER = CornerSpec()


def corner_position(
    work_area: tuple[int, int, int, int],
    width: int = CORNER_WIDTH,
    height: int = CORNER_HEIGHT,
    anchor: CornerAnchor = CornerAnchor.BOTTOM_RIGHT,
) -> tuple[int, int]:
    """工作区 ``(left, top, right, bottom)`` 的 ``anchor`` 角 (默认右下角) 放 ``width`` x ``height`` 的窗口时的左上角; 工作区比窗口小时贴左 / 上.

    工作区不一定从 0 开始 (任务栏在左边或上边时 left / top 不是 0).
    """
    left, top, right, bottom = work_area
    x = left if anchor in (CornerAnchor.BOTTOM_LEFT, CornerAnchor.TOP_LEFT) else max(left, right - width)
    y = top if anchor in (CornerAnchor.TOP_LEFT, CornerAnchor.TOP_RIGHT) else max(top, bottom - height)
    return x, y


class WindowGate:
    """守护的「保持 / 放行」开关, 线程间共用: 保持 (hold) = 窗口留在 (或挪回) 屏幕角落让人机验证能过; 放行 (release) = 守护把窗口挪到屏外.

    一开始是保持. 由 ``ForumBrowser`` 在页面通过验证后 ``release``, 看到验证页时 ``hold``.
    """

    def __init__(self, *, held: bool = True) -> None:
        self._held = threading.Event()
        if held:
            self._held.set()

    @property
    def held(self) -> bool:
        return self._held.is_set()

    def hold(self) -> None:
        self._held.set()

    def release(self) -> None:
        self._held.clear()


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

    def move_to_corner(self, handle: int) -> None:
        """不激活地挪到主屏工作区右下角 (普通窗口保持现有大小; 最大化的窗口一次 ``SetWindowPlacement`` 还原成 ``CORNER_WIDTH`` x ``CORNER_HEIGHT`` 的角落窗口)."""
        ...

    def work_area(self) -> tuple[int, int, int, int] | None:
        """主显示器工作区 ``(left, top, right, bottom)``; 读不到为 ``None``."""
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
    """守护的状态机 (时间可注入): 缓存进程号, 决定何时重新枚举与下一次睡多久. ``gate`` 保持时窗口留在 / 挪回角落, 放行时挪到屏外;
    不给 ``gate`` 等于一直放行."""

    def __init__(
        self,
        ops: WindowOps,
        profile_dir: Path,
        clock: Callable[[], float] = time.monotonic,
        gate: WindowGate | None = None,
        corner: CornerSpec = DEFAULT_CORNER,
    ) -> None:
        self.ops = ops
        self.corner = corner
        self.gate = gate if gate is not None else WindowGate(held=False)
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
        self.move_retry: dict[int, tuple[float, float]] = {}
        """挪不走的窗口: handle -> (下次可重试的时刻, 当前退避间隔)."""
        self.pid_enumerations = 0

    def _check_focus(self) -> None:
        """浏览器进程占了前台时记一次 info (只记, 不还焦点: 实测还不回来, 见模块说明); 记过之后不再查."""
        if self.logged_focus:
            return
        handle, pid = self.ops.foreground_window()
        if handle and pid in self.pids:
            self.logged_focus = True
            logger.info("forum browser took the foreground")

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
            self._check_focus()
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
        held = self.gate.held
        area = self.ops.work_area() if held else None
        main = max(windows, key=lambda w: w.area) if held else None
        moved = 0
        waiting = 0
        for window in windows:
            # 保持: 只管主窗口 (面积最大的; 弹出层不动), 它该在屏内角落; 放行: 所有窗口都该在屏外
            if held and window is not main:
                self.move_retry.pop(window.handle, None)
                continue
            needs = self._needs_corner(window, bounds, area, self.corner) if held else not is_offscreen(window, bounds)
            if not needs:
                self.move_retry.pop(window.handle, None)
                continue
            retry = self.move_retry.get(window.handle)
            if retry is not None and now < retry[0]:
                waiting += 1
                continue
            if held:
                self.ops.move_to_corner(window.handle)
            else:
                self.ops.move_offscreen(window.handle)
            moved += 1
            self._check_moved(window.handle, bounds, now, area=area, held=held)
        if moved:
            self.stable = 0
            return FAST_INTERVAL_S
        if waiting:
            self.stable = 0
            return live("forum.window_check_seconds", SLOW_INTERVAL_S)
        self.stable += 1
        return live("forum.window_check_seconds", SLOW_INTERVAL_S) if self.stable >= STABLE_SWEEPS else FAST_INTERVAL_S

    @staticmethod
    def _needs_corner(
        window: WindowInfo,
        bounds: tuple[int, int],
        area: tuple[int, int, int, int] | None,
        corner: CornerSpec = DEFAULT_CORNER,
    ) -> bool:
        """保持期间主窗口要不要挪 (回) 角落: 在屏外、最大化、比工作区大、或左上角偏离目标位置超过 ``CORNER_TOLERANCE``."""
        if is_offscreen(window, bounds) or window.maximized:
            return True
        if area is None:
            return False
        width, height = window.right - window.left, window.bottom - window.top
        if width > area[2] - area[0] or height > area[3] - area[1]:
            return True  # 放不进工作区: ``move_to_corner`` 会改回角落尺寸
        x, y = corner_position(area, width, height, corner.anchor)
        return abs(window.left - x) > CORNER_TOLERANCE or abs(window.top - y) > CORNER_TOLERANCE

    def _check_moved(
        self, handle: int, bounds: tuple[int, int], now: float, *, area: tuple[int, int, int, int] | None, held: bool
    ) -> None:
        """挪完用 ``GetWindowRect`` 核对. 没到目标位置: 第一次记 warning (只记位置, 不记标题), 之后按退避间隔重试."""
        after = self.ops.window_info(handle)
        if after is None or (
            not self._needs_corner(after, bounds, area, self.corner) if held else is_offscreen(after, bounds)
        ):
            self.move_retry.pop(handle, None)
            return
        previous = self.move_retry.get(handle)
        interval = MOVE_RETRY_S if previous is None else min(previous[1] * 2, MOVE_RETRY_MAX_S)
        self.move_retry[handle] = (now + interval, interval)
        if not self.warned_move:
            self.warned_move = True
            logger.warning(
                "forum offscreen guard could not move window",
                to="corner" if held else "offscreen",
                left=after.left,
                top=after.top,
                right=after.right,
                bottom=after.bottom,
            )

    def _idle_delay(self, now: float) -> float:
        """没找到进程 / 窗口: 刚启动的头几秒快速重试, 之后放慢 (别每 80 ms 枚举一次进程)."""
        return (
            FAST_INTERVAL_S
            if now - self.started < STARTUP_WINDOW_S
            else live("forum.window_check_seconds", SLOW_INTERVAL_S)
        )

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
        self,
        ops: WindowOps,
        profile_dir: Path,
        *,
        clock: Callable[[], float] = time.monotonic,
        scale: float = 1.0,
        gate: WindowGate | None = None,
        corner: CornerSpec = DEFAULT_CORNER,
    ) -> None:
        self.guard = Guard(ops, profile_dir, clock, gate, corner)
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
            delay = live(
                "forum.window_check_seconds", SLOW_INTERVAL_S
            )  # 扫描出异常时按慢档走, 不回快档 (每次全量进程枚举)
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
    gate: WindowGate | None = None,
    corner: CornerSpec = DEFAULT_CORNER,
) -> AsyncGenerator[Any]:
    """进入 ``inner`` (浏览器); ``offscreen`` + Windows 时在**进入之前**先起守护线程, 浏览器关闭 (退出) 时停止守护. 守护造不出来时只记 warning, 浏览器照常用."""
    if not guard_wanted(mode, sys.platform if platform is None else platform):
        async with inner as context:
            yield context
        return
    try:
        ops = (ops_factory or functools.partial(Win32WindowOps, corner))()
    except Exception as exc:
        logger.warning("forum offscreen guard not started", error_class=type(exc).__name__)
        async with inner as context:
            yield context
        return
    guard = GuardThread(ops, profile_dir, scale=scale, gate=gate, corner=corner)
    guard.start()  # 先起守护再启动浏览器: 窗口一出现就按开关处理 (保持 / 挪走)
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
    _enum_proc: Any

    def __init__(self, corner: CornerSpec = DEFAULT_CORNER) -> None:
        self._corner = corner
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
        user32.SetWindowPlacement.argtypes = [wintypes.HWND, ctypes.c_void_p]
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetForegroundWindow.argtypes = []
        self._user32 = user32

    def browser_pids(self, profile_dir: Path) -> set[int]:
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
                    windows.append(
                        WindowInfo(
                            int(hwnd or 0), rect.left, rect.top, rect.right, rect.bottom, bool(user32.IsZoomed(hwnd))
                        )
                    )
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
        return WindowInfo(handle, rect.left, rect.top, rect.right, rect.bottom, bool(self._user32.IsZoomed(handle)))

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

    def move_to_corner(self, handle: int) -> None:
        """挪到主屏工作区右下角, 不激活. 普通窗口 ``SetWindowPos`` 只改位置 (保持现有大小, 放不进工作区时改回角落尺寸); 最大化的窗口用一次 ``SetWindowPlacement``
        (``showCmd`` = ``SW_SHOWNOACTIVATE``, 普通位置 = 角落, ``CORNER_WIDTH`` x ``CORNER_HEIGHT``) 还原并放好, 不先还原再挪 (少一次闪动)."""
        area = primary_work_area()
        if area is None:
            return
        info = self.window_info(handle)
        if info is None:
            return
        if info.maximized:
            x, y = corner_position(area, self._corner.width, self._corner.height, self._corner.anchor)
            self._place_normal(handle, area, x, y, self._corner.width, self._corner.height)
            return
        width, height = info.right - info.left, info.bottom - info.top
        if width > area[2] - area[0] or height > area[3] - area[1]:
            # 放不进工作区 (例如屏外时按 WINDOW_WIDTH x WINDOW_HEIGHT 放过、屏幕又小): 改回角落尺寸, 否则会贴左上、盖住整个屏幕
            width = min(self._corner.width, area[2] - area[0])
            height = min(self._corner.height, area[3] - area[1])
        x, y = corner_position(area, width, height, self._corner.anchor)
        self._user32.SetWindowPos(handle, None, x, y, width, height, SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)

    def _place_normal(
        self, handle: int, area: tuple[int, int, int, int], x: int, y: int, width: int, height: int
    ) -> None:
        wintypes = self._wintypes

        class WindowPlacement(self._ctypes.Structure):
            _fields_ = (
                ("length", wintypes.UINT),
                ("flags", wintypes.UINT),
                ("showCmd", wintypes.UINT),
                ("ptMinPosition", wintypes.POINT),
                ("ptMaxPosition", wintypes.POINT),
                ("rcNormalPosition", wintypes.RECT),
            )

        placement = WindowPlacement()
        placement.length = self._ctypes.sizeof(WindowPlacement)
        placement.showCmd = SW_SHOWNOACTIVATE
        # 普通位置按工作区坐标 (相对工作区左上角), 任务栏在左 / 上时与屏幕坐标差一个偏移
        placement.rcNormalPosition = wintypes.RECT(x - area[0], y - area[1], x - area[0] + width, y - area[1] + height)
        self._user32.SetWindowPlacement(handle, self._ctypes.byref(placement))

    def work_area(self) -> tuple[int, int, int, int] | None:
        return primary_work_area()


def primary_work_area() -> tuple[int, int, int, int] | None:
    """主显示器的工作区 ``(left, top, right, bottom)`` (``SPI_GETWORKAREA``, 去掉任务栏); 非 Windows 或读不到为 ``None``."""
    if sys.platform != "win32":
        return None
    rect = wintypes.RECT()
    if not _work_area_user32().SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
        return None
    return rect.left, rect.top, rect.right, rect.bottom


@functools.cache
def _work_area_user32() -> Any:
    """读工作区用的 user32 句柄 (只建一次: 守护被挪回角落前每轮都要读工作区, 不该每次都新建 ``WinDLL`` 并重设签名)."""
    if sys.platform != "win32":  # 让类型检查在非 Windows 上认得 WinDLL
        raise OSError("只在 Windows 上可用")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    return user32


def user_idle_seconds() -> float | None:
    """距离用户上一次键盘 / 鼠标输入过了多少秒 (``GetLastInputInfo``); 非 Windows 或读不到为 ``None`` (``launch_blocker`` 读不到时按 ``USER_ACTIVE`` 推迟启动)."""
    if sys.platform != "win32":
        return None

    class LastInputInfo(ctypes.Structure):
        _fields_ = (("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD))

    info = LastInputInfo()
    info.cbSize = ctypes.sizeof(LastInputInfo)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LastInputInfo)]
    kernel32.GetTickCount.restype = wintypes.DWORD
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return None
    elapsed_ms = (int(kernel32.GetTickCount()) - int(info.dwTime)) & 0xFFFFFFFF  # 两个都是 32 位毫秒计数, 约 49 天回绕
    return elapsed_ms / 1000.0


DesktopState = Literal["ok", "locked", "busy"]
"""``ok`` 可以启动; ``locked`` 锁屏 / 屏保 / 输入桌面不是 Default (登录界面、UAC 提示); ``busy`` 有全屏程序 / 演示模式 / 勿扰."""


def desktop_state() -> DesktopState | None:
    """用户桌面现在能不能放一个会抢前台的窗口 (Windows 专用, 都是只读查询); 非 Windows 为 ``None``.

    - 锁屏: ``OpenInputDesktop`` 打不开、或输入桌面名字不是 ``Default`` (锁屏、登录界面、UAC 都在别的桌面上; 打不开按不行算); 屏保在跑 (``SPI_GETSCREENSAVERRUNNING``).
    - ``SHQueryUserNotificationState``: ``QUNS_NOT_PRESENT`` (锁屏) 算 locked; ``QUNS_BUSY`` / ``QUNS_RUNNING_D3D_FULL_SCREEN`` / ``QUNS_PRESENTATION_MODE`` 算 busy.
    真机的锁屏、全屏场景没法在不动用户桌面的前提下实测, 判定偏保守: 拿不准就是不行.
    """
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    desktop = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not desktop:
        return "locked"
    try:
        buffer = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if not user32.GetUserObjectInformationW(
            desktop, 2, buffer, ctypes.sizeof(buffer), ctypes.byref(needed)
        ):  # UOI_NAME
            return "locked"
        if buffer.value.casefold() != "default":
            return "locked"
    finally:
        user32.CloseDesktop(desktop)
    running = wintypes.BOOL()
    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    if user32.SystemParametersInfoW(SPI_GETSCREENSAVERRUNNING, 0, ctypes.byref(running), 0) and running.value:
        return "locked"
    state = ctypes.c_int()
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
    shell32.SHQueryUserNotificationState.restype = ctypes.c_long
    if shell32.SHQueryUserNotificationState(ctypes.byref(state)) == 0:
        if state.value == 1:  # QUNS_NOT_PRESENT
            return "locked"
        if state.value in (2, 3, 4):  # QUNS_BUSY / QUNS_RUNNING_D3D_FULL_SCREEN / QUNS_PRESENTATION_MODE
            return "busy"
    return "ok"


def keepalive_config(cfg: ForumConfig) -> ForumConfig:
    """(fork, Q588) 续登录用的设置: 只在离开电脑够久时开浏览器 (不受 ``idle_minutes`` = 0 影响); 锁屏 / 全屏照常推迟.
    可见窗口模式下续登录改用屏外 (只有屏外模式才查离开多久, 也不该自己弹一个窗口出来)."""
    update: dict[str, object] = {"idle_minutes": max(cfg.idle_minutes, cfg.keepalive_idle_minutes)}
    if cfg.window_mode is ForumWindowMode.VISIBLE:
        update["window_mode"] = ForumWindowMode.OFFSCREEN
    return cfg.model_copy(update=update)


def launch_blocker(
    mode: ForumWindowMode,
    idle_minutes: int,
    *,
    platform: str | None = None,
    idle_seconds: Callable[[], float | None] = user_idle_seconds,
    state: Callable[[], DesktopState | None] = desktop_state,
) -> StopReason | None:
    """现在适不适合启动 / 重启会抢前台的后台浏览器: 适合为 ``None``, 否则返回推迟的原因.

    只对 offscreen + Windows 判断 (其余一律适合). 先看桌面: 锁屏等 -> ``SCREEN_LOCKED``, 全屏 / 演示 -> ``USER_ACTIVE``;
    再看空闲时长不足 ``idle_minutes`` 分钟 -> ``USER_ACTIVE``; ``idle_minutes`` = 0 只是不比较空闲时长, 锁屏 / 全屏照常判.
    桌面状态或空闲时长读不到时不放行 (记 warning, 按 ``USER_ACTIVE`` 推迟).
    """
    if not guard_wanted(mode, sys.platform if platform is None else platform):
        return None
    try:
        desktop = state()
        idle = idle_seconds() if idle_minutes > 0 else None
        failures.ok("forum_launch_check")  # (fork)
    except Exception as exc:
        failures.note(  # (fork) 推迟原因记的是「用户正在使用」, 真实原因在告警栏
            "forum_launch_check",
            "读不到电脑的桌面状态, 论坛浏览器一直推迟启动 (不是因为有人在用)",
            exc,
            threshold=1,
        )
        logger.warning("forum launch check failed, postponing", error_class=type(exc).__name__)
        return StopReason.USER_ACTIVE
    if desktop == "locked":
        return StopReason.SCREEN_LOCKED
    if desktop == "busy":
        return StopReason.USER_ACTIVE
    if idle_minutes <= 0:
        return None
    if idle is None:
        logger.warning("forum launch check: idle time unavailable, postponing")
        return StopReason.USER_ACTIVE
    if idle < idle_minutes * 60:
        return StopReason.USER_ACTIVE
    return None
