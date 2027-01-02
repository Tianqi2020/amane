"""(fork) 时间的时区补齐: 库里读回来的时间可能不带时区, 按 UTC 看."""

from datetime import UTC, datetime


def as_utc(value: datetime) -> datetime:
    """没带时区的按 UTC 补上; 带时区的原样返回."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
