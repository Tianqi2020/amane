"""论坛登录状态的落盘记录 (``<data_dir>/forum-state.json``): 只有登录状态与最近登录时间, 没有账号、密码与 cookie.

登录态本身留在浏览器配置目录里, 这里只记「程序最后一次看到的结论」, 重启后界面仍能显示「已登录 / 未登录 / 需要重新验证」.
"""

from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger()


class LoginStatus(StrEnum):
    UNKNOWN = "unknown"
    LOGGED_IN = "logged_in"
    LOGGED_OUT = "logged_out"
    """后台任务发现登录失效 (页面要求登录): 需要重新登录."""
    NEEDS_VERIFY = "needs_verify"
    """后台任务被人机验证挡住 (60 秒内没过): 需要在登录窗口里过一次验证."""


@dataclass(frozen=True, slots=True)
class ForumState:
    status: LoginStatus = LoginStatus.UNKNOWN
    last_login_at: float | None = None
    """最近一次在登录窗口里登录成功的时间 (unix 秒)."""
    updated_at: float | None = None


class ForumStateStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._state: ForumState | None = None

    def get(self) -> ForumState:
        if self._state is None:
            self._state = self._load()
        return self._state

    def _load(self) -> ForumState:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            status = LoginStatus(raw.get("status", LoginStatus.UNKNOWN))
            last = raw.get("last_login_at")
            updated = raw.get("updated_at")
            return ForumState(
                status,
                float(last) if isinstance(last, int | float) else None,
                float(updated) if isinstance(updated, int | float) else None,
            )
        except FileNotFoundError:
            return ForumState()
        except OSError, ValueError, AttributeError:
            logger.warning("forum state unreadable, reset", path=self._path.name)
            return ForumState()

    def _save(self, state: ForumState) -> None:
        self._state = state
        payload = {"status": state.status.value, "last_login_at": state.last_login_at, "updated_at": state.updated_at}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as exc:
            logger.warning("forum state not saved", error=type(exc).__name__)
            with contextlib.suppress(OSError):
                self._path.with_suffix(".tmp").unlink()

    def mark_logged_in(self, now: float | None = None) -> ForumState:
        stamp = time.time() if now is None else now
        state = ForumState(LoginStatus.LOGGED_IN, stamp, stamp)
        self._save(state)
        return state

    def mark(self, status: LoginStatus, now: float | None = None) -> ForumState:
        """后台任务的结论 (登录失效 / 需要验证 / 又能用了); 保留最近登录时间."""
        current = self.get()
        state = ForumState(status, current.last_login_at, time.time() if now is None else now)
        self._save(state)
        return state
