"""(fork) 写法对应不止一个牌子的名字级规则只按牌子编号套用."""

from __future__ import annotations

from amane.db.facet_rules import RuleEntry, drop_foreign_brand_rules
from amane.db.models import FacetKind, FacetRuleAction


def _rules(ids_only: bool) -> dict[FacetKind, dict[str, RuleEntry]]:
    entry = RuleEntry(FacetRuleAction.ALIAS, "甲厂", brand_ids=(5,), ids_only=ids_only)
    return {FacetKind.PUBLISHER: {"ABC": entry}}


def _applied(ids_only: bool, found: int | None) -> bool:
    out, _dropped = drop_foreign_brand_rules(_rules(ids_only), {FacetKind.PUBLISHER: found})
    return "ABC" in out[FacetKind.PUBLISHER]


def test_scoped_rule_needs_a_matching_brand_id() -> None:
    assert _applied(True, 5)
    assert not _applied(True, 6)
    assert not _applied(True, None)
    assert _applied(False, None)
    assert not _applied(False, 6)
