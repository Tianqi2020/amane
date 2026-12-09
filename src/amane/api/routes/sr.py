"""超分: 整理前检查还有多少海报待超分. 补做本身走任务 ``poster_upscale`` (``POST /tasks``, 定时见 ``/schedules``)."""

from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from ...handlers.poster_upscale import find_pending_posters
from ..deps import ConfigDep, RepoDep, RuntimeDep

router = APIRouter(prefix="/sr", tags=["sr"])


class SrPendingResponse(BaseModel):
    enabled: bool = Field(description="``sr.enabled``: 关闭时批量超分任务不运行")
    pending_posters: int = Field(description="待超分的海报资源数 (按资源去重)")
    pending_media_files: int = Field(description="用到这些海报的影片文件数")
    legacy_inplace: int = Field(
        description="其中早先被就地覆盖了原图的旧资源数 (已计入 pending_posters): 处理时要先从来源重新下载原图"
    )


@router.get("/pending")
async def get_sr_pending(
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
    library_id: Annotated[int | None, Query(description="只统计该库; 缺省为全部库")] = None,
) -> SrPendingResponse:
    """与任务 ``poster_upscale`` 同一判定 (不含 ``force``); 未启用时仍按阈值统计, 并在 ``enabled`` 标明."""
    sr = config.hot.sr
    found = await find_pending_posters(repo, runtime.resource_store, sr, library_id=library_id)
    return SrPendingResponse(
        enabled=sr.enabled,
        pending_posters=len(found),
        pending_media_files=sum(len(c.media) for c in found),
        legacy_inplace=sum(1 for c in found if c.restore),
    )
