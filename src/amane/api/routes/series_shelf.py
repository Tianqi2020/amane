"""(fork) 片库「系列」页签: 每个系列一行, 海报模式另按系列取影片 (``GET /metadata?series_id=``)."""

from typing import Annotated

from fastapi import APIRouter, Query

from ...db.models import SortOrder
from ...db.repos import SeriesShelfSort
from ..deps import RepoDep
from ..models.series_shelf import SeriesShelfItem, SeriesShelfListResponse

router = APIRouter(prefix="/series-shelf", tags=["series-shelf"])


@router.get("")
async def list_series_shelf(
    repo: RepoDep,
    search: Annotated[str | None, Query(description="系列名 (或它的中文版) 包含这段文字")] = None,
    favorite: Annotated[bool, Query(description="只列收藏的系列 (片库里还没有影片的也列出)")] = False,
    sort_by: Annotated[SeriesShelfSort, Query(description="latest 最新一部的发行日 / name 名字 / count 影片数")] = (
        SeriesShelfSort.LATEST
    ),
    order: Annotated[SortOrder, Query()] = SortOrder.DESC,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
) -> SeriesShelfListResponse:
    rows, total = await repo.series_shelf(
        search=search.strip() if search else None,
        favorite=favorite,
        sort_by=sort_by,
        order=order,
        offset=offset,
        limit=limit,
    )
    progress = await repo.series_catalog_progress([row.id for row in rows])
    return SeriesShelfListResponse(
        items=[
            SeriesShelfItem(
                id=row.id,
                name=row.name,
                is_favorite=row.is_favorite,
                count=row.count,
                total_works=progress[row.id].total if row.id in progress else None,
                owned_works=progress[row.id].owned if row.id in progress else None,
                release_first=row.release_first,
                release_last=row.release_last,
                studio=row.studio,
                latest_id=row.latest_id,
                latest_number=row.latest_number,
            )
            for row in rows
        ],
        total=total,
    )
