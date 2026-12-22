import asyncio

from fastapi import APIRouter

from ...config import DiscardConfig
from ...library.rar import RarError, exe_warning, locate_rar
from ...version import get_version
from ..deps import ConfigDep
from ..models import HealthResponse

router = APIRouter(tags=["health"])


def rar_warnings(config: DiscardConfig) -> list[str]:
    """(fork) 弃置功能在用 (设了等待上传文件夹) 时检查 rar 版本; 没装 rar 由弃置任务自己报."""
    if not config.archive_root:
        return []
    try:
        warning = exe_warning(locate_rar(config.rar_path))
    except RarError:
        return []
    return [warning] if warning else []


@router.get("/health", response_model=HealthResponse)
async def health_check(config: ConfigDep) -> HealthResponse:
    warnings = await asyncio.to_thread(rar_warnings, config.hot.discard)
    return HealthResponse(status="ok", version=get_version(), warnings=warnings)
