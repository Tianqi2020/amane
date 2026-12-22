"""(fork) 旧的 minnano 快照没有简介 (那时还不取演员页的经历区块): 按第一层留存的演员页原文补上, 不发请求.

没有留存页的演员要等下一次真取到演员页才有.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping

from parsel import Selector

from ..crawlers.actor import ActorMetadata
from ..crawlers.actor.minnano_overview import parse_minnano_overview
from ..enums import SiteName
from .actor_alias_clean import stored_minnano_page


async def add_stored_minnano_overview(
    results: MutableMapping[SiteName, ActorMetadata | None], actor_id: int, raw: Mapping[str, object] | None
) -> None:
    """``results`` 里沿用快照的 minnano 结果原地换成带简介的副本; 快照随聚合结果一起写回 ``Actor.raw``."""
    meta = results.get(SiteName.MINNANO)
    if meta is None or (page := await stored_minnano_page(actor_id, raw)) is None:
        return
    results[SiteName.MINNANO] = meta.model_copy(update={"overview": parse_minnano_overview(Selector(text=page))})
