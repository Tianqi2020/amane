"""(fork) 代理池出口的实时状态: 冷却到几时、是否被标为不可达; 以及各限速桶 (主机 × 出口) 的排队数与发出数.
只读, 只返回出口名 / 标签、主机名与计数, 不含代理地址."""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter
from pydantic import BaseModel

from ...net.bucket_stats import BUCKET_STATS_KEY, BucketStats
from ..deps import RuntimeDep

router = APIRouter(prefix="/network/exits", tags=["network"])


class ExitStatusItem(BaseModel):
    name: str
    """出口名 (设置里 ``network.proxy_exits`` 的键, 或 ``direct`` / ``global``)."""
    down_s: float
    """还要标为不可达多少秒; 0 = 正常."""
    cooling: dict[str, float]
    """各主机上还要冷却多少秒 (被限速 429 或 Cloudflare 质询后); 没有冷却时为空."""
    note: str | None = None
    """最近一次异常的简述 (不含地址)."""


class BucketStatusItem(BaseModel):
    host: str
    """主机名 (限速按它查)."""
    exit: str
    """出口: 代理池的出口名, 或 ``direct`` (直连) / ``site`` (站点专用代理) / ``global`` (全局代理)."""
    waiting: int
    """现在在这个桶前排队 (等并发名额或限速许可) 的请求数."""
    sent_1h: int
    """近 60 分钟经这个桶发出的请求数 (重试、换出口重发各算一次)."""
    sent_24h: int
    """近 24 小时发出的请求数 (本次启动以来)."""


class ExitStatusResponse(BaseModel):
    exits: list[ExitStatusItem]
    buckets: list[BucketStatusItem]
    """排队多的在前; 24 小时内没发过、现在也没人排队的桶不列."""


@router.get("")
async def get_exit_status(runtime: RuntimeDep) -> ExitStatusResponse:
    """当前进程里各出口的冷却与连通状态, 以及各限速桶的排队与用量; 重启后清空, 热重载 (改设置) 不清."""
    health = runtime.exit_health
    if health is None:
        return ExitStatusResponse(exits=[], buckets=[])
    return ExitStatusResponse(
        exits=[ExitStatusItem(**row) for row in health.snapshot()],
        buckets=[BucketStatusItem(**asdict(b)) for b in health.extra(BUCKET_STATS_KEY, BucketStats).snapshot()],
    )
