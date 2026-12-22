"""(fork) Surfshark 的节点列表, 供设置页按国家与城市挑选. 只返回短名、城市与负载, 不含节点地址与公钥."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ...net.surfshark import ServerListError, node_catalog
from ..deps import RuntimeDep

router = APIRouter(prefix="/network/surfshark", tags=["network"])


class NodeOption(BaseModel):
    code: str
    country_code: str
    city: str
    load: float
    virtual: bool
    """虚拟位置: IP 登记在该国家, 机器在别处; 自动挑选时不选."""


class NodeListResponse(BaseModel):
    nodes: list[NodeOption]


@router.get("/nodes")
async def list_surfshark_nodes(runtime: RuntimeDep) -> NodeListResponse:
    """Surfshark 的节点列表, 供设置页挑选. 本机缓存超过一天时重新取; 取不到且没有缓存时返回 502."""
    if runtime.exit_health is None:
        raise HTTPException(status_code=503, detail="节点列表还没有准备好")
    try:
        nodes = await node_catalog(runtime.exit_health, runtime.config.cold.data_dir).nodes()
    except ServerListError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    options = [
        NodeOption(code=n.code, country_code=n.country_code, city=n.city, load=n.load, virtual=n.virtual) for n in nodes
    ]
    return NodeListResponse(nodes=sorted(options, key=lambda n: (n.country_code, n.city)))
