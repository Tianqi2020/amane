"""论坛浏览器的真实启动器 (camoufox 持久配置). 测试一律用假启动器, 不经过本模块的 ``launch_camoufox``.

窗口方式:

- ``offscreen`` (默认): 有窗口的 camoufox. Windows 上启动前往配置目录的 ``xulstore.json`` 写入主窗口位置 = 主屏工作区右下角 (680x520, ``sizemode`` normal),
  由 ``offscreen.guarded`` 的守护在人机验证通过之后挪到屏外 (先保持后放行, 见 ``offscreen`` 模块说明; 实测验证页只有窗口可见且在前台时才自己过, 屏外过不去).
  所以启动与验证的十几秒里窗口会出现并抢前台, 后台任务只在用户空闲时才启动 (``forum.idle_minutes``). 非 Windows 没有守护, 位置照旧写 -32000.
  站方的 Cloudflare 在无头模式下过不去, 所以不用无头.
- ``visible``: 窗口放回屏幕上 (清掉 xulstore 里记的位置, 不然登录窗口也会开在旧位置).
- ``headless``: 无头.

Linux 没有显示环境时, 有窗口的方式一律用 camoufox 的 ``headless="virtual"`` (Xvfb 虚拟显示).
"""

from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING, Any, cast

import structlog
from camoufox.async_api import AsyncCamoufox

from ..enums import ForumWindowMode
from ..net.browser import playwright_proxy
from ..net.camoufox_program import launch_kwargs  # (fork, Q630)
from ..net.login_window import BROWSER_PREFS
from .offscreen import DEFAULT_CORNER, CornerSpec, corner_position, guarded, primary_work_area

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from .profile import ForumLaunchOptions

logger = structlog.get_logger()

OFFSCREEN_POSITION = -32000
XULSTORE_FILE = "xulstore.json"
_BROWSER_WINDOW = "chrome://browser/content/browser.xhtml"
_MAIN_WINDOW = "main-window"
_WINDOW_SIZE = {"width": "1280", "height": "800", "sizemode": "normal"}


def has_display() -> bool:
    """能不能开有界面的窗口: Linux 上要有 X11 / Wayland 显示, 其它系统视为有."""
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def headless_argument(mode: ForumWindowMode, *, display: bool) -> bool | str:
    """camoufox 的 ``headless`` 参数: 无头 -> ``True``; 有窗口但没有显示环境 -> ``"virtual"``; 其余 -> ``False``."""
    if mode is ForumWindowMode.HEADLESS:
        return True
    return False if display else "virtual"


def write_window_position(
    profile_dir: Path, *, position: tuple[int, int] | None, size: tuple[int, int] | None = None
) -> None:
    """改配置目录 ``xulstore.json`` 里主窗口的位置: ``position`` 给了就写成 ``screenX / screenY``, 否则清掉位置 (让 Firefox 自己选).
    ``size`` 给了就连宽高一起写并设 ``sizemode`` 为 normal (不是最大化). 文件里其它内容原样保留; 文件坏了就重写."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    path = profile_dir / XULSTORE_FILE
    data: dict[str, Any] = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except OSError, ValueError:
        data = {}
    document = data.get(_BROWSER_WINDOW)
    if not isinstance(document, dict):
        document = {}
    window = document.get(_MAIN_WINDOW)
    if not isinstance(window, dict):
        window = {}
    if position is not None:
        window = {**_WINDOW_SIZE, **window, "screenX": str(position[0]), "screenY": str(position[1])}
    else:
        window.pop("screenX", None)
        window.pop("screenY", None)
    if size is not None:
        window = {**window, "width": str(size[0]), "height": str(size[1]), "sizemode": "normal"}
    document[_MAIN_WINDOW] = window
    data[_BROWSER_WINDOW] = document
    path.write_text(json.dumps(data), encoding="utf-8")


def startup_window(
    mode: ForumWindowMode, platform: str | None = None, corner: CornerSpec = DEFAULT_CORNER
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """启动时写进 xulstore 的 ``(位置, 大小)``: ``offscreen`` + Windows 是主屏工作区右下角与 680x520 (读不到工作区就不写位置);
    ``offscreen`` + 其它系统没有守护, 写 -32000; ``visible`` 清掉位置并写回 1280x800 (登录窗口也用它); 其余清掉位置."""
    if mode is ForumWindowMode.VISIBLE:
        return None, (1280, 800)  # 清掉位置, 大小写回默认 (offscreen 把它改成了 680x520)
    if mode is not ForumWindowMode.OFFSCREEN:
        return None, None
    if (sys.platform if platform is None else platform) != "win32":
        return (OFFSCREEN_POSITION, OFFSCREEN_POSITION), None
    area = primary_work_area()
    if area is None:
        return None, None
    return corner_position(area, corner.width, corner.height, corner.anchor), (corner.width, corner.height)


def camoufox_options(profile_dir: Path, options: ForumLaunchOptions, *, display: bool) -> dict[str, Any]:
    """传给 ``AsyncCamoufox`` 的参数 (与站点登录窗口一致: 持久配置、关掉保存密码与自动填充)."""
    result: dict[str, Any] = {
        "headless": headless_argument(options.window_mode, display=display),
        "persistent_context": True,
        "user_data_dir": str(profile_dir),
        "humanize": True,
        "locale": "ja-JP",
        "firefox_user_prefs": dict(BROWSER_PREFS),
        **launch_kwargs(),  # (fork, Q630)
    }
    if options.window_mode is ForumWindowMode.OFFSCREEN:
        # Playwright 给有窗口的 Firefox 默认加 -foreground (启动就抢前台); 屏外模式不要 (实测去掉后启动仍会抢前台, 但不加更少一点打扰).
        # camoufox 把多余参数原样交给 Playwright
        result["ignore_default_args"] = ["-foreground"]
    if options.proxy:
        result["proxy"] = playwright_proxy(options.proxy)
    return result


def launch_camoufox(
    profile_dir: Path, options: ForumLaunchOptions, corner: CornerSpec = DEFAULT_CORNER
) -> AbstractAsyncContextManager[Any]:
    if options.window_mode is not ForumWindowMode.HEADLESS:
        position, size = startup_window(options.window_mode, corner=corner)
        write_window_position(profile_dir, position=position, size=size)
    browser = cast(
        "AbstractAsyncContextManager[Any]",
        AsyncCamoufox(**camoufox_options(profile_dir, options, display=has_display())),
    )
    return guarded(
        browser, profile_dir, options.window_mode, gate=options.gate, corner=corner
    )  # offscreen + Windows 才真的起守护
