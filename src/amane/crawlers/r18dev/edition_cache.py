"""(fork) 一次刮削内共用 r18 镜像的同片商品查询 (台账 Q179): DMM (按选定页 cid 为锚) 与 r18dev (按它选中的主行为锚) 各查一次, 结果相同.

处理器在一次刮削外层开 ``edition_rows_scope``, 其中创建的任务继承该上下文, 两个来源按「番号 + 锚点 cid」共用一份结果; 不在作用域内 (单独调用、单测) 不缓存.
查询失败不缓存 (异常照常抛给第一个调用方, 后来者自己重试); 同键并发的调用串行, 后到的直接用先到的结果.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

__all__ = ["cached_edition_rows", "edition_rows_scope"]


@dataclass
class _Entry:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    rows: list[dict] | None = None


_SCOPE: ContextVar[dict[tuple[str, str | None], _Entry] | None] = ContextVar("amane_edition_rows", default=None)


@contextmanager
def edition_rows_scope() -> Generator[None]:
    """块内 (含其中创建的任务) 同一部片的镜像商品查询只做一次."""
    token = _SCOPE.set({})
    try:
        yield
    finally:
        _SCOPE.reset(token)


async def cached_edition_rows(
    number: str, anchor_cid: str | None, load: Callable[[], Awaitable[list[dict]]]
) -> list[dict]:
    """作用域内按 ``(番号, 锚点 cid)`` 共用 ``load`` 的结果; 返回浅拷贝, 调用方改行不影响别人."""
    scope = _SCOPE.get()
    if scope is None:
        return await load()
    entry = scope.setdefault((number, anchor_cid), _Entry())
    async with entry.lock:
        if entry.rows is None:
            entry.rows = await load()
        return [dict(row) for row in entry.rows]
