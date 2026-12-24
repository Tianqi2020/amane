"""(fork) 演员刮削写库前的改正: 现值不合现行规则的清掉, 判成别人的页面的链接与编号拿掉, 一个外部编号只归一位."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from ..aggregate.actor_dup import normalize_id
from ..aggregate.actor_identity import Evidence, Resolution, SiteStatus
from ..aggregate.actor_profile_fix import PROFILE_KEYS, unfit_value
from ..crawlers.actor import ActorMetadata
from ..db.actor_person import locked_fields_of
from ..db.models import Actor, FacetDedupSource, FacetKind
from ..db.repo_types import FacetGroupDraft
from ..enums import ActorField
from ..observability import current

if TYPE_CHECKING:
    from ..aggregate.models import AggregatedActor
    from ..db.repos.actor_field_reviews import RestoredValues
    from ..db.repository import Repository

__all__ = ["fix_profile"]

_REJECTED = (SiteStatus.FOREIGN, SiteStatus.SUSPECT)


def _page_id(meta: ActorMetadata | None, key: str) -> str | None:
    return normalize_id(key, meta.provider_ids.get(key)) if meta is not None else None


async def fix_profile(
    repo: Repository,
    actor: Actor,
    merged: AggregatedActor,
    resolution: Resolution,
    results: Mapping[str, ActorMetadata | None],
    restored: RestoredValues,
) -> AggregatedActor:
    """返回改过的合并结果; 用户锁定、手填、还原过的值不动."""
    locked = locked_fields_of(actor)
    values = merged.model_dump()
    sources = dict(merged.field_sources)
    update: dict[str, object] = {}
    for field in (*PROFILE_KEYS, "birthplace"):
        value = values.get(field)
        origin = sources.get(field) or ""
        if value in (None, "") or ActorField(field) in locked or origin.split(":", 1)[0] == "manual":
            continue
        if unfit_value(field, value):
            update[field] = None
            sources.pop(field, None)
            sources.pop(f"{field}#basis", None)

    rejected = {site for site, status in resolution.status.items() if status in _REJECTED}
    accepted = [results.get(site) for site, status in resolution.status.items() if status is SiteStatus.ACCEPTED]
    urls = {site: url for site, url in merged.source_urls.items() if site not in rejected}
    ids = dict(merged.provider_ids)
    for key, value in list(ids.items()):
        norm = normalize_id(key, value)
        if norm is None or restored.manual_ids.get(key):
            continue
        if any(_page_id(results.get(s), key) == norm for s in rejected) and not any(
            _page_id(meta, key) == norm for meta in accepted
        ):
            del ids[key]
    await _one_owner(repo, actor, ids, resolution, results, restored)
    return merged.model_copy(update={**update, "field_sources": sources, "source_urls": urls, "provider_ids": ids})


async def _one_owner(
    repo: Repository,
    actor: Actor,
    ids: dict[str, str],
    resolution: Resolution,
    results: Mapping[str, ActorMetadata | None],
    restored: RestoredValues,
) -> None:
    """同一个站的人物编号只能属于一位: 比作品证据, 有证据的留下; 两边都有证据进「可能是同一人」待审; 都没有的不写."""
    if actor.id is None or not ids:
        return
    owners = await repo.taken_provider_ids(actor.id, ids)
    for key, others in owners.items():
        value = ids.get(key)
        norm = normalize_id(key, value)
        if value is None or norm is None or restored.manual_ids.get(key):
            continue
        mine = sum(
            a.common or int(a.evidence is Evidence.CONFIRMED)
            for site, a in resolution.assessments.items()
            if resolution.status.get(site) is SiteStatus.ACCEPTED and _page_id(results.get(site), key) == norm
        )
        for other_id in others:
            theirs = await repo.provider_id_evidence(other_id, key, norm)
            other = await repo.get_actor(other_id)
            if other is None:
                continue
            if mine and theirs:
                await repo.add_pending_facet_dedup(
                    FacetGroupDraft(
                        kind=FacetKind.ACTOR,
                        names=[actor.name, other.name],
                        suggested_canonical=actor.name,
                        reason=f"两人的页面给着同一个 {key} 编号 ({norm}), 两边都有作品证据 ({mine} / {theirs} 部): 可能是同一人",
                        source=FacetDedupSource.SITE_ID,
                    )
                )
            elif mine:
                await repo.drop_provider_id(other_id, key, norm, taken_by=actor.id)
                continue
            elif not theirs:
                await repo.drop_provider_id(other_id, key, norm, taken_by=actor.id)
            ids.pop(key, None)
        current().info("shared provider id settled", actor_id=actor.id, key=key, kept=key in ids)
