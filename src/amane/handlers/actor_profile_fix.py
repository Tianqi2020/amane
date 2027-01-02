"""(fork) 演员刮削写库前的改正: 现值不合现行规则的清掉, 判成别人的页面的链接与编号拿掉, 一个外部编号只归一位."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from ..aggregate.actor_basis import basis_key
from ..aggregate.actor_conflict_settle import user_decided
from ..aggregate.actor_dup import normalize_id
from ..aggregate.actor_identity import (
    PAGE_ID_OWNER,
    RIVAL_PAGE,
    Evidence,
    Resolution,
    SiteStatus,
    identity_key,
    weak_sites,
)
from ..aggregate.actor_profile_fix import PROFILE_KEYS, unfit_value
from ..aggregate.page_claims import identity_ids, identity_key_of
from ..crawlers.actor import ActorMetadata
from ..db.actor_person import locked_fields_of
from ..db.models import Actor, FacetDedupSource, FacetKind
from ..db.repo_types import FacetGroupDraft
from ..db.repos.actor_field_reviews import ActorCorrectionDraft
from ..enums import ActorField
from ..observability import current
from ..utils.name_key import match_key
from .actor_withdraw import page_disproved

if TYPE_CHECKING:
    from ..aggregate.actor import AggregatedActor
    from ..db.repos.actor_field_reviews import RestoredValues
    from ..db.repository import Repository

__all__ = ["fix_profile"]


def _page_id(meta: ActorMetadata | None, key: str) -> str | None:
    return normalize_id(key, meta.provider_ids.get(key)) if meta is not None else None


def _url_path(url: str) -> str:
    parts = urlsplit(url)
    return f"{unquote(parts.path).rstrip('/')}?{parts.query}".casefold()


def _same_page(url: str, meta: ActorMetadata | None) -> bool:
    """库里存的网址和这次判定的是不是同一页 (按路径与查询串, 镜像换域名不算两页)."""
    return meta is None or not meta.source_url or _url_path(url) == _url_path(meta.source_url)


def _entry_twins(results: Mapping[str, ActorMetadata | None], others: set[str]) -> set[str]:
    """(fork) wikipedia 页和 wikidata 页指向同一个条目时 (wikidata / fanza / tmdb 编号相同), 一页判为别人的另一页也是."""
    pair = ("wikipedia", "wikidata")
    first, second = (results.get(site) for site in pair)
    if first is None or second is None or not others.intersection(pair):
        return set()
    same = any(
        _page_id(first, key) is not None and _page_id(first, key) == _page_id(second, key)
        for key in ("wikidata", "fanza", "tmdb")
    )
    return set(pair) if same else set()


def _snapshot(page: object) -> ActorMetadata | None:
    if isinstance(page, ActorMetadata):
        return page
    return ActorMetadata.model_validate(page) if isinstance(page, dict) else None


def _lists_borrowed(resolution: Resolution, results: Mapping[str, ActorMetadata | None], site: str, name: str) -> bool:
    """(fork, Q320) 这一页只靠影片侧佐证认给另一位 (``borrowed_name``), 页面自己却列着本演员的展示名."""
    found, page = resolution.assessments.get(site), results.get(site)
    if found is None or page is None or not found.detail.get("borrowed_name"):
        return False
    return identity_key(name) in {identity_key(n) for n in (page.name, *page.aliases) if n}


async def _names_her(repo: Repository, actor: Actor, pages: list[ActorMetadata]) -> bool:
    """这些页面的主名、别名或生日对不对得上这位演员."""
    assert actor.id is not None
    hers = {match_key(n) for n in (actor.name, *await repo.get_actor_aliases(actor.id))} - {""}
    return any(
        any(match_key(n) in hers for n in (page.name, *page.aliases) if n)
        or (actor.birthday is not None and page.birthday == actor.birthday)
        for page in pages
    )


async def fix_profile(
    repo: Repository,
    actor: Actor,
    merged: AggregatedActor,
    resolution: Resolution,
    results: Mapping[str, ActorMetadata | None],
    restored: RestoredValues,
    *,
    fill_only: Collection[str] = (),
    keep_image_sites: set[str] | None = None,
    tied_ids: Collection[str] = (),
) -> AggregatedActor:
    """返回改过的合并结果; 用户锁定、手填、还原过的值不动. 从她身上撤掉的库内值记纠正行 (可按批次还原).

    库里已有的头像跟来源网址走: 只填空的页 (``fill_only``)、没采用但网址照留的页, 它们的图这次没进结果的按原来的相对位置放回
    (不新加); 判为别人的、撤网址的、撤头像的页的图不放回. ``keep_image_sites`` 收下网址照留的未采用站: 头像来源记着它们时
    不该再整份回退 (``actor_withdraw``). ``tied_ids``: 不同来源组打平、不采用编号的键 (``actor_id_vote.tie_unadopted``)."""
    locked = locked_fields_of(actor)
    values = merged.model_dump()
    sources = dict(merged.field_sources)
    update: dict[str, object] = {}
    drafts: list[ActorCorrectionDraft] = []

    def removed(kind: str, target: str, value: object, reason: str) -> None:
        if actor.id is not None and value not in (None, ""):
            drafts.append(
                ActorCorrectionDraft(
                    kind=kind,
                    actor_id=actor.id,
                    target=target,
                    new_value=None,
                    reason=reason,
                    evidence={"value": value} if kind != "field" else {},
                    sync_source=kind == "field",
                )
            )

    # 用户定过的现值 (确认保留 / 撤销后还原 / 手填) 一律照旧, 包括不经计票、按来源顺序填的罩杯与出身地
    current_values = {f: getattr(actor, f) for f in (*PROFILE_KEYS, "birthplace")}
    decided = user_decided(current_values, actor.field_sources or {}, restored.fields)
    for field, value in decided.items():
        update[field] = value
        for key in (field, basis_key(field)):
            if (origin := (actor.field_sources or {}).get(key)) is not None:
                sources[key] = origin
            else:
                sources.pop(key, None)
    for field in (*PROFILE_KEYS, "birthplace"):
        if field in decided:
            continue
        value = values.get(field)
        origin = sources.get(field) or ""
        if value in (None, "") or ActorField(field) in locked or origin.split(":", 1)[0] == "manual":
            continue
        if unfit_value(field, value) and value not in restored.fields.get(field, []):
            update[field] = None
            sources.pop(field, None)
            sources.pop(f"{field}#basis", None)
            removed("field", field, getattr(actor, field), "不像三围 / 地名")

    # 来源网址只新写采用的页; 库里原有的跟编号走: 判为别人的那一页才撤, 只是依据不够、待审的照留 (用户认定可信、还原过的除外)
    trusted = await repo.trusted_actor_sites(actor.id) if actor.id is not None else set()
    unadopted = {site for site, status in resolution.status.items() if status is not SiteStatus.ACCEPTED} - trusted
    # (fork) 合并审核未结、判给对方的共有页: 网址与只出自它的头像也撤
    disputed = {site for site, a in resolution.assessments.items() if a.detail.get(RIVAL_PAGE)}
    others = {site for site in unadopted if page_disproved(resolution, site)}
    for site in unadopted - others:  # 待审的页, 另一位演员有作品证据且采用着同一页: 是那一位的
        old = (actor.source_urls or {}).get(site)
        held = resolution.status[site] is SiteStatus.HELD
        if held and old and actor.id is not None and await repo.confirmed_page_owner(actor.id, site, old):
            others.add(site)
    others |= _entry_twins(results, others) & unadopted
    others |= disputed & unadopted  # (fork) 合并审核未结、判给对方的共有页
    urls = dict(merged.source_urls)
    for site in sorted(unadopted):
        new, old = urls.get(site), (actor.source_urls or {}).get(site)
        if new is not None and (site, new) in restored.source_urls:
            continue
        if old is None:
            urls.pop(site, None)
        elif site in others and (site, old) not in restored.source_urls and _same_page(old, results.get(site)):
            urls.pop(site, None)
            # (fork, Q320) 靠合并审核未结的那一位认走、页面又列着本人展示名的页, 也是两位共有的页
            shared = site in disputed or _lists_borrowed(resolution, results, site, actor.name)
            why = "合并审核未结的共有页归对方, 等审核结案" if shared else "这一页判为别人的"
            removed("source_url", site, old, why)
        else:
            urls[site] = old  # 依据不够, 或库里存的是另一页: 原值不动

    # (fork) 头像跟网址走. 合并审核未结的共有页只出自它的图撤; 判为别人的页的图不放回
    def images_of(sites: Collection[str]) -> set[str]:
        return {u for s in sites if (page := results.get(s)) is not None for u in page.image_urls}

    accepted = {site for site, status in resolution.status.items() if status is SiteStatus.ACCEPTED}
    theirs = images_of(disputed) - images_of(accepted)
    revoked = images_of(others) - images_of(accepted)
    linked = {s for s in resolution.status.keys() - accepted - others - disputed if s in urls}
    have = list(actor.image_urls or [])
    images = list(merged.image_urls)
    if ActorField.IMAGE_URLS not in locked and have not in restored.fields.get("image_urls", []):
        retain = images_of(linked | (set(fill_only) & accepted - disputed)) - theirs - revoked
        # 有图要留时, 判为别人的图逐张撤 (不靠整份回退, 那会连留下的一起清掉)
        strip = theirs | revoked if retain.intersection(have) else theirs
        images = _put_back([u for u in images if u not in strip], have, retain)
        if images != list(merged.image_urls):
            update["image_urls"] = images
        if actor.id is not None and strip & set(have):
            # (fork, Q320) 两种来路的图一起撤时两条理由都写
            whys = ["合并审核未结的共有页判给另一位"] if theirs & set(have) else []
            if (strip - theirs) & set(have) or not whys:
                whys.append("判为别人的页面")
            why = ", ".join(whys)
            drafts.append(
                ActorCorrectionDraft(
                    kind="field",
                    actor_id=actor.id,
                    target="image_urls",
                    new_value=images,
                    reason=f"{why}: 这一页的头像撤下",
                    evidence={},
                    sync_source=False,
                )
            )
    _image_source(sources, images, results, locked)  # 按最终列表: 记着的站还有图留下就不改
    if keep_image_sites is not None and not (theirs | revoked).intersection(images):
        keep_image_sites.update(linked)
    ids = dict(merged.provider_ids)
    for key in sorted(tied_ids):  # (fork, 用户 12-30) 只凭名字写进、又与另一来源组打平的编号撤下, 网址照留
        value = (actor.provider_ids or {}).get(key)
        if value is None or key in ids:
            continue
        if (key, normalize_id(key, value)) in restored.provider_ids:
            ids[key] = value
        else:
            removed("provider_id", key, value, "不同来源组打平, 现值只有只凭名字采用的页给过: 不采用编号")
    contradicted = _contradicted_own_ids(actor, ids, resolution)
    merged_own = await repo.merged_page_ids(actor.id) if contradicted and actor.id is not None else set()  # (fork)
    for key, value in contradicted:
        if (key, normalize_id(key, value)) not in restored.provider_ids | merged_own:
            del ids[key]
            removed("provider_id", key, value, "只凭名字采用的页不写编号; 现值与库里链着的那一页自己的编号不一致")
    disowned = await _disowned_ids(repo, actor, resolution, results)  # (fork)
    for key, value in list(ids.items()):
        norm = normalize_id(key, value)
        if norm is None or (key, norm) in restored.provider_ids:
            continue
        if (key, norm) in disowned:  # (fork) 采用的页面写着它也不写
            del ids[key]
            if (actor.provider_ids or {}).get(key) == value:
                removed("provider_id", key, value, "编号是另一个人的页面")
            continue
        if any(_page_id(results.get(s), key) == norm for s in others) and not any(
            _page_id(meta, key) == norm for site, meta in results.items() if site not in others
        ):
            del ids[key]
            if (actor.provider_ids or {}).get(key) == value:
                removed("provider_id", key, value, "编号来自判为别人的页面")
    for key in await _one_owner(repo, actor, ids, resolution, results, restored):
        removed("provider_id", key, (actor.provider_ids or {}).get(key), "同一个外部编号只能属于一位")
    if actor.id is not None:  # 以前撤过、这次又写回的网址与编号: 那条撤销记录作废
        await repo.supersede_removals(actor.id, urls, ids)
    if drafts:
        await repo.apply_actor_corrections(
            f"profile-fix-{actor.id}-{uuid.uuid4().hex[:8]}", drafts, applied_by="actor_scrape.profile_fix"
        )
    return merged.model_copy(update={**update, "field_sources": sources, "source_urls": urls, "provider_ids": ids})


def _contradicted_own_ids(actor: Actor, ids: Mapping[str, str], resolution: Resolution) -> list[tuple[str, str]]:
    """(fork, 用户 12-30) 只凭名字采用的页自己的编号不写; 库里这个站的现值和链着的正是这一页的编号不一样、别的采用页也没有一个给过现值:
    返回这样的 (键, 现值). 页面的新编号同样不写, 只留网址."""
    found: list[tuple[str, str]] = []
    for site in sorted(weak_sites(resolution, resolution.kept)):
        page, value = resolution.kept.get(site), ids.get(site)
        url = (actor.source_urls or {}).get(site)
        if page is None or value is None or not url or not _same_page(url, page):
            continue
        norm, own = normalize_id(site, value), _page_id(page, site)
        if norm is None or own is None or norm == own:
            continue
        if not any(_page_id(meta, site) == norm for meta in resolution.kept.values()):
            found.append((site, value))
    return found


def _put_back(images: list[str], library: list[str], retain: Collection[str]) -> list[str]:
    """(fork) ``library`` 里要留的图放回 ``images``: 插在库里排它前面且仍在的最近一张之后; 没有就插在排它后面且仍在的最近一张之前;
    前后都没有才放末尾. 没有新图时库里的次序与显示的头像不变, 有新图时原来排在新图后面的位置不变 (新图仍在前)."""
    out = list(images)
    for i, url in enumerate(library):
        if url not in retain or url in out:
            continue
        before = next((p for p in reversed(library[:i]) if p in out), None)
        if before is not None:
            at = out.index(before) + 1
        else:
            after = next((p for p in library[i + 1 :] if p in out), None)
            at = len(out) if after is None else out.index(after)
        out.insert(at, url)
    return out


def _image_source(
    sources: dict[str, str],
    images: object,
    results: Mapping[str, ActorMetadata | None],
    locked: Collection[ActorField],
) -> None:
    """(fork) 头像的来源记号跟着最后留下的图走: 一张都没留就去掉; 记着的站这次的图一张也没留下, 改记第一张图出自的站 (找不到就去掉).
    手填、锁定的不动."""
    origin = sources.get("image_urls")
    if not origin or origin.split(":", 1)[0] == "manual" or ActorField.IMAGE_URLS in locked:
        return
    kept = [u for u in images if isinstance(u, str)] if isinstance(images, list) else []
    page = results.get(origin)
    if kept and (page is None or set(page.image_urls) & set(kept)):
        return
    owner = next((str(s) for u in kept for s, m in results.items() if m is not None and u in m.image_urls), None)
    if owner is None:
        sources.pop("image_urls", None)
    else:
        sources["image_urls"] = owner


async def _disowned_ids(
    repo: Repository, actor: Actor, resolution: Resolution, results: Mapping[str, ActorMetadata | None]
) -> set[tuple[str, str]]:
    """(fork) 认出不是她的页面 (``PAGE_ID_OWNER``) 的身份编号; 这次没核对的站按上次的判定记录. 采用着的页面自己就是这个编号的不算."""
    found = {
        item
        for site, a in resolution.assessments.items()
        if a.detail.get(PAGE_ID_OWNER) and (page := results.get(site)) is not None
        for item in identity_ids(site, page).items()
    }
    if actor.id is not None:
        for row in await repo.list_actor_identity_records(actor.id):
            if row.site not in resolution.assessments and (row.detail or {}).get(PAGE_ID_OWNER):
                ids = (row.detail or {}).get("page_ids", {})
                found.update((k, v) for k, v in ids.items() if k == identity_key_of(row.site))
    return found - {
        item
        for site, status in resolution.status.items()
        if status is SiteStatus.ACCEPTED and (page := results.get(site)) is not None
        for item in identity_ids(site, page).items()
    }


async def _one_owner(
    repo: Repository,
    actor: Actor,
    ids: dict[str, str],
    resolution: Resolution,
    results: Mapping[str, ActorMetadata | None],
    restored: RestoredValues,
) -> list[str]:
    """同一个站的人物编号只能属于一位: 比作品证据, 有证据的留下; 两边都有证据进「可能是同一人」待审; 都没有的看编号那一站的
    页面写的是谁, 只对上一位才归她, 否则两边都不写.
    任一边是手填或用户还原过的, 谁的都不撤, 进待审. 返回她身上原有、这次撤掉的键."""
    dropped: list[str] = []
    if actor.id is None or not ids:
        return dropped
    owners = await repo.taken_provider_ids(actor.id, ids)
    for key, others in owners.items():
        value = ids.get(key)
        norm = normalize_id(key, value)
        if value is None or norm is None:
            continue
        held = normalize_id(key, (actor.provider_ids or {}).get(key)) == norm
        giving = [
            a
            for site, a in resolution.assessments.items()
            if resolution.status.get(site) is SiteStatus.ACCEPTED and _page_id(results.get(site), key) == norm
        ]
        mine = sum(a.common or int(a.evidence is Evidence.CONFIRMED) for a in giving)
        thin = bool(giving) and all(a.detail.get("chain_thin") for a in giving)  # 只对上一两部的页面不撤别人的
        keep = True
        for other_id in others:
            other = await repo.get_actor(other_id)
            if other is None:
                continue
            theirs = await repo.provider_id_evidence(other_id, key, norm)
            by_hand = (key, norm) in restored.provider_ids
            their_hand = (key, norm) in (await repo.restored_actor_values(other_id)).provider_ids
            if by_hand or their_hand or (mine and theirs):
                why = (
                    "其中一边是手填或还原过的" if by_hand or their_hand else f"两边都有作品证据 ({mine} / {theirs} 部)"
                )
                await repo.add_pending_facet_dedup(
                    FacetGroupDraft(
                        kind=FacetKind.ACTOR,
                        names=[actor.name, other.name],
                        suggested_canonical=actor.name,
                        reason=f"两人给着同一个 {key} 编号 ({norm}), {why}: 可能是同一人",
                        source=FacetDedupSource.SITE_ID,
                    )
                )
                keep = keep and (by_hand or held)  # 本来就带着的两边都不动
            elif mine and not thin:
                await repo.drop_provider_id(other_id, key, norm, taken_by=actor.id)
            elif mine and not theirs and normalize_id(key, (other.provider_ids or {}).get(key)) != norm:
                pass  # (fork) 自己只对上一两部, 但对方没有证据、身上也没写着: 归自己 (先算对方时也不会写给对方)
            elif theirs or mine:  # 只有对方有证据, 或自己只对上一两部: 不写给自己, 也不撤别人的
                keep = False
            else:
                # 都没有作品证据: 看编号那一站的页面写的是谁, 只对上一位才归她; 结果与先算哪一位无关
                pages = [results.get(key), *((a.raw or {}).get(key) for a in (actor, other))]
                named = [p for p in map(_snapshot, pages) if p is not None and _page_id(p, key) == norm]
                named_me, named_them = [await _names_her(repo, who, named) for who in (actor, other)]
                if named_me and not named_them:
                    await repo.drop_provider_id(other_id, key, norm, taken_by=actor.id)
                else:
                    keep = False
                    if not named_them:
                        await repo.drop_provider_id(other_id, key, norm, taken_by=actor.id)
        if not keep:
            ids.pop(key)
            if held:
                dropped.append(key)
        current().info("shared provider id settled", actor_id=actor.id, key=key, kept=keep)
    return dropped
