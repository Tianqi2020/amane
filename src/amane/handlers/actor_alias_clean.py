"""(fork) 演员刮削时清洗库里已有的别名行: 只清来源抓来的, 每删一行都记进 ``actor_corrections`` (可按批次还原).

``parsing/alias_clean.py`` 的格式校验挡住新抓的脏别名; 库里此前写进去的别名行在刮削时 (走缓存也行) 重新校验. 删除要可追溯、可撤回:

- 只清「来源抓来的」别名: ``Actor.raw`` 里某个站点快照 (原始 dict, 不经校验) 的名字或别名列过它. 展示名不在别名行里;
  合并带来的名字、年份同名写法 (``handlers/scrape.py::_record_year_namesakes``)、用户 / 代理手动加的, 站点快照里都没有, 原样保留.
- 别名行写入层整表替换 (``save_actor``), 不先移走就会被静默删掉: 所以先经 ``Repository.apply_actor_corrections`` 移出并记原值、
  规则与来源站 (``applied_by=APPLIED_BY``), 再写演员; 能改写的 (``田中華恋*1`` -> ``田中華恋``) 记录旧写法, 新写法照常写回.
- 用户还原过的 (``reverted_alias_corrections``) 不再删.
- minnano 「別名」行的作品名 (``けいこ ハメドリネットワーク``) 入库时空格已收掉, 格式校验认不出: 用第一层留存的演员页原文重新解析
  (``crawlers/actor/sites/minnano.py::minnano_work_title_aliases``), 只在这个站列过它时才按这条删. 没有留存页的维持现状.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..crawlers.actor.sites.minnano import minnano_work_title_aliases
from ..crawlers.minnano_reuse import known_minnano_url
from ..db.repos import ActorCorrectionDraft
from ..enums import SiteName
from ..observability import current
from ..parsing.actor_name import normalize_actor_name
from ..parsing.alias_clean import explain_actor_alias
from ..sources import runtime as sources_runtime

if TYPE_CHECKING:
    from ..db.repository import Repository

__all__ = [
    "APPLIED_BY",
    "RULE_MINNANO_WORK_TITLE",
    "AliasCleanPlan",
    "AliasDrop",
    "apply_alias_cleaning",
    "plan_alias_cleaning",
    "scraped_alias_sites",
    "stored_minnano_work_titles",
]

APPLIED_BY = "actor_scrape.alias_clean"
RULE_MINNANO_WORK_TITLE = "minnano 别名行是作品名 (留存原页重新解析)"


@dataclass(frozen=True)
class AliasDrop:
    alias: str
    cleaned: str | None
    """改写后的写法 (照常写回别名行); ``None`` = 整条不要."""
    rule: str
    sites: tuple[str, ...]
    """列过这个别名的站."""


@dataclass
class AliasCleanPlan:
    kept: list[str] = field(default_factory=list)
    """写回的既有别名行 (保序; 改写的换成新写法)."""
    drops: list[AliasDrop] = field(default_factory=list)


def _names_of(payload: object) -> Iterable[str]:
    if not isinstance(payload, dict):
        return ()
    names = [payload.get("name")]
    aliases = payload.get("aliases")
    if isinstance(aliases, list):
        names.extend(aliases)
    return (n for n in names if isinstance(n, str) and n.strip())


def scraped_alias_sites(raw: Mapping[str, object] | None) -> dict[str, set[str]]:
    """归一后的名字 -> ``Actor.raw`` 里列过它的站 (站点快照的名字与别名, 原始 dict, 不经 ``ActorMetadata`` 校验)."""
    out: dict[str, set[str]] = {}
    for site, payload in (raw or {}).items():
        if str(site).startswith("_"):
            continue
        for name in _names_of(payload):
            out.setdefault(normalize_actor_name(name), set()).add(str(site))
    return out


def plan_alias_cleaning(
    existing: Sequence[str],
    *,
    raw: Mapping[str, object] | None,
    work_titles: Mapping[str, Collection[str]] | None = None,
    reverted: Collection[str] = (),
) -> AliasCleanPlan:
    """只算计划不写库. ``work_titles``: 站 -> 该站原页认出的作品名 (归一后的写法, 见 ``stored_minnano_work_titles``)."""
    origin = scraped_alias_sites(raw)
    titles = work_titles or {}
    plan = AliasCleanPlan()
    for alias in existing:
        key = normalize_actor_name(alias)
        sites = origin.get(key)
        if not sites or alias in reverted:
            plan.kept.append(alias)
            continue
        listed = tuple(sorted(sites))
        if any(key in titles.get(site, ()) for site in sites):
            plan.drops.append(AliasDrop(alias, None, RULE_MINNANO_WORK_TITLE, listed))
            continue
        cleaned, rule = explain_actor_alias(alias)
        if rule is None:
            plan.kept.append(alias)
            continue
        plan.drops.append(AliasDrop(alias, cleaned, rule, listed))
        if cleaned:
            plan.kept.append(cleaned)
    return plan


async def stored_minnano_work_titles(actor_id: int, raw: Mapping[str, object] | None) -> frozenset[str] | None:
    """第一层留存的这位演员的 minnano 演员页里, 「別名」行判为作品名的写法; 没有快照网址 / 没有留存页 / 来源库不可用时 ``None``."""
    url = known_minnano_url(raw)
    store = sources_runtime.get_store()
    if url is None or store is None:
        return None
    found = await store.stored_detail_page(
        subject_kind="actor", subject_key=str(actor_id), site_key=SiteName.MINNANO.value, detail_url=url
    )
    if found is None:
        return None
    return minnano_work_title_aliases(found[0].decode("utf-8", errors="replace"))


async def apply_alias_cleaning(repo: Repository, actor_id: int, plan: AliasCleanPlan) -> str | None:
    """按计划把要删 / 改写的别名行移进 ``actor_corrections`` 并逐条记日志; 返回批次号 (没有移出任何一行时 ``None``)."""
    if not plan.drops:
        return None
    batch = f"alias-clean-{actor_id}-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"
    drafts = [
        ActorCorrectionDraft(
            kind="alias",
            actor_id=actor_id,
            target=drop.alias,
            new_value=drop.cleaned,
            reason=f"别名清洗: {drop.rule}",
            evidence={"rule": drop.rule, "sites": list(drop.sites), "cleaned_to": drop.cleaned},
        )
        for drop in plan.drops
    ]
    result = await repo.apply_actor_corrections(batch, drafts, applied_by=APPLIED_BY)
    rec = current()
    for drop in plan.drops:
        rec.info(
            "actor alias cleaned",
            actor_id=actor_id,
            alias=drop.alias,
            cleaned_to=drop.cleaned,
            rule=drop.rule,
            sites=list(drop.sites),
            batch=batch,
        )
    if result.skipped:
        rec.info("actor alias cleaning skipped", actor_id=actor_id, batch=batch, skipped=result.skipped)
    return batch if result.done else None
