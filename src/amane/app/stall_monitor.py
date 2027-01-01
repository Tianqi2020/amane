"""(fork, Q425) 片库读写卡住的告警: 定时看 ``concurrency/stall`` 里久无进展的读写, 按媒体库报, 恢复后撤掉."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..concurrency import stall
from ..utils.path import path_is_under
from .alerts import CODE_LIBRARY_IO_STUCK

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from ..db.models import Library
    from .alerts import AlertBoard

logger = structlog.get_logger()


async def watch_library_io(
    alerts: AlertBoard, libraries: Callable[[], Awaitable[Sequence[Library]]], *, every: float = 1.0
) -> None:
    raised: dict[str, str] = {}
    """告警键 → 库名 (不在任何库里的是目录)."""
    try:
        while True:
            await asyncio.sleep(every)
            try:
                await _sync(alerts, libraries, raised)
            except Exception:
                logger.warning("library io watch failed", exc_info=True)
    finally:
        for key in raised:
            alerts.clear(key)


async def _sync(
    alerts: AlertBoard, libraries: Callable[[], Awaitable[Sequence[Library]]], raised: dict[str, str]
) -> None:
    paths = stall.stuck()
    now: dict[str, tuple[str, Path]] = {}
    if paths:
        known = await libraries()
        for path in paths:
            hit = [lib for lib in known if any(path_is_under(path, root) for root in lib.roots)]
            for lib in hit:
                now.setdefault(f"{CODE_LIBRARY_IO_STUCK}:{lib.id}", (lib.name, path))
            if not hit:  # 弃置的归档目录等
                now.setdefault(f"{CODE_LIBRARY_IO_STUCK}:{path.parent}", (str(path.parent), path))
    for key, (name, path) in now.items():
        if key not in raised:
            raised[key] = name
            logger.warning("library io stuck, still waiting", library=name, path=str(path))
        alerts.raise_alert(key, CODE_LIBRARY_IO_STUCK, "warning", library=name)
    for key in [k for k in raised if k not in now]:
        logger.info("library io recovered", library=raised.pop(key))
        alerts.clear(key)
