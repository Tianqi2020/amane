"""(fork) 取过、没取到的图片网址过多久再试. 判据只来自第一层 ``resource_fetches`` 里这个网址的历次 GET, 不另存状态.

- 上游答复没有 (404 / 410): 第一次后隔 ``GONE_FIRST``; 过了这段时间又答复没有, 隔 ``GONE_AGAIN``.
- 连不上 (没有 HTTP 应答: 连接、TLS、DNS): 隔 ``UNREACHABLE_FIRST``, 每过一轮等待仍连不上就乘 ``UNREACHABLE_FACTOR``, 上限 ``MAX_DELAY``.
- 403 / 429 / 5xx 不计也不清零; 取到了、或下到了别的内容 (占位图等), 从头算起.

一轮等待之内的重复失败 (早先的连续重取、用户手动重取) 只算一次.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from ..sources import resource_context as rc

__all__ = ["Backoff", "pending_backoff"]

GONE_FIRST = timedelta(days=1)
GONE_AGAIN = timedelta(days=30)
UNREACHABLE_FIRST = timedelta(hours=1)
UNREACHABLE_FACTOR = 4
MAX_DELAY = timedelta(days=30)
_GONE_STATUSES = frozenset({404, 410})

type Cause = Literal["gone", "unreachable"]


@dataclass(frozen=True)
class Backoff:
    cause: Cause
    status: int | None
    until: datetime


@dataclass
class _Run:
    steps: int
    counted: datetime
    """上一次计入轮数的失败时间."""
    last: datetime
    status: int | None


def _delay(cause: Cause, steps: int) -> timedelta:
    if cause == "gone":
        return GONE_FIRST if steps == 1 else GONE_AGAIN
    delay = UNREACHABLE_FIRST
    for _ in range(steps - 1):
        delay = min(delay * UNREACHABLE_FACTOR, MAX_DELAY)
    return delay


def _cause(row: Mapping[str, Any]) -> Cause | None:
    status = row.get("http_status")
    if status in _GONE_STATUSES:
        return "gone"
    detail = row.get("detail") or {}
    if status is None and detail.get("download") == "failed" and "defect" not in detail:
        return "unreachable"
    return None


def pending_backoff(history: Sequence[Mapping[str, Any]], *, now: datetime | None = None) -> Backoff | None:
    """``history`` 是一个网址历次的 GET 观测, 旧的在前, ``detail`` 已解析. 现在还不该再取时返回原因与到期时间."""
    runs: dict[Cause, _Run] = {}
    latest: Cause | None = None
    for row in history:
        if row.get("outcome") != rc.OUTCOME_HTTP_ERROR:
            runs.clear()
            latest = None
            continue
        if (cause := _cause(row)) is None:
            continue
        at = datetime.fromisoformat(str(row["fetched_at"]))
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        status = row.get("http_status")
        run = runs.get(cause)
        if run is None:
            runs[cause] = _Run(1, at, at, status)
        else:
            if at - run.counted >= _delay(cause, run.steps):
                run.steps += 1
                run.counted = at
            run.last, run.status = at, status
        latest = cause
    if latest is None:
        return None
    run = runs[latest]
    until = run.last + _delay(latest, run.steps)
    return Backoff(latest, run.status, until) if (now or datetime.now(UTC)) < until else None
