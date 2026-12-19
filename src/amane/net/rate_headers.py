"""(fork) 按站点响应头自适应限速: ``X-RateLimit-*`` / ``RateLimit-*`` / ``Retry-After``.

站点在响应里带了剩余额度时, 限速器按它放慢或暂停, 而不是只按设置里的固定速率盲发:

- 记录: 每个限速桶 (主机 × 出口, 与 ``net/bucket_stats.py`` 同一个键; 账号站一个账号固定一个出口, 所以桶也就是 站点 × 账号 × 出口)
  最近一次的 ``limit`` / ``remaining`` / ``reset``; 日志只在第一次见到、额度耗尽、被 429 / 503 叫停时、以及每隔 ``log_interval`` 秒汇总一条,
  不刷屏; ``snapshot`` 给状态接口看各桶最近的数值.
- 放慢: 剩余额度占总额度的比例低于 ``slow_fraction`` (没给总额度时剩余不足 ``SLOW_ABSOLUTE``) 时, 把剩下的额度摊到 reset 之前
  (每个请求之间至少隔 ``reset 剩余秒数 / (剩余 + 1)``); 额度用完就等到 reset 再发.
- 叫停: 429 / 503 带 ``Retry-After`` 的, 整个桶等到它说的时间 (别的任务也一样, 不是只有失败的那个请求重试时才等); 单次等待封顶 ``max_wait``.
- 没给这些头的站点没有任何记录, 也不会被等, 行为同以前.

只管「发出前等多久」: 许可仍由原来的限速器 / 并发名额发 (``WebClient._send`` 在取到许可之后调 ``pause``), 不另起一套限速.
纯逻辑, 时钟与睡眠可注入 (测试用).
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from ..config.manager import NetworkConfig


logger = structlog.get_logger()


def parse_retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """``Retry-After`` 头 (整数秒或 HTTP 日期) 换算成还要等的秒数; 缺失 / 无法解析 / 已过期 (非正数) 返回 ``None``."""
    if not value or not value.strip():
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        seconds = float(text)
    else:
        try:
            when = parsedate_to_datetime(text)
            if (
                when.tzinfo is None
            ):  # ``-0000`` 等无时区写法: 按 UTC 算 (朴素 datetime 的 timestamp() 在 Windows 上可能抛 OSError)
                when = when.replace(tzinfo=UTC)
            seconds = when.timestamp() - (time.time() if now is None else now)
        except TypeError, ValueError, OverflowError, OSError:
            return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


RATE_HEADERS_KEY = "rate_headers"
"""``ExitHealth.extra`` 里的名字 (会话级, 热重载保留, 重启清零)."""

SLOW_ABSOLUTE = 3
"""站点没给总额度 (只有 remaining) 时, 剩余不足这么多才开始放慢."""
_EPOCH_MIN = 1_000_000_000
"""reset 大于它按「到期的 Unix 时间」算, 否则按「还有多少秒」算."""
_EPOCH_MS_MIN = 1_000_000_000_000

_LIMIT_NAMES = ("x-ratelimit-limit", "ratelimit-limit", "x-rate-limit-limit", "x-ratelimit-limit-requests")
_REMAINING_NAMES = (
    "x-ratelimit-remaining",
    "ratelimit-remaining",
    "x-rate-limit-remaining",
    "x-ratelimit-remaining-requests",
)
_RESET_NAMES = ("x-ratelimit-reset", "ratelimit-reset", "x-rate-limit-reset", "x-ratelimit-reset-requests")
_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)")
_STRUCTURED = re.compile(r"(\w+)\s*=\s*(\d+)")
_UNIT_SECONDS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}


@dataclass(frozen=True, slots=True)
class RateInfo:
    """一个响应里读到的限速信息; 字段缺失为 ``None``."""

    limit: int | None = None
    remaining: int | None = None
    reset_in: float | None = None
    """距额度重置还有多少秒 (已按「Unix 时间 / 秒数 / 时长」三种写法换算)."""
    retry_after: float | None = None

    @property
    def present(self) -> bool:
        return any(v is not None for v in (self.limit, self.remaining, self.reset_in, self.retry_after))


def _first(headers: Mapping[str, str | None], names: tuple[str, ...]) -> str | None:
    lowered = {k.lower(): v for k, v in headers.items()}
    for name in names:
        value = lowered.get(name)
        if value is not None and value.strip():
            return value.strip()
    return None


def _number(value: str | None) -> int | None:
    if value is None:
        return None
    match = re.match(r"\s*(\d+)", value)
    return int(match.group(1)) if match else None


def _reset_seconds(value: str | None, now_epoch: float) -> float | None:
    """reset 头的写法: 整数秒 / Unix 时间 (秒或毫秒) / ``1m30s`` 这样的时长."""
    if value is None:
        return None
    text = value.strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        number = float(text)
        if number >= _EPOCH_MS_MIN:
            number /= 1000
        return max(0.0, number - now_epoch) if number >= _EPOCH_MIN else number
    parts = _DURATION.findall(text)
    if parts and "".join(f"{n}{u}" for n, u in parts) == text.replace(" ", ""):
        return sum(float(n) * _UNIT_SECONDS[u] for n, u in parts)
    return None


def parse_rate_headers(headers: Mapping[str, str | None], *, now_epoch: float | None = None) -> RateInfo | None:
    """响应头里的限速信息; 什么都没有时 ``None``. 认 ``X-RateLimit-*`` / ``RateLimit-*`` (含 ``x-ratelimit-*-requests``)、结构化的
    ``RateLimit: limit=100, remaining=7, reset=30`` 与 ``Retry-After`` (整数秒或 HTTP 日期)."""
    now = time.time() if now_epoch is None else now_epoch
    limit = _number(_first(headers, _LIMIT_NAMES))
    remaining = _number(_first(headers, _REMAINING_NAMES))
    reset_in = _reset_seconds(_first(headers, _RESET_NAMES), now)
    structured = _first(headers, ("ratelimit",))
    if structured is not None:
        fields = {k.lower(): int(v) for k, v in _STRUCTURED.findall(structured)}
        limit = fields.get("limit", limit)
        remaining = fields.get("remaining", remaining)
        reset_in = float(fields["reset"]) if "reset" in fields else reset_in
    retry_after = parse_retry_after(_first(headers, ("retry-after",)), now=now)
    info = RateInfo(limit=limit, remaining=remaining, reset_in=reset_in, retry_after=retry_after)
    return info if info.present else None


@dataclass(slots=True)
class _Bucket:
    limit: int | None = None
    remaining: int | None = None
    reset_at: float | None = None
    """单调时钟下额度重置的时刻."""
    blocked_until: float = 0.0
    """429 / 503 的 ``Retry-After`` 叫停到什么时刻."""
    seen: int = 0
    seen_since_log: int = 0
    min_remaining: int | None = None
    throttled: int = 0
    """被放慢 / 叫停等过的次数."""
    waited_s: float = 0.0
    last_status: int | None = None
    last_seen: float = 0.0
    last_log: float = float("-inf")
    last_retry_after: float | None = None
    gate: asyncio.Lock = field(default_factory=asyncio.Lock)
    """发出前的等待排队 (一个一个等, 额度才摊得开, 不会醒来后同时发)."""


def apply_rate_settings(tracker: RateHeaderTracker, network: NetworkConfig) -> RateHeaderTracker:
    """把 ``network.rate_header_*`` 设置套到追踪器上 (热重载每次重建网络栈时调; 已记录的数值保留)."""
    tracker.configure(
        enabled=network.rate_header_adapt,
        slow_fraction=network.rate_header_slow_fraction,
        max_wait=network.rate_header_max_wait_seconds,
    )
    return tracker


@dataclass(frozen=True, slots=True)
class RateRow:
    """一个限速桶最近的限速信息 (状态接口用)."""

    host: str
    exit: str
    limit: int | None
    remaining: int | None
    reset_in_s: float | None
    blocked_for_s: float
    seen: int
    throttled: int
    waited_s: float
    last_status: int | None
    last_seen_ago_s: float


@dataclass(slots=True)
class RateHeaderTracker:
    """各限速桶的响应头限速信息与「发出前等多久」."""

    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    enabled: bool = True
    slow_fraction: float = 0.2
    max_wait: float = 300.0
    log_interval: float = 300.0
    _buckets: dict[tuple[str, str], _Bucket] = field(default_factory=dict)

    def configure(
        self,
        *,
        enabled: bool | None = None,
        slow_fraction: float | None = None,
        max_wait: float | None = None,
        log_interval: float | None = None,
    ) -> None:
        """热重载时更新设置 (记录的数值保留)."""
        if enabled is not None:
            self.enabled = enabled
        if slow_fraction is not None:
            self.slow_fraction = slow_fraction
        if max_wait is not None:
            self.max_wait = max_wait
        if log_interval is not None:
            self.log_interval = log_interval

    def observe(
        self,
        host: str,
        exit_label: str,
        status: int,
        headers: Mapping[str, str | None],
        *,
        now_epoch: float | None = None,
    ) -> RateInfo | None:
        """记一个响应. 带了限速头才有记录; 429 / 503 的 ``Retry-After`` 同时叫停整个桶."""
        info = parse_rate_headers(headers, now_epoch=now_epoch)
        if info is None:
            return None
        now = self.clock()
        bucket = self._buckets.setdefault((host, exit_label), _Bucket())
        first = bucket.seen == 0
        bucket.seen += 1
        bucket.seen_since_log += 1
        bucket.last_status = status
        bucket.last_seen = now
        if info.limit is not None:
            bucket.limit = info.limit
        if info.remaining is not None:
            bucket.remaining = info.remaining
            bucket.min_remaining = (
                info.remaining if bucket.min_remaining is None else min(bucket.min_remaining, info.remaining)
            )
        if info.reset_in is not None:
            bucket.reset_at = now + info.reset_in
        urgent = False
        if status in (429, 503) and info.retry_after is not None:
            bucket.blocked_until = max(bucket.blocked_until, now + min(info.retry_after, self.max_wait))
            bucket.last_retry_after = info.retry_after
            urgent = True
        if info.remaining == 0:
            urgent = True
        self._log(host, exit_label, bucket, now, first=first, urgent=urgent)
        return info

    def _log(self, host: str, exit_label: str, bucket: _Bucket, now: float, *, first: bool, urgent: bool) -> None:
        if not (first or urgent or now - bucket.last_log >= self.log_interval):
            return
        bucket.last_log = now
        logger.info(
            "rate limit headers",
            host=host,
            exit=exit_label,
            limit=bucket.limit,
            remaining=bucket.remaining,
            reset_in=None if bucket.reset_at is None else round(max(0.0, bucket.reset_at - now), 1),
            retry_after=bucket.last_retry_after if now < bucket.blocked_until else None,
            seen=bucket.seen_since_log,
            min_remaining=bucket.min_remaining,
            throttled=bucket.throttled,
        )
        bucket.seen_since_log = 0
        bucket.min_remaining = bucket.remaining

    def wait_seconds(self, host: str, exit_label: str, *, hard_only: bool = False) -> float:
        """下一个请求发出前还该等多久; 没有记录 / 没开启 / 额度充足为 0. 单次封顶 ``max_wait``.

        ``hard_only``: 只算「必须等」的 (被 ``Retry-After`` 叫停、额度已用完), 不算「额度低、摊开发」的间隔."""
        bucket = self._buckets.get((host, exit_label))
        if not self.enabled or bucket is None:
            return 0.0
        now = self.clock()
        if bucket.blocked_until > now:
            return min(bucket.blocked_until - now, self.max_wait)
        if bucket.remaining is None or bucket.reset_at is None or bucket.reset_at <= now:
            return 0.0
        left = bucket.reset_at - now
        if bucket.remaining <= 0:
            return min(left, self.max_wait)
        if hard_only:
            return 0.0
        if bucket.limit:
            slow = bucket.remaining / bucket.limit <= self.slow_fraction
        else:
            slow = bucket.remaining <= SLOW_ABSOLUTE
        return min(left / (bucket.remaining + 1), self.max_wait) if slow else 0.0

    async def pause(self, host: str, exit_label: str) -> float:
        """发出前按响应头等一等 (在拿到限速许可与并发名额之后调); 返回等了多少秒.

        同一个桶的等待者一个一个等 (醒来后各自再发, 额度才摊得开). 先等一次 (叫停 / 用完等到解除, 额度低就隔一个间隔), 之后只在仍被
        叫停 / 额度仍用完时再等 (别人刚收到新的叫停), 累计不超过 ``max_wait``. 发出前本地先扣一个额度, 并发的后来者看得到."""
        bucket = self._buckets.get((host, exit_label))
        if bucket is None or not self.enabled:
            return 0.0
        waited = 0.0
        async with bucket.gate:
            seconds = self.wait_seconds(host, exit_label)
            while seconds > 0 and waited < self.max_wait:
                seconds = min(seconds, self.max_wait - waited)
                bucket.throttled += 1
                bucket.waited_s += seconds
                waited += seconds
                await self.sleep(seconds)
                seconds = self.wait_seconds(host, exit_label, hard_only=True)
            if bucket.remaining is not None and bucket.remaining > 0:
                bucket.remaining -= 1
        return waited

    def snapshot(self) -> list[RateRow]:
        """各桶最近的限速信息, 最近见到的在前."""
        now = self.clock()
        rows = [
            RateRow(
                host=host,
                exit=exit_label,
                limit=b.limit,
                remaining=b.remaining,
                reset_in_s=None if b.reset_at is None else round(max(0.0, b.reset_at - now), 1),
                blocked_for_s=round(max(0.0, b.blocked_until - now), 1),
                seen=b.seen,
                throttled=b.throttled,
                waited_s=round(b.waited_s, 1),
                last_status=b.last_status,
                last_seen_ago_s=round(now - b.last_seen, 1),
            )
            for (host, exit_label), b in self._buckets.items()
        ]
        rows.sort(key=lambda r: (r.last_seen_ago_s, r.host, r.exit))
        return rows
