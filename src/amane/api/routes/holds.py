"""(fork) 「暂停处理」标记: 列出、批量加、凭核实依据解除、确认目前没有要暂停的."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query

from ...db.holds import match_keys, touches
from ...db.models import TaskGroupKind, TaskType
from ...db.repos import HoldEntry
from ...handlers.models import RecomputePayload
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
        keys = match_keys(number)
        rows = [row for row in rows if touches(row.number, keys)]
    unmatched = set(await repo.unmatched_numbers([row.number for row in rows]))
    items = [ProcessingHoldItem.model_validate(row, from_attributes=True) for row in rows]
    for item in items:
        item.matched = item.number not in unmatched
    return ProcessingHoldList(
        state=status.state,
        import_error=status.import_error,
        items=items,
    )


@router.post("")
async def add_processing_holds(req: ProcessingHoldAddRequest, repo: RepoDep) -> ProcessingHoldAddResponse:
    """批量加. 不改清单就绪状态 (就绪只由清单文件导入或 ``/holds/initialize`` 决定)."""
    if bad := [number for number in req.numbers if not match_keys(number)]:
        raise HTTPException(status_code=422, detail=f"认不出番号 (空的或只有符号), 整批没有加: 共 {len(bad)} 条")
    entries = [HoldEntry(number, req.reason, req.note) for number in req.numbers]
    added = await repo.add_processing_holds(entries)
    return ProcessingHoldAddResponse(added=added, unmatched=await repo.unmatched_numbers(req.numbers))


@router.post("/initialize", status_code=204)
async def initialize_processing_holds(repo: RepoDep) -> None:
    """确认目前的清单就是全部要暂停的 (可以是空的); 之后状态一直是就绪, 并清掉清单文件的导入错误.

    (fork) 只给程序 / 脚本用 (迁移暂停清单时用一次), 界面没有入口.
    """
    await repo.initialize_processing_holds()


@router.post("/{hold_id}/release")
async def release_processing_hold(hold_id: int, req: ProcessingHoldReleaseRequest, repo: RepoDep) -> ProcessingHoldItem:
    row = await repo.release_processing_hold(hold_id, req.basis)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条进行中的暂停处理标记")
    if ids := await repo.released_metadata_ids(row.number):  # 暂停期间错过的规则重跑补一次离线重算
        group = await repo.create_task_group(TaskGroupKind.RECOMPUTE, "", {"source": "hold_release", "films": len(ids)})
        payload = RecomputePayload(scope="metadata_ids", metadata_ids=ids, adopt_differs=True)
        await repo.create_task(TaskType.RECOMPUTE, payload, group_id=group.id)
    return ProcessingHoldItem.model_validate(row, from_attributes=True)
