"""(fork) 演员刮削写库前的选头像: 从库里取判定要用的资料, 规则在 ``aggregate/actor_avatar.py``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from ..aggregate.actor_avatar import ImageHolder, NamedPage, gfriends_usable, order_avatars
from ..enums import SiteName
from ..observability import current

if TYPE_CHECKING:
    from ..crawlers.actor import ActorMetadata
    from ..db.models import Actor
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore

__all__ = ["pick_avatars"]


async def pick_avatars(
    repo: Repository,
    store: ResourceStore,
    actor: Actor,
    urls: Sequence[str],
    *,
    aliases: Sequence[str],
    pages: Mapping[SiteName, ActorMetadata | None],
) -> list[str]:
    """``urls`` (聚合出的头像候选) 按现行规则筛选排序. ``pages`` 是通过身份核对、这次采用的各站资料."""
    kept = list(urls)
    gfriends = pages.get(SiteName.GFRIENDS)
    if actor.id is not None and gfriends is not None and gfriends.name:
        for url in [u for u in gfriends.image_urls if u in kept]:
            if not await _usable(repo, actor, gfriends.name, url, aliases=aliases, pages=pages):
                current().info("gfriends image not used", name=gfriends.name, url=url)
                kept.remove(url)
    return await order_avatars(kept, store)


async def _usable(
    repo: Repository,
    actor: Actor,
    matched: str,
    url: str,
    *,
    aliases: Sequence[str],
    pages: Mapping[SiteName, ActorMetadata | None],
) -> bool:
    assert actor.id is not None
    same_named = [
        (other.name, await repo.get_actor_aliases(other.id))
        for other in await repo.lookup_actors_by_name(matched)
        if other.id is not None and other.id != actor.id
    ]
    holders = [
        ImageHolder(
            name,
            await repo.get_actor_aliases(other_id),
            str((raw.get(SiteName.GFRIENDS.value) or {}).get("name") or ""),
        )
        for other_id, name, raw in await repo.list_actors_with_image(url)
        if other_id != actor.id
    ]
    return gfriends_usable(
        matched,
        actor_names=[actor.name, *aliases],
        pages=[
            NamedPage([n for n in (page.name, page.current_name, *page.aliases) if n], page.film_numbers or [])
            for site, page in pages.items()
            if page is not None and site != SiteName.GFRIENDS
        ],
        library_numbers=await repo.get_actor_film_numbers(actor.id),
        same_named=same_named,
        holders=holders,
    )
