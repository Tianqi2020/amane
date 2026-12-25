"""(fork) 分类改名 / 合并之后, 已经写进媒体库的 NFO 怎么跟上.

写媒体库只由用户发起: 用户自己提交的查重、合并、演员重刮 (载荷 ``sync_nfo``) 按设置 ``facet_dedup.sync_nfo`` 排 ``NFO_FIELD_SYNC`` 就地改;
自动入口 (规则重跑、批量刮削后与空闲时的查重、模型恢复后的重试、刮削带出的演员刮削...) 一律不改文件, 只排受影响影片的过期检查 (只读清单与主库),
把这些 NFO 标成「需要重写」, 等用户下次整理或自己同步.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ..db.models import TaskType
from ..library.outputs import get_outputs
from .nfo_field_sync import nfo_sync_payload

if TYPE_CHECKING:
    from collections.abc import Collection

    from ..db.repo_types import FacetChange
    from ..db.repository import Repository

__all__ = ["follow_nfo", "mark_nfo_stale"]


async def follow_nfo(repo: Repository, change: FacetChange, *, sync_nfo: bool, enabled: bool) -> bool:
    """``sync_nfo``: 任务是用户发起的; ``enabled``: 设置 ``facet_dedup.sync_nfo``. 返回有没有排 NFO 同步.

    每合并一组就立刻排: 任务中途取消或出错时已完成的合并也不会漏."""
    payload = nfo_sync_payload(change.renames, change.metadata_ids)
    if payload is None:
        return False
    if sync_nfo:
        if enabled:
            await repo.create_task(TaskType.NFO_FIELD_SYNC, payload, priority=-1)
        return enabled
    await mark_nfo_stale(repo, payload.metadata_ids)
    return False


async def mark_nfo_stale(repo: Repository, metadata_ids: Collection[int]) -> None:
    """不改文件, 只排过期检查, 把这些影片已写出的 NFO 标成「需要重写」."""
    store = get_outputs()
    if store.enabled and (written := await asyncio.to_thread(store.films_with_nfo, list(metadata_ids))):
        await repo.queue_outputs_stale_check(written)
