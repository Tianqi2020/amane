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
    # 来源是某条手动规则的目标: 不再往别处指.
    manual2 = {"foo": RuleEntry(FacetRuleAction.ALIAS, "マックスエー")}
    assert "マックスエー" not in _targets([R18Row(1, "マックスエー", "Max A")], manual=manual2)[1]


def test_manual_display_that_belongs_to_another_brand_is_a_conflict() -> None:
    # M4: 手动规则「Max A → X」, 而 X 是另一个牌子 (id 2) 的名字: 这个牌子不新写规则、不并入, 已有的自动规则行原样保留.
    manual = {"Max A": RuleEntry(FacetRuleAction.ALIAS, "X")}
    rows = [R18Row(1, "マックスエー", "Max A"), R18Row(2, "X", "Other")]
    plan, targets = _targets(rows, manual=manual)
    assert targets == {} and plan.preserve == {"マックスエー", "Max A"}
    assert plan.skipped_brands == 1
    assert [(b.display, b.conflict) for b in plan.manual_brands] == [("X", True)]
    found = classify_library_names(plan, ["マックスエー", "X", "Other", "Max A"], manual)
    assert found == {"マックスエー": UnmappedReason.MANUAL_CONFLICT}


def test_manual_display_that_is_the_brands_own_name_is_not_a_conflict() -> None:
    manual = {"マックスエー": RuleEntry(FacetRuleAction.ALIAS, "Max A")}
    plan, targets = _targets([R18Row(1, "マックスエー", "Max A")], manual=manual)
    assert targets == {} and not plan.preserve  # 名字已有手动规则: 不写
    assert [b.conflict for b in plan.manual_brands] == [False]


def test_same_key_variants_join_the_brand_when_the_key_is_unique() -> None:
    # M2(b): 「エス・ワン」和「エスワン」同键且只属于一个牌子: 并入显示名.
    rows = [R18Row(300, "エスワン", "S1 NO.1 STYLE"), R18Row(1, "A", "A-en"), R18Row(2, "A", "A-other")]
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, extra_names=["エス・ワン", "エスワン", "A", "無関係"])
    assert {s: r.target for s, r in plan.rules.items()} == {"エスワン": "S1 NO.1 STYLE", "エス・ワン": "S1 NO.1 STYLE"}
    # 争用键 (A 属于两个牌子) 的写法不并入; 认得 = 同键且唯一.
    found = classify_library_names(plan, ["エス・ワン", "A", "無関係"], {})
    assert found == {"A": UnmappedReason.MULTIPLE, "無関係": UnmappedReason.NONE}


def test_excluded_names_get_no_rule() -> None:
    rows = [R18Row(1, "マックスエー", "Max A")]
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, exclude=["マックスエー"])
    assert plan.rules == {}


def test_manual_targets_and_displays_are_recognised() -> None:
    # S2: 手动加的显示名 (中文) 与没被跳过的牌子的显示名都算认得.
    manual = {"Max A": RuleEntry(FacetRuleAction.ALIAS, "麦克斯A")}
    plan, _ = _targets([R18Row(1, "マックスエー", "Max A")], manual=manual)
    assert classify_library_names(plan, ["麦克斯A", "マックスエー"], manual) == {}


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


def test_manual_display_with_own_manual_rule_preserves_the_existing_rows() -> None:
    # B1: 显示名自己有手动规则时, 牌子整个不处理, 但已有的自动规则行要保留 (名字放进 preserve).
    rows = [R18Row(40046, "マックスエー", "Max A")]
    manual = {"Max A": RuleEntry(FacetRuleAction.ALIAS, "麦克斯A")}
    plan = plan_names(FacetKind.STUDIO, rows, [NameSource.EN, NameSource.JA], manual)
    assert plan.rules == {} and plan.preserve == {"マックスエー", "Max A"}
    excluded = plan_names(FacetKind.STUDIO, rows, [NameSource.EN, NameSource.JA], manual, exclude=["マックスエー"])
    assert excluded.preserve == {"Max A"}


def test_exclude_goes_by_match_key() -> None:
    # B3: 排除名单按比对键生效, 主循环与同键并入都不写比对键落在里面的规则.
    rows = [R18Row(300, "エスワン", "S1 NO.1 STYLE")]
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, extra_names=["エス・ワン"], exclude=["エス ワン"])
    assert plan.rules == {}
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, extra_names=["エス・ワン"], exclude=["他社"])
    assert set(plan.rules) == {"エスワン", "エス・ワン"}


def test_manual_brands_conflict_flag_matches_what_is_skipped() -> None:
    # r2 小问题 4: 显示名来自手动规则、而显示名自己也有手动规则的牌子整个不处理, 列表里的标记要是 conflict.
    rows = [R18Row(1, "A", "A-en")]
    manual = {"A": RuleEntry(FacetRuleAction.ALIAS, "B"), "B": RuleEntry(FacetRuleAction.ALIAS, "C")}
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, manual)
    assert plan.rules == {} and [(b.display, b.conflict) for b in plan.manual_brands] == [("B", True)]
