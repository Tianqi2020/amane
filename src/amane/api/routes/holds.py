"""(fork) 「暂停处理」标记: 列出、批量加、凭核实依据解除、确认目前没有要暂停的."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ...db.holds import hold_key
from ...db.repos import HoldEntry
from ..deps import RepoDep
from ..models.holds import (
    ProcessingHoldAddRequest,
    ProcessingHoldAddResponse,
    ProcessingHoldItem,
    ProcessingHoldList,
    ProcessingHoldReleaseRequest,
)

router = APIRouter(prefix="/holds", tags=["holds"])


@router.get("")
async def list_processing_holds(
    repo: RepoDep,
    include_released: Annotated[bool, Query(description="连已解除的一起列")] = False,
    number: Annotated[str | None, Query(description="只列这个番号的 (按归一键认)")] = None,
) -> ProcessingHoldList:
    status = await repo.processing_hold_status()
    rows = await repo.list_processing_holds(include_released=include_released)
    if number is not None:
        rows = [row for row in rows if row.key == hold_key(number)]
    return ProcessingHoldList(
        state=status.state,
        import_error=status.import_error,
        items=[ProcessingHoldItem.model_validate(row, from_attributes=True) for row in rows],
    )


@router.post("")
async def add_processing_holds(req: ProcessingHoldAddRequest, repo: RepoDep) -> ProcessingHoldAddResponse:
    """批量加. 不改清单就绪状态 (就绪只由清单文件导入或 ``/holds/initialize`` 决定)."""
    entries = [HoldEntry(number, req.reason, req.note) for number in req.numbers if number.strip()]
    if not entries:
        raise HTTPException(status_code=422, detail="番号不能为空")
    return ProcessingHoldAddResponse(added=await repo.add_processing_holds(entries))


@router.post("/initialize", status_code=204)
async def initialize_processing_holds(repo: RepoDep) -> None:
    """确认目前的清单就是全部要暂停的 (可以是空的); 之后状态一直是就绪, 并清掉清单文件的导入错误."""
    await repo.initialize_processing_holds()


@router.post("/{hold_id}/release")
async def release_processing_hold(hold_id: int, req: ProcessingHoldReleaseRequest, repo: RepoDep) -> ProcessingHoldItem:
    row = await repo.release_processing_hold(hold_id, req.basis)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条进行中的暂停处理标记")
    return ProcessingHoldItem.model_validate(row, from_attributes=True)
