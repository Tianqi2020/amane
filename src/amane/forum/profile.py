"""浏览器配置目录的共用类型: 启动选项、忙错误、互斥锁 (无第三方依赖)."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..enums import ForumWindowMode
from .offscreen import WindowGate


class ForumProfileBusy(Exception):
    """浏览器配置目录正被另一方 (登录窗口或后台任务) 使用."""


@dataclass(frozen=True, slots=True)
class ForumLaunchOptions:
    proxy: str | None
    window_mode: ForumWindowMode
    gate: WindowGate | None = field(default=None, compare=False)
    """屏外守护的保持 / 放行开关 (``offscreen.WindowGate``); 只有后台任务的 ``ForumBrowser`` 给, 登录窗口不给."""


type ForumLauncher = Callable[[Path, ForumLaunchOptions], AbstractAsyncContextManager[Any]]
"""``(配置目录, 选项)`` -> 异步上下文管理器, 进入得到浏览器 context, 退出关闭浏览器. 测试注入假实现."""


class ProfileLock:
    """浏览器配置目录的互斥 (同一事件循环里的布尔守卫; 不排队, 抢不到就是忙)."""

    def __init__(self) -> None:
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    def try_acquire(self) -> bool:
        if self._held:
            return False
        self._held = True
        return True

    def release(self) -> None:
        self._held = False
