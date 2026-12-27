"""数据管理: amane 自己的数据占用与按条目清除. 范围、级别与清除方式见 ``app/data_usage``."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...app.data_usage import (
    DataClearRequest,
    DataClearResponse,
    DataUsageBusy,
    DataUsagePart,
    DataUsageRefusal,
    DataUsageResponse,
    clear_data_usage,
    shared_data_usage,
)
from ..deps import RuntimeDep

logger = structlog.get_logger()

router = APIRouter(prefix="/data-usage", tags=["data-usage"])


@router.get("")
async def get_data_usage(
    runtime: RuntimeDep,
    include_libraries: Annotated[
        bool, Query(description="同时统计各媒体库的回收目录; 库在 NAS 上时可能较慢, 单库超时只让该库报错")
    ] = False,
    part: Annotated[
        DataUsagePart | None, Query(description="(fork) 只统计其中一块; 不传则全部. 不能和 include_libraries 同用")
    ] = None,
) -> DataUsageResponse:
    """数据目录与日志目录总是统计; 媒体库按需统计."""
    if part is not None and include_libraries:
        raise HTTPException(status_code=422, detail="part 不能和 include_libraries 同时使用")
    return await shared_data_usage(runtime, include_libraries=include_libraries, part=part)


@router.post("/clear")
async def clear_data_usage_items(body: DataClearRequest, runtime: RuntimeDep) -> DataClearResponse:
    """按条目 key 清除. 含不可清或未知条目、或含 ``lossy`` 条目而没带 ``confirm_lossy`` 整批 422; 有任务在执行且含需要空闲 worker 的条目整批 409."""
    try:
        return await clear_data_usage(runtime, body.keys, confirm_lossy=body.confirm_lossy)
    except DataUsageRefusal as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DataUsageBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
