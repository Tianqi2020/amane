"""共演待审: 名单不空时漏掉的共演里, 只有一个独立来源列了、或身份定不下的 (``costar_records`` 里 ``pending`` 的行), 人工采纳或驳回."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ...db.models import CostarStatus, SortOrder
from ...db.review_sort import CostarSortField
from ..deps import RepoDep
from ..models.costars import CostarDecisionResponse, CostarListResponse
from ..support.costars import costar_item

router = APIRouter(prefix="/costars", tags=["costars"])


@router.get("")
async def list_costar_records(
    repo: RepoDep,
    status: CostarStatus | None = None,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    sort: CostarSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> CostarListResponse:
    rows, total = await repo.list_costar_rows(
        status=status, offset=offset, limit=limit, metadata_id=metadata_id, sort=sort, order=order
    )
    return CostarListResponse(
        items=[costar_item(row.record, number=row.number, title=row.title) for row in rows], total=total
    )


@router.post("/{record_id}/adopt")
async def adopt_costar_record(record_id: int, repo: RepoDep) -> CostarDecisionResponse:
    """采纳: 记为已补入, 下次重刮这部时只要有来源列了他就补进名单 (不再要求两个独立来源); 本接口不改名单, 要立即生效请重刮."""
    row = await repo.set_costar_decision(record_id, CostarStatus.ADOPTED)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条共演记录")
    return CostarDecisionResponse(id=record_id, status="adopted")


@router.post("/{record_id}/revoke")
async def revoke_costar_record(record_id: int, repo: RepoDep) -> CostarDecisionResponse:
    """驳回 / 撤回: 之后的重刮不再补这个人, 也不再列为待审; 已写进名单的人重刮一次才去掉."""
    row = await repo.set_costar_decision(record_id, CostarStatus.REVOKED)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条共演记录")
    return CostarDecisionResponse(id=record_id, status="revoked")


@router.post("/{record_id}/unrevoke")
async def unrevoke_costar_record(record_id: int, repo: RepoDep) -> CostarDecisionResponse:
    """撤销撤回: 删掉这条撤回记录, 下次重刮按规则重新判定. 不是撤回状态的记录 409."""
    if await repo.get_costar_record(record_id) is None:
        raise HTTPException(status_code=404, detail="没有这条共演记录")
    if not await repo.unrevoke_costar(record_id):
        raise HTTPException(status_code=409, detail="这条记录不是已撤回状态")
    return CostarDecisionResponse(id=record_id, status="removed")
