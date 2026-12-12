"""显示名规划 (纯函数): 牌子归并、对应不唯一、手动名与多跳."""

from __future__ import annotations

import pytest

from amane.db.facet_names import (
    NameSource,
    R18Row,
    UnmappedReason,
    build_brands,
    classify_library_names,
    diff_rules,
    plan_names,
)
from amane.db.facet_rules import RuleEntry
from amane.db.models import FacetKind, FacetRuleAction

STUDIO = [NameSource.MANUAL, NameSource.EN, NameSource.JA]
PUBLISHER = [NameSource.MANUAL, NameSource.JA]


def _targets(rows: list[R18Row], order: list[NameSource] = STUDIO, manual: dict[str, RuleEntry] | None = None):
    plan = plan_names(FacetKind.STUDIO, rows, order, manual or {})
    return plan, {s: r.target for s, r in plan.rules.items()}


def test_duplicate_rows_with_same_names_are_one_brand() -> None:
    brands = build_brands([R18Row(2, "A", "a"), R18Row(1, "Ａ", "A"), R18Row(3, None, None)])
    assert [b.ids for b in brands] == [(1, 2)]


def test_japanese_name_maps_to_english_for_studio_and_stays_for_publisher() -> None:
    rows = [R18Row(1, "マックスエー", "Max A")]
    assert _targets(rows)[1] == {"マックスエー": "Max A"}
    assert _targets(rows, PUBLISHER)[1] == {"Max A": "マックスエー"}


def test_missing_english_falls_back_to_japanese() -> None:
    assert _targets([R18Row(1, "ソド", None)])[1] == {}


def test_two_brands_sharing_a_name_are_not_touched() -> None:
    rows = [R18Row(1, "A", "Same"), R18Row(2, "B", "Same"), R18Row(3, "C", "C-en"), R18Row(4, "C", "C-other")]
    plan, targets = _targets(rows)
    assert targets == {}
    assert plan.skipped_brands == 2  # 显示名 Same 对应两个牌子; C 的两行显示名各自唯一但 C 是争用名
    assert plan.contested["Same"] is UnmappedReason.MULTIPLE and plan.contested["C"] is UnmappedReason.MULTIPLE


def test_publisher_with_shared_english_name_still_maps_other_names() -> None:
    rows = [R18Row(1, "あ", "Same"), R18Row(2, "い", "Same")]
    plan, targets = _targets(rows, PUBLISHER)
    assert targets == {}  # 「Same」不当来源; 日文名本身就是显示名
    assert plan.contested == {"Same": UnmappedReason.MULTIPLE}


def test_manual_target_is_the_display_name_and_manual_names_get_no_rule() -> None:
    manual = {"Max A": RuleEntry(FacetRuleAction.ALIAS, "麦克斯A")}
    _plan, targets = _targets([R18Row(1, "マックスエー", "Max A")], manual=manual)
    assert targets == {"マックスエー": "麦克斯A"}
    blocked = {"マックスエー": RuleEntry(FacetRuleAction.BLOCK)}
    assert _targets([R18Row(1, "マックスエー", "Max A")], manual=blocked)[1] == {}


def test_manual_rule_on_the_display_name_skips_the_brand() -> None:
    manual = {"Max A": RuleEntry(FacetRuleAction.BLOCK)}
    plan, targets = _targets([R18Row(1, "マックスエー", "Max A")], manual=manual)
    assert targets == {} and plan.skipped_brands == 1


def test_no_chains() -> None:
    # 手动目标「X」恰好是另一个牌子的非显示名: 不写会形成多跳的规则.
    manual = {"Max A": RuleEntry(FacetRuleAction.ALIAS, "X")}
    rows = [R18Row(1, "マックスエー", "Max A"), R18Row(2, "X", "Other")]
    _, targets = _targets(rows, manual=manual)
    # X 是手动规则 Max A → X 的目标: X → Other 会成多跳, 丢掉; マックスエー → X 照写.
    assert targets == {"マックスエー": "X"}
    # 来源是某条手动规则的目标: 不再往别处指.
    manual2 = {"foo": RuleEntry(FacetRuleAction.ALIAS, "マックスエー")}
    assert "マックスエー" not in _targets([R18Row(1, "マックスエー", "Max A")], manual=manual2)[1]


def test_display_order_is_configurable() -> None:
    rows = [R18Row(1, "マックスエー", "Max A")]
    assert _targets(rows, [NameSource.JA, NameSource.EN])[1] == {"Max A": "マックスエー"}
    assert _targets(rows, [NameSource.MANUAL])[0].skipped_brands == 1


def test_library_names_classification() -> None:
    rows = [R18Row(1, "マックスエー", "Max A"), R18Row(2, "ダブり", "T1"), R18Row(3, "ダブり", "T2")]
    plan, _ = _targets(rows)
    manual = {"手动": RuleEntry(FacetRuleAction.ALIAS, "x")}
    found = classify_library_names(plan, ["マックスエー", "Max A", "ダブり", "T1", "無い", "手动"], manual)
    assert found == {"ダブり": UnmappedReason.MULTIPLE, "無い": UnmappedReason.NONE}


def test_diff_ignores_import_time_and_code_version() -> None:
    existing = {"a": ("T", {"table": "derived_maker", "ids": [1], "imported_at": "old", "code_version": "x"})}
    same = {"a": ("T", {"table": "derived_maker", "ids": [1], "imported_at": "new", "code_version": "y"})}
    assert diff_rules(existing, same).total == 0
    moved = {"a": ("T", {"table": "derived_maker", "ids": [2]}), "b": ("T", {})}
    diff = diff_rules(existing, moved)
    assert (diff.added, diff.changed, diff.removed) == (("b",), ("a",), ())
    assert diff_rules(existing, {}).removed == ("a",)


@pytest.mark.parametrize("order", [[], [NameSource.MANUAL]])
def test_empty_orders_do_not_crash(order: list[NameSource]) -> None:
    assert _targets([R18Row(1, "a", "b")], order)[1] == {}
