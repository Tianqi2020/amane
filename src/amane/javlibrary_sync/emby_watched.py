"""从 Emby / Jellyfin 读播放记录, 更新「看过」的 Emby 来源. 只读: 只发 GET.

- 有观看记录 = 标了已播放、留有续播位置、播放次数大于 0 或有最后播放时间 (用户 12-28: 看完的与中途停下的都算); 多个用户取并集.
- 条目 → 番号: 按文件名识别, 认不出再用上级文件夹名; 认不出的跳过并计数.
- 只有条目还在、记录没了的才清掉 Emby 来源; 条目整个不在了保留 (第一层没有信息不等于没看过).
- 任何一步读不全就什么都不改. 日志只写数量与错误类别, 不写路径、地址与密钥.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol, Self

import structlog

from ..media_server import MediaServerAuthError, MediaServerClient, MediaServerError
from ..parsing.file_info import extract_number
from .codes import fold_key, number_key

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from ..config import MediaServerConfig
    from ..db.repository import Repository

logger = structlog.get_logger()

OK = "ok"
NOT_CONFIGURED = "not_configured"
AUTH_FAILED = "auth_failed"
UNAVAILABLE = "unavailable"


class PlaybackClient(Protocol):
    async def __aenter__(self) -> Self: ...

    async def __aexit__(self, *_: object) -> None: ...

    async def list_user_ids(self) -> list[str]: ...

    async def list_user_videos(self, user_id: str) -> list[dict[str, Any]]: ...


@dataclass(slots=True)
class EmbyReport:
    status: str = OK
    watched: int = 0
    """有观看记录且认出番号的部数."""
    unrecognized: int = 0
    """有观看记录但认不出番号的条目数."""
    removed: int = 0
    """条目还在、记录没了而清掉 Emby 来源的部数."""
    kept: int = 0
    """条目整个不在了而保留原记录的部数."""


def has_record(item: Mapping[str, Any]) -> bool:
    data = item.get("UserData")
    if not isinstance(data, dict):
        return False
    return bool(
        data.get("Played")
        or (data.get("PlaybackPositionTicks") or 0) > 0
        or (data.get("PlayCount") or 0) > 0
        or data.get("LastPlayedDate")
    )


def number_of_path(path: str) -> str | None:
    """服务器上的路径可能是任一种分隔符."""
    parts = [p for p in re.split(r"[\\/]+", path) if p]
    for part in reversed(parts[-2:]):
        if number := extract_number(part):
            return number
    return None


def _played_at(item: Mapping[str, Any]) -> datetime | None:
    value = (item.get("UserData") or {}).get("LastPlayedDate")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


async def refresh_watched(
    repo: Repository,
    cfg: MediaServerConfig,
    client_factory: Callable[[MediaServerConfig], PlaybackClient] = MediaServerClient,
) -> EmbyReport:
    if not cfg.enabled:
        return EmbyReport(status=NOT_CONFIGURED)
    try:
        async with client_factory(cfg) as client:
            users = await client.list_user_ids()
            if not users:
                raise MediaServerError("没有用户")
            items = [item for user in users for item in await client.list_user_videos(user)]
    except MediaServerAuthError:
        logger.warning("emby watched read failed", category=AUTH_FAILED)
        return EmbyReport(status=AUTH_FAILED)
    except MediaServerError:
        logger.warning("emby watched read failed", category=UNAVAILABLE, exc_info=True)
        return EmbyReport(status=UNAVAILABLE)
    present: set[str] = set()
    played: dict[str, tuple[str, datetime | None]] = {}
    unrecognized: set[str] = set()
    for item in items:
        path = item.get("Path")
        number = number_of_path(path) if isinstance(path, str) else None
        if number is None:
            if has_record(item):
                unrecognized.add(str(item.get("Id")))
            continue
        present.add(number_key(number))
        if not has_record(item):
            continue
        folded = fold_key(number)
        key, latest = played.get(folded, (number_key(number), None))
        when = _played_at(item)
        if when is not None and (latest is None or when > latest):
            latest = when
        played[folded] = (key, latest)
    _, removed, kept = await repo.watch_marks_set_emby(dict(played.values()), present)
    report = EmbyReport(watched=len(played), unrecognized=len(unrecognized), removed=removed, kept=kept)
    logger.info(
        "emby watched refreshed",
        watched=report.watched,
        unrecognized=report.unrecognized,
        removed=removed,
        kept=kept,
    )
    return report
