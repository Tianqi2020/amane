"""(fork) 代理池出口的实时状态: 冷却到几时、是否被标为不可达; 以及各限速桶 (主机 × 出口) 的排队数与发出数.
只读, 只返回出口名 / 标签、主机名与计数, 不含代理地址."""

from __future__ import annotations

from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...config.proxy_exits import NodeSite
from ...net.bucket_stats import BUCKET_STATS_KEY, BucketStats
from ...net.rate_headers import RATE_HEADERS_KEY, RateHeaderTracker
from ...net.surfshark import ServerListError
from ...net.surfshark_line import node_line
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


class RateHeaderItem(BaseModel):
    host: str
    exit: str
    limit: int | None = None
    """站点响应头给的总额度 (``X-RateLimit-Limit``); 没给为空."""
    remaining: int | None = None
    """最近一次见到的剩余额度."""
    reset_in_s: float | None = None
    """距额度重置还有多少秒."""
    blocked_for_s: float
    """被 429 / 503 的 ``Retry-After`` 叫停, 还要等多少秒; 0 = 没有."""
    seen: int
    """带限速头的响应数 (本次启动以来)."""
    throttled: int
    """因此放慢 / 等待过的次数."""
    waited_s: float
    """因此累计等了多少秒."""
    last_status: int | None = None
    last_seen_ago_s: float
    """最近一次见到限速头是多少秒前."""


class NodeItem(BaseModel):
    code: str
    """节点短名, 如 ``us-bos``."""
    country_code: str
    city: str
    state: Literal["ready", "spare", "lost"]
    """使用中 / 备用 / 已断线."""
    barred_sites: list[NodeSite]
    """一天内不再用这个节点访问的网站 (被拦过)."""


class NodeLineItem(BaseModel):
    """(fork) Surfshark 节点的连接状态."""

    state: Literal["off", "idle", "connecting", "running", "failed"]
    problem: str | None = None
    retry_in_s: float = 0.0
    list_problem: str | None = None
    """服务器列表最近一次没有更新成功的原因; 期间沿用旧列表."""
    nodes: list[NodeItem] = []


class ExitStatusResponse(BaseModel):
    exits: list[ExitStatusItem]
    buckets: list[BucketStatusItem]
    rate_headers: list[RateHeaderItem] = []
    """各站点最近的响应头限速数值 (只列带了这些头的桶), 最近见到的在前."""
    surfshark: NodeLineItem = NodeLineItem(state="off")
    paused: dict[str, float] = {}
    """正在整站暂停的主机 -> 剩余秒数."""
    """排队多的在前; 24 小时内没发过、现在也没人排队的桶不列."""


@router.get("")
async def get_exit_status(runtime: RuntimeDep) -> ExitStatusResponse:
    """当前进程里各出口的冷却与连通状态, 以及各限速桶的排队与用量; 重启后清空, 热重载 (改设置) 不清."""
    health = runtime.exit_health
    if health is None:
        return ExitStatusResponse(exits=[], buckets=[], rate_headers=[])
    line = node_line(health)
    return ExitStatusResponse(
        exits=[ExitStatusItem(**row) for row in health.snapshot()],
        buckets=[BucketStatusItem(**asdict(b)) for b in health.extra(BUCKET_STATS_KEY, BucketStats).snapshot()],
        rate_headers=[
            RateHeaderItem(**asdict(r)) for r in health.extra(RATE_HEADERS_KEY, RateHeaderTracker).snapshot()
        ],
        surfshark=NodeLineItem.model_validate(asdict(line.status())) if line is not None else NodeLineItem(state="off"),
        paused=health.paused_hosts(),
    )


class NodeOption(BaseModel):
    code: str
    country_code: str
    city: str
    load: float
    virtual: bool
    """虚拟位置: IP 登记在该国家, 机器在别处; 自动挑选时不选."""


class NodeListResponse(BaseModel):
    nodes: list[NodeOption]


@router.get("/surfshark-nodes")
async def list_surfshark_nodes(runtime: RuntimeDep) -> NodeListResponse:
    """(fork) Surfshark 的节点列表, 供设置页挑选. 本机缓存超过一天时重新取; 取不到且没有缓存时返回 502."""
    line = node_line(runtime.exit_health) if runtime.exit_health is not None else None
    if line is None:
        raise HTTPException(status_code=503, detail="节点列表还没有准备好")
    try:
        listed = await line.server_list()
    except ServerListError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    options = [
        NodeOption(code=n.code, country_code=n.country_code, city=n.city, load=n.load, virtual=n.virtual)
        for n in listed.nodes
    ]
    return NodeListResponse(nodes=sorted(options, key=lambda n: (n.country_code, n.city)))
