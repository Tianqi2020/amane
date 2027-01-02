"""(fork, Q135) 记下这段时间改过的 NFO, 任务结束时让 Emby 刷新对应条目.

Emby 对锁定的条目点「刷新元数据」不重读 NFO, 开着 NFO 保存器还会把旧内容写回去; 开关 ``media_server.refresh_after_nfo``
默认关 (用户 12-12: 导入 Emby 时再处理, D0267).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .media_server import MediaServerClient, MediaServerError

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import MediaServerConfig

logger = structlog.get_logger()

_LIMIT = 100_000
_changed: dict[str, None] = {}


def note(nfo: Path) -> None:
    """NFO 写完后调 (任何线程)."""
    if len(_changed) < _LIMIT:
        _changed[str(nfo)] = None


def drain() -> list[Path]:
    paths: list[Path] = []
    while _changed:
        paths.append(Path(_changed.popitem()[0]))
    return paths


async def refresh_changed_nfos(
    config: MediaServerConfig, *, client_factory: Callable[[MediaServerConfig], MediaServerClient] = MediaServerClient
) -> None:
    """开关开着且配置了服务器时刷新; 否则只清空记下的. 服务器出错只记日志, 不影响任务结果."""
    paths = drain()
    if not paths or not config.enabled or not config.refresh_after_nfo:
        return
    try:
        async with client_factory(config) as client:
            missed = await client.refresh_nfos(paths)
    except MediaServerError as exc:
        logger.warning("emby refresh failed", count=len(paths), error=str(exc))
        return
    if missed:
        logger.warning("emby items not found for changed nfo", count=len(missed), first=str(missed[0]))
