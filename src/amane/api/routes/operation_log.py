"""(fork) 写请求总记录: 只读."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Query

from ...utils.model import to_resp
from ..deps import RepoDep
from ..models.operation_log import OperationLogItem, OperationLogList

router = APIRouter(prefix="/operation-log", tags=["operation-log"])


@router.get("")
async def list_operation_log(
    repo: RepoDep,
    operator: Annotated[str | None, Query(max_length=100, description="按操作者前缀筛")] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> OperationLogList:
    rows, total = await repo.list_operations(operator=operator, since=since, until=until, offset=offset, limit=limit)
    return OperationLogList(items=[to_resp(OperationLogItem, row) for row in rows], total=total)
