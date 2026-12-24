"""(fork) 媒体库目录打不开超过一会儿就进告警栏, 恢复后自动撤掉."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import structlog

from .. import failures
from ..library.presence import RootState, probe_root

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger(__name__)

CHECK_SECONDS = 30.0
THRESHOLD = 3
"""连续这么多次打不开才报 (约一分半), 免得网络盘抖一下就亮."""
PROBE_TIMEOUT = 20.0


async def _reachable(root: str) -> bool:
    try:
        state = await asyncio.wait_for(asyncio.to_thread(probe_root, root), PROBE_TIMEOUT)
    except TimeoutError:
        return False
    return state is not RootState.UNREACHABLE


async def check_roots(repo: Repository) -> None:
    for library in await repo.list_libraries():
        dead = [root for root in library.roots if not await _reachable(root)]
        key = f"library_root:{library.id}"
        if dead:
            failures.note(
                key,
                f"媒体库「{library.name}」的目录打不开",
                "、".join(dead),
                threshold=THRESHOLD,
                hint="检查网络盘或硬盘有没有接上; 恢复后自动撤掉, 库里的记录不会删",
            )
        else:
            failures.ok(key)


async def run(repo: Repository, interval: float = CHECK_SECONDS) -> None:
    while True:
        try:
            await check_roots(repo)
        except Exception:
            logger.warning("library root check failed", exc_info=True)
        await asyncio.sleep(interval)
