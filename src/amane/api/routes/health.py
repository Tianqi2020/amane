import asyncio

from fastapi import APIRouter, Request

from ...library.rar import rar_warnings  # (fork)
from ...version import get_version
from ..deps import ConfigDep
from ..middleware import presents_api_token  # (fork)
from ..models import HealthResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health_check(request: Request, config: ConfigDep) -> HealthResponse:
    # (fork) 这个端点免登录: 本机 rar 版本有没有漏洞只告诉已登录的
    warnings = await asyncio.to_thread(rar_warnings, config.hot.discard) if presents_api_token(request) else []
    return HealthResponse(status="ok", version=get_version(), warnings=warnings)
