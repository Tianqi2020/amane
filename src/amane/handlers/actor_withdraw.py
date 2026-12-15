"""(fork) 演员刮削核对之后, 回撤不可信站点此前写进库里的别名与字段 (计划见 ``aggregate/actor_withdraw.py``).

接在 ``ActorScrapeHandler._scrape`` 写完演员与身份记录之后: 本次判为整条不用的站 (``HELD`` / ``SUSPECT`` / ``FOREIGN`` / ``UNCHECKED``),
以及本次不在场、上次判定记录也是这几种的站, 它们出过的别名移进 ``actor_corrections``, 字段回退到本次被采用的来源或清空并删掉来源记录.
原值与依据记在 ``actor_corrections`` (``applied_by=APPLIED_BY``), 可按批次还原; 设置 ``actor_scraping.withdraw_untrusted`` 关掉即回到旧行为.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..aggregate.actor_identity import PriorVerdict, Resolution
from ..aggregate.actor_withdraw import UNTRUSTED_STATUSES, WithdrawPlan, plan_withdrawal
from ..crawlers.actor import ActorMetadata
from ..db.actor_person import locked_fields_of
from ..db.models import Actor
from ..db.repos import ActorCorrectionDraft
from ..observability import current

if TYPE_CHECKING:
    from ..db.repository import Repository

__all__ = ["APPLIED_BY", "untrusted_sites_of", "withdraw_untrusted"]

APPLIED_BY = "actor_scrape.withdraw"


def untrusted_sites_of(resolution: Resolution | None, prior: Mapping[str, PriorVerdict]) -> set[str]:
    """本次判为不可信的站, 加上本次不在场、上次判定记录为不可信的站."""
    this = resolution.status if resolution is not None else {}
    bad = {site for site, status in this.items() if status.value in UNTRUSTED_STATUSES}
    bad |= {site for site, verdict in prior.items() if site not in this and verdict.status in UNTRUSTED_STATUSES}
    return bad


async def withdraw_untrusted(
    repo: Repository,
    actor: Actor,
    *,
    untrusted: set[str],
    snapshots: Mapping[str, ActorMetadata],
    kept: Mapping[str, ActorMetadata],
    order: Sequence[str],
    batch_id: str | None = None,
) -> WithdrawPlan:
    """按计划回撤并返回计划 (空计划不写库); 被锁、已不在的项由仓库层跳过并记日志."""
    if actor.id is None or not untrusted:
        return WithdrawPlan()
    aliases = await repo.get_actor_aliases(actor.id)
    values = {name: getattr(actor, name) for name in ("birthday", "height", "bust", "waist", "hip", "cup")}
    values |= {name: getattr(actor, name) for name in ("birthplace", "overview", "tagline", "gender")}
    plan = plan_withdrawal(
        display_name=actor.name,
        aliases=aliases,
        field_sources=dict(actor.field_sources or {}),
        values=values,
        untrusted_sites=untrusted,
        snapshots=snapshots,
        kept=kept,
        order=order,
        locked=locked_fields_of(actor),
    )
    if not plan:
        return plan
    batch = batch_id or f"withdraw-{actor.id}-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
    drafts = [
        ActorCorrectionDraft(
            kind="alias",
            actor_id=actor.id,
            target=alias.name,
            new_value=None,
            reason="来源站点身份不可信, 别名回撤",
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
    result = await repo.apply_actor_corrections(batch, drafts, applied_by=APPLIED_BY)
    current().info(
        "actor untrusted data withdrawn",
        actor_id=actor.id,
        batch=batch,
        aliases=[a.name for a in plan.aliases],
        fields=[f.field for f in plan.fields],
        done=result.done,
        skipped=result.skipped,
    )
    return plan
