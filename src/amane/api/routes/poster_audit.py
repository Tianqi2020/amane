"""(fork) 海报体检: 列出该按新规则重取海报的影片 (``media/poster_pick.py``). 重取用 ``POST /tasks/batch/submit`` 或 ``POST /metadata/batch/scrape`` 带 ``parts=["images"]`` (只重新挑选并下载图片, 不请求来源站, 不整理)."""

from fastapi import APIRouter
from pydantic import BaseModel, Field

from ...media.poster_audit import audit_posters
from ..deps import ConfigDep, RepoDep, RuntimeDep

router = APIRouter(prefix="/images", tags=["images"])

_LIST_LIMIT = 5000


class PosterAuditItem(BaseModel):
    metadata_id: int
    number: str
    variant: str = ""
    height: int | None = Field(default=None, description="当前物化海报的高度 (像素); 没物化或读不出为空")
    reasons: list[str] = Field(
        description="below_min (低于 scraping.poster_min_height) / hires_candidate (高度不到 1000 而候选里有没试过的 DMM 高清 ps) / placeholder_url (候选里有占位网址)"
    )


class PosterAuditResponse(BaseModel):
    scanned: int
    total: int
    items: list[PosterAuditItem]
    truncated: bool


@router.get("/poster-audit")
async def get_poster_audit(runtime: RuntimeDep, repo: RepoDep, config: ConfigDep) -> PosterAuditResponse:
    """只读: 当前海报高度低于 ``poster_min_height``、``poster_prefer_hires`` 开着时可能换成更高清的、候选里有占位网址的影片."""
    scraping = config.hot.scraping
    report = await audit_posters(
        runtime.resource_store, repo, min_height=scraping.poster_min_height, prefer_hires=scraping.poster_prefer_hires
    )
    return PosterAuditResponse(
        scanned=report.scanned,
        total=len(report.items),
        items=[
            PosterAuditItem(
                metadata_id=i.metadata_id, number=i.number, variant=i.variant, height=i.height, reasons=i.reasons
            )
            for i in report.items[:_LIST_LIMIT]
        ],
        truncated=len(report.items) > _LIST_LIMIT,
    )
