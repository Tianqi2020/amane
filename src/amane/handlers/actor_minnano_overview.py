"""(fork) 旧的 minnano 快照没有简介 (那时还不取演员页的简介区块): 按第一层留存的演员页原文补上, 不发请求.

没有留存页的演员要等下一次真取到演员页才有. 聚合时没有站给值的字段保留库里现值, 所以页面不再给得出简介 (minnano 只剩评论与猜测, tmdb 是空白模板, 见
``parsing/bio_template.py``) 时, 库里取自它的简介在这里撤回.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from parsel import Selector

from ..aggregate.actor_overview_pick import has_facts, is_thin_overview
from ..crawlers.actor import ActorMetadata
from ..crawlers.actor.minnano_overview import parse_minnano_overview
from ..crawlers.actor.models import clean_overview
from ..db.actor_person import locked_fields_of
from ..db.repos import ActorCorrectionDraft
from ..enums import ActorField, SiteName
from .actor_alias_clean import stored_minnano_page
from .actor_withdraw import APPLIED_BY

if TYPE_CHECKING:
    from ..db.models import Actor
    from ..db.repository import Repository

_CLEANED_SITES = frozenset({SiteName.MINNANO.value, SiteName.TMDB.value})
"""简介按本地规则挑拣过的站: 页面取到了而简介为空, 是规则不认, 不是没取到."""


async def add_stored_minnano_overview(
    results: MutableMapping[SiteName, ActorMetadata | None], actor_id: int, raw: Mapping[str, object] | None
) -> None:
    """``results`` 里沿用快照的 minnano 结果原地换成带简介的副本; 快照随聚合结果一起写回 ``Actor.raw``."""
    meta = results.get(SiteName.MINNANO)
    if meta is None or (page := await stored_minnano_page(actor_id, raw)) is None:
        return
    # (fork, Q527) ``model_copy`` 不走模型校验: 简介照入库的口径清洗 (「2016.10.31 引退」这种只有资料的文字当没有简介)
    overview = clean_overview(parse_minnano_overview(Selector(text=page)))
    results[SiteName.MINNANO] = meta.model_copy(update={"overview": overview})


def _no_intro(text: str) -> bool:
    """(fork) 不成介绍又不含经历事实 (``actor_overview_pick``)."""
    return is_thin_overview(text) and not has_facts(text)


async def withdraw_emptied_overview(
    repo: Repository, actor: Actor, by_site: Mapping[str, ActorMetadata | None]
) -> bool:
    """库里的简介取自 ``_CLEANED_SITES`` 而那一页 (``by_site``) 现在给不出简介: 清空, 原值记在 ``actor_corrections``; 返回是否清空.

    锁定的、用户还原过的不动. 别的站有简介时聚合已换成那个站的, 轮不到这里."""
    site = (actor.field_sources or {}).get("overview")
    meta = by_site.get(site) if site in _CLEANED_SITES else None
    if (
        actor.id is None
        or meta is None
        or not actor.overview
        # (fork, Q527) 页面现在解析出来的与库里存着的都不成介绍也没有经历事实时, 库里的旧文同样撤下 (聚合里换不掉库里的兜底值)
        or (meta.overview and not (site == SiteName.MINNANO and _no_intro(meta.overview) and _no_intro(actor.overview)))
        or ActorField.OVERVIEW in locked_fields_of(actor)
        or (await repo.restored_actor_values(actor.id)).holds_field("overview", actor.overview)
    ):
        return False
    draft = ActorCorrectionDraft(
        kind="field",
        actor_id=actor.id,
        target="overview",
        new_value=None,
        reason=f"{site} 页面上没有可用的简介, 撤回",
        evidence={"source": site, "fallback": None},
        new_source=None,
        sync_source=True,
    )
    batch = f"withdraw-{actor.id}-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
    return (await repo.apply_actor_corrections(batch, [draft], applied_by=APPLIED_BY)).done > 0
