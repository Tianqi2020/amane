"""(fork) 演员刮削核对之后, 回撤不可信站点此前写进库里的别名与字段 (计划见 ``aggregate/actor_withdraw.py``).

接在 ``ActorScrapeHandler._scrape`` 写完演员与身份记录之后: 本次判为整条不用的站 (``HELD`` / ``SUSPECT`` / ``FOREIGN`` / ``UNCHECKED`` / ``UNUSED``),
以及本次不在场、上次判定记录也是这几种的站, 它们出过的别名移进 ``actor_corrections``, 字段 (含头像) 回退到本次被采用的来源或清空并删掉来源记录.
原值与依据记在 ``actor_corrections`` (``applied_by=APPLIED_BY``), 可按批次还原; 设置 ``actor_scraping.withdraw_untrusted`` 关掉即回到旧行为.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..aggregate.actor_dup import normalize_id
from ..aggregate.actor_identity import CLAIM_EVIDENCED, PAGE_MIXED, PriorVerdict, Resolution, SiteStatus, identity_key
from ..aggregate.actor_unverified import GENERIC_CHAIN
from ..aggregate.actor_withdraw import (
    POSITIVE_EVIDENCE_STATUSES,
    UNTRUSTED_STATUSES,
    WithdrawPlan,
    plan_withdrawal,
    unsupported_ids,
)
from ..crawlers.actor import ActorMetadata
from ..db.actor_person import locked_fields_of
from ..db.models import Actor
from ..db.repos import ActorCorrectionDraft
from ..enums import SiteName
from ..observability import current
from ..sources import runtime as sources_runtime
from ..utils.language import has_han
from .actor_stage_name import alias_is_shared

if TYPE_CHECKING:
    from ..db.repo_types import FacetChange
    from ..db.repository import Repository

__all__ = [
    "APPLIED_BY",
    "WithdrawOutcome",
    "page_disproved",
    "plan_actor_withdrawal",
    "untrusted_sites_of",
    "withdraw_untrusted",
]

APPLIED_BY = "actor_scrape.withdraw"

WRONG_PAGE_DETAILS = ("misfiled_page", "two_people", "borrowed_name", GENERIC_CHAIN)
"""(fork) ``Assessment.detail`` 里说明页面不是她一个人的键 (``actor_identity._apply_misfiled_pages`` / ``_apply_two_people_pages``,
``actor_unverified.apply_chain`` 的通用名链, ``handlers/actor_borrowed_name.py``)."""


@dataclass(frozen=True)
class WithdrawOutcome:
    plan: WithdrawPlan
    batch_id: str | None = None
    """写了纠正记录时的批次号 (按它可整批还原: ``POST /actors/withdraw-batches/{batch_id}/revert``)."""
    relinked: tuple[FacetChange, ...] = ()
    """因别名撤掉而改挂的影片 (NFO 跟改用)."""


def page_disproved(resolution: Resolution, site: str) -> bool:
    """(fork) 这次没采用的页有没有反证 (判为别人的页). 只是依据不够判不用 / 待审的为假: 库里原有的网址和编号不撤."""
    status = resolution.status.get(site)
    if status is None or status is SiteStatus.ACCEPTED:
        return False
    if status in (SiteStatus.FOREIGN, SiteStatus.SUSPECT) or site in resolution.disproved_held:
        return True
    assessment = resolution.assessments.get(site)
    if assessment is not None and (
        assessment.counter
        # 通用名链 (``GENERIC_CHAIN``) 只是认不出, 不算反证
        or any(k in assessment.detail for k in (*WRONG_PAGE_DETAILS, PAGE_MIXED, CLAIM_EVIDENCED) if k != GENERIC_CHAIN)
    ):
        return True
    return status is SiteStatus.UNUSED and site not in resolution.lacking_sites


def untrusted_sites_of(
    resolution: Resolution | None, prior: Mapping[str, PriorVerdict], *, user_trusted: Collection[str] = ()
) -> dict[str, str]:
    """站 -> 处置: 本次判为不可信的站, 加上本次不在场、上次判定记录为不可信的站; 用户认定可信的站不算.
    (fork) 页面归错人、一页混着两个人、通用名链认不得的 (``WRONG_PAGE_DETAILS``) 按 ``foreign`` 撤: 只有它列过的名字是另一位的."""
    this = resolution.status if resolution is not None else {}
    bad = {site: status.value for site, status in this.items() if status.value in UNTRUSTED_STATUSES}
    if resolution is not None:
        wrong = {site for site, a in resolution.assessments.items() if any(k in a.detail for k in WRONG_PAGE_DETAILS)}
        bad |= dict.fromkeys(wrong & bad.keys(), SiteStatus.FOREIGN.value)
    bad |= {
        site: verdict.status
        for site, verdict in prior.items()
        if site not in this and verdict.status in UNTRUSTED_STATUSES
    }
    return {site: status for site, status in bad.items() if site not in user_trusted}


SHORT_NAME_MAX = 3
"""纯假名 / 字母的展示名 (比对键) 不超过这么多个字符算「短名」: 这么短的名字 (アンナ / あんな / Anna) 本来就多人共用, 页面列着它不能证明是同一人.
带汉字的名字 (静河 / 翼舞) 不按长度算: 它们常是同一个人的汉字写法 / 译名, 要靠库里多人挂着才算共用."""


async def display_name_is_shared(repo: Repository, name: str) -> bool:
    """展示名是多人共用的名字: 库里已有 >=2 位别的演员挂着它 (同 PR 225 的 ``alias_is_shared``), 或者短到本来就不是某一个人独有."""
    key = identity_key(name)
    return (len(key) <= SHORT_NAME_MAX and not has_han(key)) or await alias_is_shared(repo, name)


async def plan_actor_withdrawal(
    repo: Repository,
    actor: Actor,
    *,
    untrusted: Mapping[str, str],
    snapshots: Mapping[str, ActorMetadata],
    kept: Mapping[str, ActorMetadata],
    order: Sequence[str],
    blocked_aliases: Collection[str] = (),
    unproven: Collection[str] = (),
    keep_id_sites: Collection[str] = (),
    keep_image_sites: Collection[str] = (),
) -> WithdrawPlan:
    """只算计划不写库 (预演与执行共用同一条路径)."""
    if actor.id is None or (not untrusted and not blocked_aliases):
        return WithdrawPlan()
    user_trusted = await repo.trusted_actor_sites(actor.id)
    untrusted = {site: status for site, status in untrusted.items() if site not in user_trusted}
    if not untrusted and not blocked_aliases:
        return WithdrawPlan()
    # (审查第 3 轮) 用户还原过的「目标 + 值」(别名 / 字段 / 外部编号, 不限哪一道撤的) 与手工写的编号不再撤; 用户认定可信的站列着的, 拦下的也不撤
    pinned = await repo.restored_actor_values(actor.id)
    restored = {identity_key(n) for n in pinned.aliases}
    aliases = [n for n in await repo.get_actor_aliases(actor.id) if identity_key(n) not in restored]
    vouched = {
        identity_key(n)
        for site in user_trusted
        if (meta := snapshots.get(site)) is not None
        for n in (meta.name, meta.current_name, *meta.aliases)
        if n
    }
    blocked_aliases = [n for n in blocked_aliases if identity_key(n) not in vouched]
    if (image_page := snapshots.get(SiteName.GFRIENDS)) is not None:
        # gfriends 的页名是查图用的词, 不是页面列出的别名: 不能凭它认定某个别名出自这一页
        snapshots = {**snapshots, SiteName.GFRIENDS: image_page.model_copy(update={"name": ""})}
    values = {name: getattr(actor, name) for name in ("birthday", "height", "bust", "waist", "hip", "cup")}
    values |= {name: getattr(actor, name) for name in ("birthplace", "overview", "tagline", "gender")}
    values["image_urls"] = list(actor.image_urls or [])  # (fork)
    field_sources = {
        name: site
        for name, site in (actor.field_sources or {}).items()
        if name not in values or not pinned.holds_field(name, values[name])
    }
    provider_ids = {
        key: value
        for key, value in (actor.provider_ids or {}).items()
        if (key, normalize_id(key, value)) not in pinned.provider_ids
    }
    # 只有 HELD / UNCHECKED 的站要看「展示名是不是多人共用的短名」, 有正面证据的站不需要, 省一次查询.
    needs_shared = any(status not in POSITIVE_EVIDENCE_STATUSES for status in untrusted.values())
    return plan_withdrawal(
        display_name=actor.name,
        aliases=aliases,
        field_sources=field_sources,
        values=values,
        untrusted=untrusted,
        snapshots=snapshots,
        kept=kept,
        order=order,
        locked=locked_fields_of(actor),
        display_shared=await display_name_is_shared(repo, actor.name) if needs_shared else False,
        provider_ids=provider_ids,
        blocked_aliases=blocked_aliases,
        unproven=unproven,
        keep_id_sites=keep_id_sites,
        keep_image_sites=keep_image_sites,
        archived_ids=await _archived_ids(actor.id, unsupported_ids(provider_ids, snapshots)),
    )


async def _archived_ids(actor_id: int, wanted: Mapping[str, str]) -> dict[str, dict[str, str]]:
    """``wanted`` (键 -> 归一后的值) 里归档的旧快照给过的: 键 -> {值: 给过它的站}."""
    store = sources_runtime.get_store()
    if not wanted or store is None:
        return {}
    out: dict[str, dict[str, str]] = {}
    for site, ids in await store.actor_snapshot_ids(actor_id):
        for key, norm in wanted.items():
            if normalize_id(key, ids.get(key)) == norm:
                out.setdefault(key, {}).setdefault(norm, site)
    return out


async def withdraw_untrusted(
    repo: Repository,
    actor: Actor,
    *,
    untrusted: Mapping[str, str],
    snapshots: Mapping[str, ActorMetadata],
    kept: Mapping[str, ActorMetadata],
    order: Sequence[str],
    batch_id: str | None = None,
    blocked_aliases: Collection[str] = (),
    unproven: Collection[str] = (),
    keep_id_sites: Collection[str] = (),
    keep_image_sites: Collection[str] = (),
) -> WithdrawOutcome:
    """按计划回撤并返回计划与批次号 (空计划不写库); 被锁、已不在的项由仓库层跳过并记日志."""
    plan = await plan_actor_withdrawal(
        repo,
        actor,
        untrusted=untrusted,
        snapshots=snapshots,
        kept=kept,
        order=order,
        blocked_aliases=blocked_aliases,
        unproven=unproven,
        keep_id_sites=keep_id_sites,
        keep_image_sites=keep_image_sites,
    )
    if actor.id is None or not plan:
        return WithdrawOutcome(plan)
    # (fork, Q320) 撤下的名字是库里另一位的展示名时写明, 只说「身份不可信」看不出来由
    others = {a.name for a in await repo.get_actors_by_names([a.name for a in plan.aliases]) if a.id != actor.id}
    batch = batch_id or f"withdraw-{actor.id}-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
    drafts = [
        ActorCorrectionDraft(
            kind="alias",
            actor_id=actor.id,
            target=alias.name,
            new_value=None,
            reason="来源站点身份不可信, 别名回撤"
            + ("; 这个名字是库里另一位演员的展示名" if alias.name in others else ""),
            evidence={"sites": list(alias.sites)},
        )
        for alias in plan.aliases
    ]
    drafts += [
        ActorCorrectionDraft(
            kind="field",
            actor_id=actor.id,
            target=item.field,
            new_value=item.new_value,
            reason="来源站点身份不可信, 字段回退",
            evidence={"source": item.old_site, "fallback": item.new_site},
            new_source=item.new_site,
            sync_source=True,
        )
        for item in plan.fields
    ]
    drafts += [
        ActorCorrectionDraft(
            kind="provider_id",
            actor_id=actor.id,
            target=item.key,
            new_value=None,
            reason="来源站点身份不可信, 外部编号回撤",
            evidence={"sites": list(item.sites), "value": item.value},
        )
        for item in plan.provider_ids
    ]
    result = await repo.apply_actor_corrections(batch, drafts, applied_by=APPLIED_BY)
    relinked: list[FacetChange] = []
    if result.done and plan.aliases:  # 只靠撤掉的名字挂在她名下的片重新认人
        relinked = await repo.relink_films_of_withdrawn_aliases(
            actor.id, [a.name for a in plan.aliases], batch_id=batch
        )
        if relinked:
            films = [c.metadata_id for change in relinked for c in change.changes]
            current().info("actor films relinked", actor_id=actor.id, films=films, batch=batch)
    current().info(
        "actor untrusted data withdrawn",
        actor_id=actor.id,
        batch=batch,
        aliases=[a.name for a in plan.aliases],
        fields=[f.field for f in plan.fields],
        provider_ids=[p.key for p in plan.provider_ids],
        done=result.done,
        skipped=result.skipped,
    )
    return WithdrawOutcome(plan, batch if result.done else None, tuple(relinked))
