"""(fork) 取过、没取到的图片网址过多久再试. 判据只来自第一层 ``resource_fetches`` 里这个网址的历次 GET, 不另存状态.

- 上游答复没有 (404 / 410): 第一次后隔 ``GONE_FIRST``; 过了这段时间又答复没有, 之后与占位图同一间隔 (``again``).
- 连不上 (没有 HTTP 应答: 连接、TLS、DNS): 隔 ``UNREACHABLE_FIRST``, 每过一轮等待仍连不上就乘 ``UNREACHABLE_FACTOR``, 上限 ``UNREACHABLE_MAX``.
- 403 / 429 / 5xx、写盘失败、超过大小上限、长度不符不计也不清零; 取到了、或下到了别的内容 (占位图等), 从头算起.

一轮等待之内的重复失败 (早先的连续重取、用户手动重取) 只算一次.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from ..net.http import FAILURE_LENGTH, FAILURE_LOCAL_WRITE, FAILURE_SIZE_CAP
from ..sources import resource_context as rc
from .rejections import RETRY_DAYS

__all__ = ["Backoff", "pending_backoff"]

GONE_FIRST = timedelta(days=1)
UNREACHABLE_FIRST = timedelta(minutes=5)
UNREACHABLE_FACTOR = 4
UNREACHABLE_MAX = timedelta(days=7)
"""不设得更长: 断网或代理坏过之后, 好图床的网址别挡太久."""
_NOT_UNREACHABLE = frozenset({FAILURE_SIZE_CAP, FAILURE_LOCAL_WRITE, FAILURE_LENGTH})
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


def _delay(cause: Cause, steps: int, again: timedelta) -> timedelta:
    if cause == "gone":
        return GONE_FIRST if steps == 1 else again
    delay = UNREACHABLE_FIRST
    for _ in range(steps - 1):
        delay = min(delay * UNREACHABLE_FACTOR, UNREACHABLE_MAX)
    return delay


def _cause(row: Mapping[str, Any]) -> Cause | None:
    status = row.get("http_status")
    if status in _GONE_STATUSES:
        return "gone"
    detail = row.get("detail") or {}
    failed = status is None and detail.get("download") == "failed" and "defect" not in detail
    if failed and detail.get("failure") not in _NOT_UNREACHABLE:
        return "unreachable"
    return None


def pending_backoff(
    history: Sequence[Mapping[str, Any]], *, now: datetime | None = None, again: timedelta = timedelta(days=RETRY_DAYS)
) -> Backoff | None:
    """``history`` 是一个网址历次的 GET 观测, 旧的在前, ``detail`` 已解析. 现在还不该再取时返回原因与到期时间.

    ``again`` 是第二轮起「上游没有」的间隔."""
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
            if at - run.counted >= _delay(cause, run.steps, again):
                run.steps += 1
                run.counted = at
            run.last, run.status = at, status
        latest = cause
    if latest is None:
        return None
    run = runs[latest]
    until = run.last + _delay(latest, run.steps, again)
    return Backoff(latest, run.status, until) if (now or datetime.now(UTC)) < until else None
