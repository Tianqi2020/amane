"""(fork) 快照里的 avbase 最新署名是取页当时的规则算的: 按第一层留存的演员页原文用现行规则重算, 不发请求.

没有留存页的演员由 ``actor_site_backfill.py::queue_page_backfill`` 分批重取.
"""

from __future__ import annotations

from collections.abc import MutableMapping

from ..crawlers.actor import ActorMetadata
from ..crawlers.actor.sites.avbase import credit_from_page, name_ids_from_page
from ..enums import SiteName
from ..sources import runtime as sources_runtime

__all__ = ["refresh_stored_credit"]


async def refresh_stored_credit(results: MutableMapping[SiteName, ActorMetadata | None], actor_id: int) -> None:
    """``results`` 里沿用快照的 avbase 结果原地换成署名重算过的副本; 快照随聚合结果一起写回 ``Actor.raw``."""
    meta, store = results.get(SiteName.AVBASE), sources_runtime.get_store()
    if meta is None or not meta.source_url or store is None:
        return
    found = await store.stored_detail_page(
        subject_kind="actor", subject_key=str(actor_id), site_key=SiteName.AVBASE.value, detail_url=meta.source_url
    )
    text = found[0].decode("utf-8", errors="replace") if found is not None else ""
    credit = credit_from_page(text) if text else None
    if credit is not None:
        results[SiteName.AVBASE] = meta.model_copy(
            update={
                "current_name": credit.name,
                "current_name_basis": credit.basis,
                "credited_names": dict(credit.credited),
                "original_credits": dict(credit.originals),
                "solo_credits": dict(credit.solo),
                "name_ids": name_ids_from_page(text),
            }
        )
