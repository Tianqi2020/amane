"""(fork) 手动分类规则的两条通用约束 (用户 2026-12-19 定).

- 按比对键认写法: 手动合并 (alias) 的来源名与候选名只差全半角 / 大小写 / 标点 (``match_key`` 相同) 时同样套用;
  同一个键对应几条去向不同的手动合并时谁也不套, 只认精确来源名. 剔除 (block, 含合并目标被剔除的) 只认精确来源名:
  按键剔除会悄悄丢掉值.
- 规则保持一跳: 自动规则的目标恰是某条手动别名的来源名时, 改指到手动别名的目标 (依据里记 ``via_manual``),
  否则解析只走一跳, 两跳之后的人定名字落不到片上.
"""

from collections.abc import Collection, Mapping
from types import MappingProxyType
from typing import Any, cast

from sqlalchemy import and_
from sqlalchemy.orm import aliased
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...utils.name_key import match_key
from .. import rules_cache
from ..facet_rules import RuleEntry, RuleRow, RulesByKind, rules_from_rows
from ..models import FacetKind, FacetRule, FacetRuleAction, FacetRuleOrigin

KEY_MATCH_KINDS: frozenset[FacetKind] = frozenset(
    {FacetKind.STUDIO, FacetKind.PUBLISHER, FacetKind.SERIES, FacetKind.DIRECTOR, FacetKind.TAG}
)
"""按比对键套用手动规则的分类. 演员的别名走 ``actor_aliases``, 不在其中."""

VIA_MANUAL_KEY = "via_manual"
"""自动规则依据里的键: 按 r18dev 算出的原目标 (被手动别名改指之前)."""


def entries_by_key(rules: Mapping[str, RuleEntry]) -> dict[str, RuleEntry]:
    """来源名 → 规则 转成 比对键 → 合并规则; 剔除不进, 同键的几条去向不同时丢掉该键."""
    grouped: dict[str, set[RuleEntry]] = {}
    for source, entry in rules.items():
        if entry.action == FacetRuleAction.ALIAS and entry.target_name:
            grouped.setdefault(match_key(source), set()).add(entry)
    return {key: next(iter(entries)) for key, entries in grouped.items() if len(entries) == 1}


def with_key_matches(
    rules_by_kind: RulesByKind,
    names: Mapping[FacetKind, Collection[str]],
    manual_by_key: Mapping[FacetKind, Mapping[str, RuleEntry]],
) -> RulesByKind:
    """``names`` 里精确来源名没有规则、比对键命中手动规则的写法, 按该手动规则补进规则表; 返回新表, 不改传入的表."""
    extra: dict[FacetKind, dict[str, RuleEntry]] = {}
    for kind, found in names.items():
        table = manual_by_key.get(kind)
        if not table:
            continue
        current = rules_by_kind.get(kind, {})
        for name in found:
            if not name or name in current:
                continue
            entry = table.get(match_key(name))
            if entry is not None:
                extra.setdefault(kind, {})[name] = entry
    if not extra:
        return rules_by_kind
    out: dict[FacetKind, Mapping[str, RuleEntry]] = dict(rules_by_kind)
    for kind, added in extra.items():
        out[kind] = {**rules_by_kind.get(kind, {}), **added}
    return out


async def manual_rules_by_key(
    session: AsyncSession, kinds: Collection[FacetKind]
) -> Mapping[FacetKind, Mapping[str, RuleEntry]]:
    """这些分类里人手建的合并规则, 按比对键; alias 目标被 block 的照 ``rules_from_rows`` 收敛成 block, 不进. 返回值只读."""
    wanted = [kind for kind in kinds if kind in KEY_MATCH_KINDS]
    if not wanted:
        return {}
    by_kind = await rules_cache.cached_read(session, "manual_by_key", _read_manual_by_key)
    return {kind: by_kind[kind] for kind in wanted if kind in by_kind}


async def _read_manual_by_key(session: AsyncSession) -> Mapping[FacetKind, Mapping[str, RuleEntry]]:
    target = aliased(FacetRule)
    stmt = (  # 只取要用的列, 不建 ORM 对象
        select(col(FacetRule.kind), col(FacetRule.source_name), col(FacetRule.action), col(FacetRule.target_name))
        .add_columns(col(target.action))
        .outerjoin(
            target,
            and_(col(target.kind) == col(FacetRule.kind), col(target.source_name) == col(FacetRule.target_name)),
        )
        .where(col(FacetRule.origin) == FacetRuleOrigin.MANUAL, col(FacetRule.kind).in_(KEY_MATCH_KINDS))
    )
    rows: list[RuleRow] = [tuple(row) for row in (await session.exec(cast("Any", stmt))).all()]
    return MappingProxyType(
        {kind: MappingProxyType(entries_by_key(rules)) for kind, rules in rules_from_rows(rows).items() if rules}
    )


async def add_manual_key_rules(
    session: AsyncSession, rules_by_kind: RulesByKind, names: Mapping[FacetKind, Collection[str]]
) -> RulesByKind:
    """``names`` 里还没有规则的写法按比对键找手动规则补上 (见模块说明); 都有规则或都不在 ``KEY_MATCH_KINDS`` 时不查库."""
    missing = {
        kind: [name for name in found if name and name not in rules_by_kind.get(kind, {})]
        for kind, found in names.items()
        if kind in KEY_MATCH_KINDS
    }
    missing = {kind: found for kind, found in missing.items() if found}
    if not missing:
        return rules_by_kind
    return with_key_matches(rules_by_kind, missing, await manual_rules_by_key(session, missing))


def redirect_through_manual(
    desired: Mapping[str, tuple[str, dict[str, Any]]], manual: Mapping[str, FacetRule]
) -> dict[str, tuple[str, dict[str, Any]]]:
    """自动规则 (来源名 → (目标, 依据)) 的目标有手动别名时改指到手动别名的目标; 改指后指回自己的规则不写.

    手动规则是 block 的目标不改: alias 指向被 block 的名字, 读取时本就收敛成 block (``rules_from_rows``).
    """
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for source, (target, evidence) in desired.items():
        rule = manual.get(target)
        if rule is None or rule.action != FacetRuleAction.ALIAS or not rule.target_name:
            out[source] = (target, evidence)
            continue
        if rule.target_name == source:
            continue
        out[source] = (rule.target_name, {**evidence, VIA_MANUAL_KEY: target})
    return out
