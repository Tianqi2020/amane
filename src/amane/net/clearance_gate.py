"""(fork) 质询后面的站: 对它的直连请求 (图片下载等) 带上盾服务过盾拿到的 cookie, 与取页面走同一路.

``WebClient`` 只认这里的接口; 实现见 ``crawlers/solver_gate.py`` (cookie 从 solver 后端取, 失效了按取页面的流程重新验证).
这类请求不经代理池分配出口, 所以被质询时也不会暂停任何出口. **cookie 是凭据**: 不进日志与异常文字.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class DirectAccess:
    """一次直连要带的东西; cf_clearance 绑定 UA、TLS 指纹与出口, 三者须和过盾时一致."""

    cookies: dict[str, str] = field(repr=False)
    user_agent: str
    impersonate: str
    proxy: str | None = field(repr=False)
    """与取页面直连复用同一个出口; ``None`` = 直连."""
    token: object = field(default=None, repr=False)
    """实现方用来认出是哪一份过盾记录."""


class ClearanceGate(Protocol):
    def handles(self, host: str) -> bool: ...

    async def access(self, url: str) -> DirectAccess:
        """拿不到过盾记录抛 ``RequestError`` (不发请求)."""
        ...

    def succeeded(self, url: str, access: DirectAccess) -> None: ...

    def rejected(self, url: str, access: DirectAccess, reason: str) -> None:
        """站点不认这份记录了: 作废, 下一次 ``access`` 重新验证."""
        ...
