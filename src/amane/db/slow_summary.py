"""(fork) 慢提交 / 慢语句按类合并: 同一类每分钟一条汇总 (条数、最慢、是谁), 特别慢的才单独写.

原来每条提交都写一行, 一天几千到上万行, 把别的告警淹了.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from collections.abc import Callable

logger = structlog.get_logger()

WINDOW_S = 60.0
ALONE_MS = 5000.0
"""单次超过这么久的照旧单独写一条."""

_VERB = re.compile(r"\s*(BEGIN IMMEDIATE|INSERT INTO|UPDATE|DELETE FROM|SELECT|WITH|PRAGMA)\b\s*(\w+)?", re.IGNORECASE)
_FROM = re.compile(r"\bFROM\s+(\w+)", re.IGNORECASE)


def statement_kind(statement: str) -> str:
    """``SELECT tasks`` / ``UPDATE actors`` 这样的类别."""
    match = _VERB.match(statement)
    if match is None:
        return statement[:30]
    verb = match.group(1).upper()
    if verb in ("SELECT", "WITH"):
        table = _FROM.search(statement)
        return f"{verb} {table.group(1)}" if table else verb
    if verb == "BEGIN IMMEDIATE":
        return verb
    return f"{verb} {match.group(2) or ''}".strip()


@dataclass
class _Bucket:
    count: int = 0
    total_ms: float = 0.0
    slowest_ms: float = 0.0
    fields: dict[str, Any] = field(default_factory=dict)


class SlowSummary:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._since = 0.0
        self._timer: asyncio.TimerHandle | None = None

    def add(self, event: str, kind: str, duration_ms: float, **fields: Any) -> None:
        if self._buckets and self._clock() - self._since >= WINDOW_S:
            self.flush()
        if duration_ms >= ALONE_MS:
            logger.warning(
                event, kind=kind, duration_ms=round(duration_ms, 1), count=1, total_ms=round(duration_ms, 1), **fields
            )
            return
        if not self._buckets:
            self._since = self._clock()
            self._schedule()
        bucket = self._buckets.setdefault((event, kind), _Bucket())
        bucket.count += 1
        bucket.total_ms += duration_ms
        if duration_ms >= bucket.slowest_ms:
            bucket.slowest_ms, bucket.fields = duration_ms, fields

    def _schedule(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 没有事件循环: 下一条到来时补写
        self._timer = loop.call_later(WINDOW_S, self.flush)

    def flush(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        buckets, self._buckets = self._buckets, {}
        for (event, kind), bucket in buckets.items():
            logger.warning(
                event,
                kind=kind,
                count=bucket.count,
                total_ms=round(bucket.total_ms, 1),
                duration_ms=round(bucket.slowest_ms, 1),
                **bucket.fields,
            )
