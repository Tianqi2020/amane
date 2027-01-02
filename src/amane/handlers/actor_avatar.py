"""(fork) 演员刮削写库前的选头像: 从库里取判定要用的资料, 规则在 ``aggregate/actor_avatar.py``."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING

from ..aggregate.actor_avatar import ImageHolder, NamedPage, gfriends_file_name, gfriends_usable, order_avatars
from ..aggregate.actor_identity import BIRTHDAY_CONTRADICTION_YEARS, SiteStatus
from ..aggregate.name_strength import is_generic_name, is_given_only
from ..enums import SiteName
from ..observability import current
from ..utils.name_key import match_key

if TYPE_CHECKING:
    from ..aggregate.actor_identity import Resolution
    from ..crawlers.actor import ActorMetadata
    from ..db.models import Actor
    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore

__all__ = ["borrowed_image_owner", "pick_avatars", "reject_borrowed_image"]


async def borrowed_image_owner(
    repo: Repository, actor: Actor, page: ActorMetadata, *, aliases: Sequence[str]
) -> str | None:
    """gfriends 页实际给的文件名是另一位演员的展示名时返回那个名字, 否则 ``None``.

    名字在她的别名里、或那一位的别名里写着她 (多半是同一人, 归演员合并) 不算, 只有名没有姓 / 通用的文件名认不出是谁, 也不算;
    两位是拆分开的时照算.
    """
    path = page.content_path or page.source_url
    if actor.id is None or not path:
        return None
    file_name = gfriends_file_name(path)
    key, mine = match_key(file_name), match_key(actor.name)
    if not key or key == mine:
        return None
    found = [o for o in await repo.lookup_actors_by_name(file_name) if o.id is not None and o.id != actor.id]
    others = [other for other in found if match_key(other.name) == key]
    if not others:  # 另一位的别名: 她采用着同一张图, 本人的名字和别名里没有它
        if key in {match_key(a) for a in aliases}:
            return None
        url = page.source_url
        return next((o.name for o in found if url and (o.source_urls or {}).get(SiteName.GFRIENDS.value) == url), None)
    partners = await repo.split_partner_ids(actor.id)
    listed = key in {match_key(a) for a in aliases} or is_given_only(file_name) or is_generic_name(file_name)
    for other in others:
        assert other.id is not None
        if other.id in partners:
            return other.name
        named = mine in {match_key(a) for a in await repo.get_actor_aliases(other.id)}
        # (fork, Q530) 那一位的别名里写着她多半是同一人; 两位生日年份差到「不是同一人」时不是
        if not listed and (not named or _born_apart(actor.birthday, other.birthday)):
            return other.name
    return None


def _born_apart(first: object, second: object) -> bool:
    years = [int(text[:4]) for value in (first, second) if (text := str(value or ""))[:4].isdigit()]
    return len(years) == 2 and abs(years[0] - years[1]) >= BIRTHDAY_CONTRADICTION_YEARS


async def reject_borrowed_image(
    repo: Repository, actor: Actor, page: ActorMetadata | None, resolution: Resolution, *, kept_sites: Collection[str]
) -> None:
    """gfriends 页给的是另一位演员的图时判为别人的 (``FOREIGN``); ``kept_sites`` (用户认定可信 / 确认过的站) 不动."""
    site = SiteName.GFRIENDS.value
    if page is None or actor.id is None or site in kept_sites or site not in resolution.status:
        return
    owner = await borrowed_image_owner(repo, actor, page, aliases=await repo.get_actor_aliases(actor.id))
    if owner is None:
        return
    resolution.status[site] = SiteStatus.FOREIGN
    resolution.kept.pop(site, None)
    resolution.reasons[site] = f"图片文件名是另一位演员「{owner}」, 这张图是她的"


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
        borrowed = await borrowed_image_owner(repo, actor, gfriends, aliases=aliases)
        for url in [u for u in gfriends.image_urls if u in kept]:
            if borrowed is not None or not await _usable(repo, actor, gfriends.name, url, aliases=aliases, pages=pages):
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
