"""(fork) 「一时资源不够」的失败 (连接池等待超时、数据库被锁、磁盘忙): 不算任务失败, 退回队列隔一段时间再来, 次数有上限.

状态记在任务 ``result`` 的 ``_transient`` 键 (次数、最早可再认领的时刻), 随库保存, 重启不丢, 不需要迁移.

(fork) 网络类暂时失败 (超时、连不上、5xx、429、代理没开) 走同一套次数和间隔, 见 ``network_reason``; 登录失效、人机验证、地区封锁、
参数错误不在内, 不自动重试.
"""

from __future__ import annotations

import re

import httpx
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from .enums import TaskType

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


NETWORK_RETRY_TYPES: frozenset[TaskType] = frozenset(
    {
        TaskType.SCRAPE,
        TaskType.ACTOR_SCRAPE,
        TaskType.REFRESH,
        TaskType.SERIES_REFRESH,
        TaskType.PERFORMER_FLAG_SYNC,
        TaskType.VIDEO_INFO_BACKFILL,
        TaskType.ACTOR_OVERVIEW_TRANSLATE,
        TaskType.ACTOR_PUSH,
        TaskType.FACET_DEDUP,
        TaskType.FACET_NAMES_SYNC,
        TaskType.GENRE_CANONICALIZE,
        TaskType.TAG_TRANSLATE_LEFTOVER,
        TaskType.NAME_LOCALIZE,
        TaskType.NFO_FIELD_SYNC,
        TaskType.R18_IMPORT,
        TaskType.SEMANTIC_INDEX,
        TaskType.CLOUD115_SCAN,
    }
)
"""网络类失败后自动再试的类型: 重跑只补没做成的部分或结果相同. 整理、删除、弃置、写站点账号、下载附件的不在内."""

NETWORK_SITE_REASONS = frozenset({"timeout", "network", "server_error", "rate_limited"})
"""``net.errors.FailureReason`` 里属网络类暂时失败的值."""

_NETWORK_TEXT = re.compile(
    r"curl: \((?:5|6|7|18|28|35|52|55|56|92|97)\)"
    r"|WinError (?:53|64|121|1225|1231|1232|10051|10054|10060|10061|10065)\b"
    r"|Connect(?:Error|Timeout)|ReadTimeout|WriteTimeout|ProxyError|APIConnectionError|APITimeoutError"
    r"|Connection (?:refused|reset|aborted|error)|timed out"
    r"|HTTP(?: Error)? (?:429|500|502|503|504)\b"
    r"|连不上|连接超时|请求超时",
    re.IGNORECASE,
)
_NETWORK_WINERRORS = frozenset({53, 64, 121, 1225, 1231, 1232, 10051, 10054, 10060, 10061, 10065})
_NETWORK_CLASS_NAMES = frozenset({"APIConnectionError", "APITimeoutError", "InternalServerError", "RateLimitError"})


def _network_error(error: BaseException) -> str | bool | None:
    """中文原因; ``False`` = 明确不是网络类 (站点给了别的原因), 不再看文字; ``None`` = 认不出."""
    from .net.errors import SourceError  # 放函数里: 本模块由仓库层引入, 模块级引 ``net`` 会成环

    if isinstance(error, SourceError):
        return "网络请求没成功" if str(error.reason) in NETWORK_SITE_REASONS else False
    if isinstance(error, httpx.HTTPStatusError):
        code = error.response.status_code
        return f"对方服务返回 {code}" if code == 429 or code >= 500 else False
    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
        return "连接超时"
    if isinstance(error, (httpx.TransportError, ConnectionError)):
        return "连不上对方服务"
    if isinstance(error, OSError) and getattr(error, "winerror", None) in _NETWORK_WINERRORS:
        return "连不上对方服务"
    if type(error).__name__ in _NETWORK_CLASS_NAMES:
        return "连不上对方服务"
    return None


def network_reason(error: BaseException | str | None) -> str | None:
    """是网络类暂时失败时返回中文原因, 否则 ``None``."""
    if error is None:
        return None
    if isinstance(error, str):
        return "网络请求没成功" if _NETWORK_TEXT.search(error) else None
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        found = _network_error(current)
        if found is False:
            return None
        if isinstance(found, str):
            return found
        current = current.__cause__ or current.__context__
    return network_reason(str(error))
