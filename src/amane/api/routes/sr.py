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
        description=(
            "带旧标记 (早先被就地覆盖了原图) 的资源总数, 不论是不是海报: 任务会先从来源重新下载原图写回原位, "
            "再把以它为源的裁切海报按原图重新裁切"
        )
    )
    legacy_originals: int = Field(description="其中有来源地址的 (封面、海报、剧照等) 资源数")
    legacy_crops: int = Field(description="其中裁切派生的资源数")
    legacy_backoff: int = Field(description="其中上次取回失败、还在退避期的资源数")


@router.get("/pending")
async def get_sr_pending(
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
    library_id: Annotated[int | None, Query(description="只统计该库; 缺省为全部库")] = None,
) -> SrPendingResponse:
    """与任务 ``poster_upscale`` 同一判定 (不含 ``force``); 未启用时仍按阈值统计, 并在 ``enabled`` 标明."""
    sr = config.hot.sr
    store = runtime.resource_store
    found = await find_pending_posters(repo, store, sr, library_id=library_id)
    legacy = [r for r in await store.list_all() if store.has_legacy_marker(r)]
    originals = [r for r in legacy if r.url.startswith(("http://", "https://"))]
    return SrPendingResponse(
        enabled=sr.enabled,
        pending_posters=len(found),
        pending_media_files=sum(len(c.media) for c in found),
        legacy_inplace=len(legacy),
        legacy_originals=len(originals),
        legacy_crops=len(legacy) - len(originals),
        legacy_backoff=sum(1 for r in originals if not store.restore_due(r)),
    )
