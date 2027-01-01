"""(fork, Q605) 启动补做放在后台跑时的写请求闸: 页面和只读接口照常, 写请求等补做做完再放行.

补做改库、挪文件的步骤按「期间没有别的写入」写的, 所以不让写请求插进来. 任务引擎的状态与「上次没做完」
两个只读接口也一起等: 补做没完时它们给出的还不是最终结果.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_WAITING_READS = frozenset({"/api/tasks/resume", "/api/tasks/worker"})
FAILED_DETAIL = "启动补做出错了, 现在不接受改动. 请看告警栏和日志, 然后重启程序."


class StartupGate:
    def __init__(self) -> None:
        self._done = asyncio.Event()
        self.failed = False

    def finish(self, *, failed: bool = False) -> None:
        self.failed = failed
        self._done.set()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    async def wait(self) -> None:
        await self._done.wait()


def _waits(scope: Scope) -> bool:
    path: str = scope["path"]
    if not path.startswith("/api/"):
        return False
    return scope["method"] not in _READ_METHODS or path in _WAITING_READS


class StartupGateMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _waits(scope):
            gate: StartupGate | None = getattr(scope["app"].state, "startup_gate", None)
            if gate is not None:
                await gate.wait()
                if gate.failed and scope["method"] not in _READ_METHODS:
                    await JSONResponse({"detail": FAILED_DETAIL}, status_code=503)(scope, receive, send)
                    return
        await self.app(scope, receive, send)
