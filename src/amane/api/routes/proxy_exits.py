"""(fork) 代理池出口的实时状态: 冷却到几时、是否被标为不可达. 只读, 只返回出口名与剩余秒数, 不含代理地址."""

from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from ..deps import RuntimeDep

router = APIRouter(prefix="/network/exits", tags=["network"])


class ExitStatusItem(BaseModel):
    name: str
    """出口名 (设置里 ``network.proxy_exits`` 的键, 或 ``direct`` / ``global``)."""
    down_s: float
    """还要标为不可达多少秒; 0 = 正常."""
    cooling: dict[str, float]
    """各主机上还要冷却多少秒 (被限速 429 后); 没有冷却时为空."""
    note: str | None = None
    """最近一次异常的简述 (不含地址)."""


class ExitStatusResponse(BaseModel):
    exits: list[ExitStatusItem]


@router.get("")
async def get_exit_status(runtime: RuntimeDep) -> ExitStatusResponse:
    """当前进程里各出口的冷却与连通状态; 重启后清空, 热重载 (改设置) 不清."""
    health = runtime.exit_health
    rows = health.snapshot() if health is not None else []
    return ExitStatusResponse(exits=[ExitStatusItem(**row) for row in rows])
