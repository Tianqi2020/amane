"""本机翻译服务 (Ollama) 的状态、启动 / 中止 / 重启与日志. 命令只来自配置 ``llm.local_service``, 请求体不接受任何字段."""

from typing import Annotated, NoReturn

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict

from ...llm.local_service import (
    LOG_TAIL_MAX_LINES,
    ActionResult,
    ErrorCode,
    LocalServiceError,
    LogTail,
    ServiceImpact,
    ServiceStatus,
)
from ...llm.service_detect import DetectResult
from ..deps import LlmServiceDep

router = APIRouter(prefix="/llm/service", tags=["llm"])

_STATUS_FOR_CODE = {
    ErrorCode.DISABLED: 403,
    ErrorCode.NOT_LOCAL: 422,
    ErrorCode.BUSY: 409,
    ErrorCode.CONFIG: 422,
    ErrorCode.MISMATCH: 409,
}


class ServiceActionRequest(BaseModel):
    """启停接口不接受命令或参数: 任何字段都是 422. 可省略请求体."""

    model_config = ConfigDict(extra="forbid")


def _reject(exc: LocalServiceError) -> NoReturn:
    raise HTTPException(status_code=_STATUS_FOR_CODE[exc.code], detail=exc.message) from exc


@router.get("")
async def get_llm_service_status(service: LlmServiceDep) -> ServiceStatus:
    """是否在运行、版本、占端口的进程、已加载模型与显存、最近一次启停结果. 不做任何改动."""
    return await service.status()


@router.get("/detect")
async def detect_llm_service(service: LlmServiceDep) -> DetectResult:
    """探测可执行文件 (占端口的进程 / PATH / 常见安装位置) 与能读到的环境变量; 只读, 不启动任何东西."""
    return await service.detect()


@router.get("/impact")
async def get_llm_service_impact(service: LlmServiceDep) -> ServiceImpact:
    """中止 / 重启前的确认依据: 排队与运行中、会调 LLM 的任务数."""
    return await service.impact()


@router.get("/log")
async def get_llm_service_log(
    service: LlmServiceDep,
    lines: Annotated[int, Query(ge=1, le=LOG_TAIL_MAX_LINES, description="返回末尾多少行")] = 200,
) -> LogTail:
    """日志文件末尾; 启停管理没启用时 403 (不借这个接口读任意文件)."""
    try:
        return await service.log_tail(lines)
    except LocalServiceError as exc:
        _reject(exc)


@router.post("/start")
async def start_llm_service(service: LlmServiceDep, body: ServiceActionRequest | None = None) -> ActionResult:
    """已在运行就直接返回 ``already_running``, 不起第二个. 启动失败 (超时、进程退出) 返回 ``ok=false`` 与日志末尾."""
    try:
        return await service.start()
    except LocalServiceError as exc:
        _reject(exc)


@router.post("/stop")
async def stop_llm_service(service: LlmServiceDep, body: ServiceActionRequest | None = None) -> ActionResult:
    """核对监听端口的进程确实是配置的可执行文件才动手 (否则 409); 先温和结束, 超时再强制, 连同子进程."""
    try:
        return await service.stop()
    except LocalServiceError as exc:
        _reject(exc)


@router.post("/restart")
async def restart_llm_service(service: LlmServiceDep, body: ServiceActionRequest | None = None) -> ActionResult:
    try:
        return await service.restart()
    except LocalServiceError as exc:
        _reject(exc)
