"""(fork) 同步接口里会动图片 / 缓存 / 外部站点的操作: 暂停处理中的影片一律 409."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import HTTPException

from ...db.holds import HELD_LABEL

if TYPE_CHECKING:
    from ...db.repository import Repository


async def require_not_held(repo: Repository, metadata_id: int) -> None:
    if await repo.held_metadata_ids([metadata_id]):
        raise HTTPException(status_code=409, detail=HELD_LABEL)
