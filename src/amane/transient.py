"""(fork) 「一时资源不够」的失败 (连接池等待超时、数据库被锁、磁盘忙): 不算任务失败, 退回队列隔一段时间再来, 次数有上限.

状态记在任务 ``result`` 的 ``_transient`` 键 (次数、最早可再认领的时刻), 随库保存, 重启不丢, 不需要迁移.
"""

from __future__ import annotations

from sqlalchemy.exc import TimeoutError as PoolTimeoutError

RESULT_KEY = "_transient"

RETRY_DELAYS_S: tuple[float, ...] = (60.0, 300.0, 900.0, 1800.0, 3600.0)
"""第 n 次退回后等多久; 长度即次数上限."""

MARKERS: tuple[tuple[str, str], ...] = (
    ("QueuePool limit of size", "数据库连接不够用"),
    ("database is locked", "数据库被别的写入锁住"),
    ("database table is locked", "数据库被别的写入锁住"),
    ("disk I/O error", "磁盘读写出错 (磁盘忙)"),
    ("旧值归档写不进", "旧值归档写不进"),  # ``db/raw_archive.py`` 的 ``ARCHIVE_ERROR_MARKER``
)
"""(错误文字里的标记, 中文原因)."""


def transient_reason(error: BaseException | str | None) -> str | None:
    """是一时资源不够时返回中文原因, 否则 ``None``. 异常沿 ``__cause__`` / ``__context__`` 找."""
    if error is None:
        return None
    if isinstance(error, str):
        return next((reason for marker, reason in MARKERS if marker in error), None)
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, PoolTimeoutError):
            return MARKERS[0][1]
        found = transient_reason(str(current))
        if found is not None:
            return found
        current = current.__cause__ or current.__context__
    return None
