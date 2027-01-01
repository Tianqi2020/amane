"""论坛登录状态的落盘记录 (``<data_dir>/forum-state.json``): 登录状态、最近登录时间与「推迟后的重试」, 没有账号、密码与 cookie.

登录态本身留在浏览器配置目录里, 这里只记「程序最后一次看到的结论」, 重启后界面仍能显示「已登录 / 未登录 / 需要重新验证」.
推迟后的重试时刻 (``retry_at``) 与连续推迟的起点 (``deferred_since``) 也落在这里, 重启后读回; 已过期的下一次检查照常处理.
"""

from __future__ import annotations

import contextlib
import json
import time
from dataclasses import dataclass, replace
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
    retry_at: float | None = None
    """因「用户在用电脑」推迟的搜索的重试时刻 (unix 秒); 没有待重试的为 ``None``."""
    deferred_since: float | None = None
    """连续推迟的起点 (unix 秒)."""
    visited_at: float | None = None
    """(fork, Q588) 最近一次顺利用上登录态的时间 (unix 秒); 定期续期按它算."""


def _stamp(raw: object) -> float | None:
    return float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else None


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
            return ForumState(
                status,
                _stamp(raw.get("last_login_at")),
                _stamp(raw.get("updated_at")),
                _stamp(raw.get("retry_at")),
                _stamp(raw.get("deferred_since")),
                _stamp(raw.get("visited_at")),
            )
        except FileNotFoundError:
            return ForumState()
        except OSError, ValueError, AttributeError:
            logger.warning("forum state unreadable, reset", path=self._path.name, exc_info=True)
            return ForumState()

    def _save(self, state: ForumState) -> None:
        self._state = state
        payload = {
            "status": state.status.value,
            "last_login_at": state.last_login_at,
            "updated_at": state.updated_at,
            "retry_at": state.retry_at,
            "deferred_since": state.deferred_since,
            "visited_at": state.visited_at,
        }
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
        current = self.get()
        state = replace(current, status=LoginStatus.LOGGED_IN, last_login_at=stamp, updated_at=stamp)
        self._save(state)
        return state

    def mark(self, status: LoginStatus, now: float | None = None) -> ForumState:
        """后台任务的结论 (登录失效 / 需要验证 / 又能用了); 保留最近登录时间."""
        current = self.get()
        state = replace(current, status=status, updated_at=time.time() if now is None else now)
        self._save(state)
        return state

    def visited(self, now: float | None = None) -> ForumState:
        state = replace(self.get(), visited_at=time.time() if now is None else now)
        self._save(state)
        return state

    def set_deferral(self, retry_at: float | None, deferred_since: float | None) -> ForumState:
        """记下 (或清掉) 推迟后的重试时刻与连续推迟的起点; 登录状态不动. 没变化时不写盘."""
        current = self.get()
        if (current.retry_at, current.deferred_since) == (retry_at, deferred_since):
            return current
        state = replace(current, retry_at=retry_at, deferred_since=deferred_since)
        self._save(state)
        return state
