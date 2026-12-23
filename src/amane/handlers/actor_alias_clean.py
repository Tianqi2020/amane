"""(fork) 演员刮削时清洗库里已有的别名行: 只清来源抓来的, 每删一行都记进 ``actor_corrections`` (可按批次还原).

``parsing/alias_clean.py`` 的格式校验挡住新抓的脏别名; 库里此前写进去的别名行在刮削时 (走缓存也行) 重新校验. 删除要可追溯、可撤回:

- 只清「来源抓来的」别名: ``Actor.raw`` 里某个站点快照 (原始 dict, 不经校验) 的名字或别名列过它. 展示名不在别名行里;
  合并带来的名字、年份同名写法 (``handlers/scrape.py::_record_year_namesakes``)、用户 / 代理手动加的, 站点快照里都没有, 不删.
  (fork) 哪个站都没列的行 (多是旧版解析留下、站点快照已换成新解析结果的) 只按只改写的规则 (``parsing/alias_clean.py::REWRITE_RULES``:
  脚注号、括号不成对、读音 / 说明 / 编辑标记、几个名字连写) 改写, 名字留着; 年份同名写法与括号里是另一个艺名的写法这些规则不动.
- 别名行写入层整表替换, 不先移走就会被静默删掉: ``Repository.save_actor_rebasing_aliases`` 在同一个写事务里重读当前别名行、
  按计划把要删 / 改写的移进 ``actor_corrections`` (原值、规则、来源站、改写成的写法; ``applied_by=APPLIED_BY``) 再写回,
  刮削期间别的任务加的行不受影响, 中途出错整体回滚. 能改写的 (``田中華恋*1`` -> ``田中華恋``) 新写法照常写回; 整条要丢的脏串里
  夹着的真名 (``スザンナ（すざんな）同音異字（伊東まお``) 按新抓页面同一套切法取出来写回.
- 用户还原过的 (``restored_actor_values``, 不限哪一道删的) 不再删. 还原一条改写后旧写法回来、新写法也留着 (新写法可能另有站点列着);
  还原入口与撤回共用 ``POST /actors/withdraw-batches/{batch_id}/revert``, 批次号记在刮削结果的 ``alias_clean_batch_id``.
  演员被合并掉时它的纠正行随之删除, 「已还原」的保护不带到合并后的演员上.
- minnano 「別名」行的作品名 (``けいこ ハメドリネットワーク``) 入库时空格已收掉, 格式校验认不出: 用第一层留存的演员页原文重新解析
  (``crawlers/actor/sites/minnano.py::minnano_work_title_aliases``), 只在这个站列过它时才按这条删. 没有留存页的维持现状.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from ..crawlers.actor.sites.minnano import minnano_work_title_aliases
from ..crawlers.actor.sites.sougouwiki import split_title_names
from ..crawlers.minnano_reuse import known_minnano_url
from ..db.repos import ActorCorrectionDraft, ActorCorrectionResult
from ..enums import SiteName
from ..observability import current
from ..parsing.actor_name import normalize_actor_name
from ..parsing.alias_clean import (
    REWRITE_RULES,
    RULE_JOINED,
    clean_actor_aliases,
    explain_actor_alias,
    split_joined_alias,
)
from ..sources import runtime as sources_runtime

__all__ = [
    "APPLIED_BY",
    "RULE_MINNANO_WORK_TITLE",
    "AliasCleanPlan",
    "AliasDrop",
    "AliasRebase",
    "new_batch_id",
    "plan_alias_cleaning",
    "scraped_alias_sites",
    "stored_minnano_page",
    "stored_minnano_work_titles",
]

APPLIED_BY = "actor_scrape.alias_clean"
RULE_MINNANO_WORK_TITLE = "minnano 别名行是作品名 (留存原页重新解析)"


@dataclass(frozen=True)
class AliasDrop:
    alias: str
    cleaned: tuple[str, ...]
    """改写成的写法 (照常写回别名行; 脏串里夹着的真名也取出来, 见 ``_rescued_names``); 空 = 整条不要."""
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


def _rescued_names(alias: str) -> tuple[str, ...]:
    """整条要丢的脏串里夹着的真名 (``スザンナ（すざんな）同音異字（伊東まお`` -> 伊東まお): 与新抓页面同一套切法
    (``crawlers/actor/sites/sougouwiki.py::split_title_names``, 分区标题 / 角色名在那里去掉), 与原串相同的不算."""
    own = normalize_actor_name(alias)
    return tuple(name for name in split_title_names(alias) if normalize_actor_name(name) != own)


def _judge(alias: str) -> tuple[tuple[str, ...], str | None]:
    """格式校验: ``(改写成的写法, 规则名)``, 原样保留时规则名为 ``None``. 归一后才认得出的垃圾也算 (与入库校验同口径),
    但不因归一本身改写 (别名行写入层不归一, 改写只由规则触发)."""
    if len(split_joined_alias(alias)) > 1:
        return tuple(clean_actor_aliases(alias)), RULE_JOINED
    cleaned, rule = explain_actor_alias(alias)
    if rule is None:
        normalized, rule = explain_actor_alias(normalize_actor_name(alias))
        if normalized is not None:
            return (alias,), None
        cleaned = None
    if cleaned is not None:
        return (cleaned,), rule
    return _rescued_names(alias), rule


def plan_alias_cleaning(
    existing: Sequence[str],
    *,
    raw: Mapping[str, object] | None,
    work_titles: Mapping[str, Collection[str]] | None = None,
    reverted: Collection[str] = (),
) -> AliasCleanPlan:
    """只算计划不写库. ``work_titles``: 站 -> 该站原页认出的作品名 (归一后的写法, 见 ``stored_minnano_work_titles``).

    先套格式规则; 格式规则认不出的, 列过它的站**全都**在原页里判为作品名才删 (别的站也列着它, 删了会被那个站写回来).
    """
    origin = scraped_alias_sites(raw)
    titles = work_titles or {}
    plan = AliasCleanPlan()
    for alias in existing:
        key = normalize_actor_name(alias)
        sites = origin.get(key)
        if alias in reverted:
            plan.kept.append(alias)
            continue
        if not sites:
            # (fork) 哪个站都没列: 只改写、不整条删 (见模块说明)
            names, rule = _judge(alias)
            if not names or rule is None or not set(rule.split("；")) <= REWRITE_RULES:
                plan.kept.append(alias)
                continue
            plan.drops.append(AliasDrop(alias, names, rule, ()))
            plan.kept.extend(names)
            continue
        listed = tuple(sorted(sites))
        cleaned, rule = _judge(alias)
        if rule is None and all(key in titles.get(site, ()) for site in sites):
            cleaned, rule = (), RULE_MINNANO_WORK_TITLE
        if rule is None:
            plan.kept.append(alias)
            continue
        plan.drops.append(AliasDrop(alias, cleaned, rule, listed))
        plan.kept.extend(cleaned)
    return plan


async def stored_minnano_work_titles(actor_id: int, raw: Mapping[str, object] | None) -> frozenset[str] | None:
    """第一层留存的这位演员的 minnano 演员页里, 「別名」行判为作品名的写法; 没有留存页时 ``None``."""
    page = await stored_minnano_page(actor_id, raw)
    return None if page is None else minnano_work_title_aliases(page)


async def stored_minnano_page(actor_id: int, raw: Mapping[str, object] | None) -> str | None:
    """第一层留存的这位演员的 minnano 演员页原文; 没有快照网址 / 没有留存页 / 来源库不可用时 ``None``."""
    url = known_minnano_url(raw)
    store = sources_runtime.get_store()
    if url is None or store is None:
        return None
    found = await store.stored_detail_page(
        subject_kind="actor", subject_key=str(actor_id), site_key=SiteName.MINNANO.value, detail_url=url
    )
    return None if found is None else found[0].decode("utf-8", errors="replace")


def new_batch_id(actor_id: int) -> str:
    return f"alias-clean-{actor_id}-{datetime.now(UTC):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:4]}"


class AliasRebase:
    """``Repository.save_actor_rebasing_aliases`` 的回调: 在写事务里拿到当前别名行再算计划 (``plan`` 留着给日志与结果用)."""

    def __init__(
        self,
        actor_id: int,
        *,
        raw: Mapping[str, object] | None,
        work_titles: Mapping[str, Collection[str]] | None,
        reverted: Collection[str],
    ) -> None:
        self.actor_id = actor_id
        self._raw = raw
        self._work_titles = work_titles
        self._reverted = reverted
        self.plan = AliasCleanPlan()

    def __call__(self, current: list[str]) -> tuple[list[str], list[ActorCorrectionDraft]]:
        self.plan = plan_alias_cleaning(current, raw=self._raw, work_titles=self._work_titles, reverted=self._reverted)
        drafts = [
            ActorCorrectionDraft(
                kind="alias",
                actor_id=self.actor_id,
                target=drop.alias,
                new_value=None,
                new_names=drop.cleaned,
                reason=f"别名清洗: {drop.rule}",
                evidence={"rule": drop.rule, "sites": list(drop.sites), "cleaned_to": list(drop.cleaned)},
            )
            for drop in self.plan.drops
        ]
        return self.plan.kept, drafts

    def log(self, result: ActorCorrectionResult, batch: str) -> list[AliasDrop]:
        """按实际执行的纠正逐条记 info 日志 (被跳过的另记一条); 返回实际移出 / 改写的项."""
        rec = current()
        applied = set(result.targets)
        done = [drop for drop in self.plan.drops if drop.alias in applied]
        for drop in done:
            rec.info(
                "actor alias cleaned",
                actor_id=self.actor_id,
                alias=drop.alias,
                cleaned_to=list(drop.cleaned),
                rule=drop.rule,
                sites=list(drop.sites),
                batch=batch,
            )
        if result.skipped:
            rec.info("actor alias cleaning skipped", actor_id=self.actor_id, batch=batch, skipped=result.skipped)
        return done
