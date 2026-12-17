"""论坛浏览器的真实启动器 (camoufox 持久配置). 测试一律用假启动器, 不经过本模块的 ``launch_camoufox``.

窗口方式:

- ``offscreen`` (默认): 有窗口的 camoufox, 但启动前往配置目录的 ``xulstore.json`` 写入主窗口位置 ``screenX / screenY = -32000``
  (Firefox 启动时按它恢复窗口位置), 窗口开在屏幕外, 用户看不到. 站方的 Cloudflare 在无头模式下过不去 (有窗口时约 10 秒自己过), 所以不用无头.
  **这个做法未在真机上验证** (Firefox 在某些系统上会把窗口拉回可见区域), 见 ``write_window_position``.
- ``visible``: 窗口放回屏幕上 (清掉 xulstore 里记的屏外位置, 不然登录窗口也会开在屏外).
- ``headless``: 无头.

Linux 没有显示环境时, 有窗口的方式一律用 camoufox 的 ``headless="virtual"`` (Xvfb 虚拟显示).
"""

from __future__ import annotations

import json
import os
import sys
from typing import TYPE_CHECKING, Any, cast

import structlog

from ..enums import ForumWindowMode
from ..net.browser import playwright_proxy
from ..net.login_window import BROWSER_PREFS
from .offscreen import guarded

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


def write_window_position(profile_dir: Path, *, offscreen: bool) -> None:
    """改配置目录 ``xulstore.json`` 里主窗口的位置: ``offscreen`` 写 -32000, 否则清掉位置 (让 Firefox 自己选). 文件里其它内容原样保留; 文件坏了就重写."""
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
    if offscreen:
        window = {**_WINDOW_SIZE, **window, "screenX": str(OFFSCREEN_POSITION), "screenY": str(OFFSCREEN_POSITION)}
    else:
        window.pop("screenX", None)
        window.pop("screenY", None)
    document[_MAIN_WINDOW] = window
    data[_BROWSER_WINDOW] = document
    path.write_text(json.dumps(data), encoding="utf-8")


def camoufox_options(profile_dir: Path, options: ForumLaunchOptions, *, display: bool) -> dict[str, Any]:
    """传给 ``AsyncCamoufox`` 的参数 (与站点登录窗口一致: 持久配置、关掉保存密码与自动填充)."""
    result: dict[str, Any] = {
        "headless": headless_argument(options.window_mode, display=display),
        "persistent_context": True,
        "user_data_dir": str(profile_dir),
        "humanize": True,
        "locale": "ja-JP",
        "firefox_user_prefs": dict(BROWSER_PREFS),
    }
    if options.window_mode is ForumWindowMode.OFFSCREEN:
        # Playwright 给有窗口的 Firefox 默认加 -foreground (启动就抢前台); 屏外模式不要. camoufox 把多余参数原样交给 Playwright
        result["ignore_default_args"] = ["-foreground"]
    if options.proxy:
        result["proxy"] = playwright_proxy(options.proxy)
    return result


def launch_camoufox(profile_dir: Path, options: ForumLaunchOptions) -> AbstractAsyncContextManager[Any]:
    from camoufox.async_api import AsyncCamoufox

    if options.window_mode is not ForumWindowMode.HEADLESS:
        write_window_position(profile_dir, offscreen=options.window_mode is ForumWindowMode.OFFSCREEN)
    browser = cast(
        "AbstractAsyncContextManager[Any]",
        AsyncCamoufox(**camoufox_options(profile_dir, options, display=has_display())),
    )
    return guarded(browser, profile_dir, options.window_mode)  # offscreen + Windows 才真的起守护
