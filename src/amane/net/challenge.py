"""已确认被 Cloudflare 质询挡住的来源记忆: 带过期时间, 并与当时发出的 cookie 绑定.

记忆随浏览器池存活 (网络栈热重建不丢), 但不永久: 到期后下一个请求重新直连试一次, 站点放宽了就回到直连.
记录同时带 cookie 签名: 来源的 cookie 变了 (例如导入了新的 cf_clearance), 旧结论不再适用, 重新直连试探.
"""

from __future__ import annotations

import hashlib
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

DEFAULT_CHALLENGE_TTL_S = 12 * 3600.0

pause_bypass: ContextVar[bool] = ContextVar("amane_browser_pause_bypass", default=False)
"""(fork, Q229) 用户主动发起的检查 (连接测试、登录检测) 设为真: 绕过浏览器池的失败暂停, 照常发请求; 不计入也不改变暂停状态."""


def cookie_signature(cookies: Mapping[str, str] | None) -> str:
    """有效 cookie 的摘要 (名与值); 没有 cookie 时为空串. 只用于比对, 不落盘不进日志."""
    if not cookies:
        return ""
    digest = hashlib.sha256()
    for name in sorted(cookies):
        digest.update(f"{name}={cookies[name]}\n".encode())
    return digest.hexdigest()


class ChallengeMemory:
    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_CHALLENGE_TTL_S,
        reprobe_s: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._reprobe_s = reprobe_s
        self._clock = clock
        self._entries: dict[str, tuple[float, str]] = {}
        self._next_probe: dict[str, float] = {}

    def add(self, scope: str, signature: str = "") -> None:
        now = self._clock()
        self._entries[scope] = (now + self._ttl_s, signature)
        if self._reprobe_s > 0:
            self._next_probe[scope] = now + self._reprobe_s

    def probe_pending(self, scope: str, signature: str = "") -> bool:
        """同 ``probe_due`` 但不消耗这次重探机会."""
        return (
            self._reprobe_s > 0 and self.active(scope, signature) and self._clock() >= self._next_probe.get(scope, 0.0)
        )

    def probe_due(self, scope: str, signature: str = "") -> bool:
        """记忆仍有效、但已过了重探间隔: 返回真并把下次重探推后 (同一时刻只放行一个请求去直连试探).

        质询常是一时的 (限速 / 出口 / 指纹), 记忆却要保持 12 小时, 期间每个请求都白走一趟 solver; 间隔 ``reprobe_s`` 为 0 时关闭.
        """
        if self._reprobe_s <= 0 or not self.active(scope, signature):
            return False
        now = self._clock()
        if now < self._next_probe.get(scope, 0.0):
            return False
        self._next_probe[scope] = now + self._reprobe_s
        return True

    def discard(self, scope: str) -> None:
        self._entries.pop(scope, None)
        self._next_probe.pop(scope, None)

    def active(self, scope: str, signature: str = "") -> bool:
        """该来源在此 cookie 签名下仍记着被质询挡住, 且未过期."""
        entry = self._entries.get(scope)
        if entry is None:
            return False
        expires, recorded = entry
        if self._clock() >= expires or recorded != signature:
            del self._entries[scope]
            self._next_probe.pop(scope, None)
            return False
        return True

    def __contains__(self, scope: object) -> bool:
        return isinstance(scope, str) and scope in self._entries and self._clock() < self._entries[scope][0]
