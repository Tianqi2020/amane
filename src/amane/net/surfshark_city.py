"""(fork) 把设置里的 Surfshark 密钥与服务器列表里的一个城市拼成可连接的节点."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .mihomo_line import LineError, WireGuardNode
from .surfshark import WIREGUARD_PORT, ServerListError

if TYPE_CHECKING:
    from ..config.manager import SurfsharkConfig
    from .surfshark import NodeCatalog


async def surfshark_city(code: str, account: SurfsharkConfig, catalog: NodeCatalog) -> WireGuardNode:
    """``code`` 是城市的短名, 如 ``us-bos``. 不能用时抛 ``LineError``."""
    if not account.private_key:
        raise LineError("还没填 Surfshark 的密钥: 到「设置 › 网站与网络 › Surfshark」填写")
    try:
        city = await catalog.find(code)
    except ServerListError as exc:
        raise LineError(str(exc)) from None
    return WireGuardNode(
        address=account.address,
        private_key=account.private_key,
        public_key=city.public_key,
        host=city.host,
        port=WIREGUARD_PORT,
    )
