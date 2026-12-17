"""(fork) 主机门的演员优先: 演员刮削发出的请求在主机门 (``archive.ArchiveGate``) 前排队时先于影片刮削.

排队用的 ``PrioritySemaphore`` 在 ``concurrency/priority.py`` (同时按任务优先级排, 规则与防饿死见那里); 这里只留「是不是演员请求」的标记.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Protocol

from ..concurrency.priority import PrioritySemaphore

__all__ = ["PrioritySemaphore", "actor_request", "fetch_as_actor"]

actor_request: ContextVar[bool] = ContextVar("amane_actor_request", default=False)
"""当前上下文是不是演员刮削发出的请求 (``ActorCrawler.fetch`` 里置位); 主机门据此给请求定优先级."""


class _NameFetcher[T](Protocol):
    async def fetch(self, name: str, /) -> T: ...


async def fetch_as_actor[T](crawler: _NameFetcher[T], name: str) -> T:  # (fork)
    """调用演员来源的 ``fetch`` 并标为演员请求: 子类重写了 ``fetch`` (sougouwiki / avwiki_perfect) 也盖得住."""
    token = actor_request.set(True)
    try:
        return await crawler.fetch(name)
    finally:
        actor_request.reset(token)
