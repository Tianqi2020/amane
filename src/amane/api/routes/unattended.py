"""(fork, Q505) 无人模式开关. 打开只认界面 (``api/human_only.py::UI_ONLY``), 关 (收紧) 脚本也可以."""

from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Request

from ..deps import ConfigDep, RuntimeDep
from ..models.ui_session import UnattendedEnableRequest, UnattendedState
from ..ui_session import ui_verdict

router = APIRouter(prefix="/unattended", tags=["unattended"])

_MAX_HOURS = 24 * 365


def _state(runtime: RuntimeDep, config: ConfigDep) -> UnattendedState:
    grant = runtime.unattended.current()
    return UnattendedState(
        active=grant is not None,
        enabled_at=grant.enabled_at if grant else None,
        expires_at=grant.expires_at if grant else None,
        default_hours=config.hot.access.unattended_default_hours,
        excludes=["organize", "permanent_delete"],
    )


@router.get("")
async def get_unattended(runtime: RuntimeDep, config: ConfigDep) -> UnattendedState:
    return _state(runtime, config)


@router.post("/enable")
async def enable_unattended(
    request: Request,
    runtime: RuntimeDep,
    config: ConfigDep,
    req: Annotated[UnattendedEnableRequest, Body()],
) -> UnattendedState:
    """打开 (开着时再调是重开)."""
    hours = req.duration_hours
    if hours is None:
        hours = config.hot.access.unattended_default_hours
    if isinstance(hours, int) and not 1 <= hours <= _MAX_HOURS:
        raise HTTPException(status_code=422, detail=f"时长须在 1～{_MAX_HOURS} 小时之间")
    session_id = ui_verdict(request).session_id
    await runtime.unattended.enable(None if hours == "forever" else hours, enabled_by=session_id)
    await runtime.ui_sessions.settle(session_id)
    return _state(runtime, config)


@router.post("/disable")
async def disable_unattended(runtime: RuntimeDep, config: ConfigDep) -> UnattendedState:
    await runtime.unattended.disable()
    return _state(runtime, config)
