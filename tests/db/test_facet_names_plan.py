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


def test_two_brands_sharing_an_english_name_fall_back_to_their_own_japanese_names() -> None:
    rows = [R18Row(1, "A", "Same"), R18Row(2, "B", "Same"), R18Row(3, "C", "C-en"), R18Row(4, "C", "C-other")]
    plan, targets = _targets(rows)
    assert targets == {}  # 被争用的名字 (Same / C) 不当来源; 退位后的显示名本身不需要规则
    assert plan.skipped_brands == 0
    assert [plan.display_of(i) for i in range(4)] == ["A", "B", "C-en", "C-other"]
    assert [(f.wanted, f.used, f.contested_with) for _i, _b, f in plan.fallback_brands()] == [
        ("en", "ja", (2,)),
        ("en", "ja", (1,)),
    ]
    assert plan.contested["Same"] is UnmappedReason.MULTIPLE and plan.contested["C"] is UnmappedReason.MULTIPLE


def test_brands_whose_every_name_is_contested_are_skipped() -> None:
    rows = [R18Row(1, "Same", "Other"), R18Row(2, "Other", "Same")]
    plan, targets = _targets(rows)
    assert targets == {} and plan.skipped_brands == 2
    assert plan.contested_of(0) == ("Other", frozenset({1}))


def test_manual_display_is_never_replaced_by_a_fallback() -> None:
    manual = {"Same": RuleEntry(FacetRuleAction.ALIAS, "手动名")}
    plan, _targets_unused = _targets([R18Row(1, "A", "Same"), R18Row(2, "B", "Same")], manual=manual)
    assert plan.fallback_of(0) is None and plan.fallback_of(1) is None
    assert plan.display_of(0) == "手动名"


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
    assert (diff.added, diff.changed, diff.stamped, diff.removed) == (
        ("b",),
        (),
        ("a",),
        (),
    )  # 目标没变、只有依据变了: 只更新依据
    assert diff_rules(existing, {"a": ("U", {"table": "derived_maker", "ids": [1]})}).changed == ("a",)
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


# --- 孪生牌子 ---

from amane.db.facet_names import Brand, contested_pairs, find_twin_groups, twin_overlap  # noqa: E402


def test_contested_pairs_lists_brands_sharing_a_name_key() -> None:
    rows = [R18Row(1, "ロイヤル", "Royal"), R18Row(2, "ROYAL", None), R18Row(3, "別", "Other")]
    assert contested_pairs(rows) == [((1,), (2,))]


def test_twin_needs_at_least_half_of_the_smaller_side_and_one() -> None:
    assert twin_overlap({"A", "B", "C", "D"}, {"A", "B", "X", "Y", "Z"})  # 2 >= 4/2
    assert twin_overlap({"A", "B", "C", "D"}, {"A", "X"})  # 较小一方是 2, 重合 1 -> 1 * 2 >= 2
    assert not twin_overlap({"A", "B", "C", "D"}, {"A", "X", "Y", "Z", "W", "V"})  # 1 * 2 < 4
    assert not twin_overlap({"A", "B", "C"}, {"X", "Y"})
    assert not twin_overlap(set(), {"A"})


def test_twin_groups_pick_the_bigger_side_as_primary_and_chain_pairs() -> None:
    dvd = {(1,): {"A1", "A2"}, (2,): {"A1", "A2", "A3", "A4"}, (3,): {"A3", "A4", "B1"}, (4,): {"Z"}}
    groups = find_twin_groups([((1,), (2,)), ((2,), (3,)), ((3,), (4,))], dvd)
    assert groups == [[(2,), (3,), (1,)]]  # 4 号没有重合, 不并


def test_twins_are_merged_into_one_brand_with_all_names_and_ids() -> None:
    rows = [R18Row(12, "ロイヤル", "Royal"), R18Row(13, "ROYAL", None), R18Row(14, "別", "Other")]
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, twins=[[(13,), (12,)]])
    assert plan.brands == 2
    twin: Brand = plan.brand_of(0)
    assert twin.ids == (12, 13) and twin.twin and set(twin.names()) == {"ロイヤル", "Royal", "ROYAL"}
    assert (
        plan.display_of(0) == "Royal"
    )  # S4: 先按设置顺序的来源 (英文), 再按成员: 13 号没有英文名, 12 号的英文名 Royal
    assert plan.contested == {}  # 争用只发生在两个孪生之间, 并起来就没有争用了
    assert plan.rules["ロイヤル"].target == "Royal" and plan.rules["ロイヤル"].twin
    assert plan.rules["ROYAL"].target == "Royal"
    assert plan.brand_index(12) == plan.brand_index(13) == 0


def test_twin_display_falls_to_the_other_member_when_the_primary_has_no_name_of_that_kind() -> None:
    rows = [R18Row(1, None, "Primary En"), R18Row(2, "副", "Twin En")]
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, twins=[[(1,), (2,)]])
    assert plan.display_of(0) == "Primary En"


# --- 第 4 轮 S4 / S5 ---


def test_s4_twin_display_goes_by_source_first_then_by_member() -> None:
    """S4: 主成员 (dvd_id 多的) 没有英文名、另一个成员有 -> 片商用英文 (不是主成员的日文名)."""
    rows = [R18Row(1, "クリムゾン", None), R18Row(2, "クリムゾン別", "Crimson")]
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, twins=[[(1,), (2,)]])
    assert plan.display_of(0) == "Crimson"
    assert plan.rules["クリムゾン"].target == "Crimson"


def test_s4_primary_member_wins_inside_the_same_source() -> None:
    rows = [R18Row(1, "主", "Primary"), R18Row(2, "副", "Secondary")]
    plan = plan_names(FacetKind.STUDIO, rows, STUDIO, {}, twins=[[(1,), (2,)]])
    assert plan.display_of(0) == "Primary"
    publisher = plan_names(FacetKind.PUBLISHER, rows, PUBLISHER, {}, twins=[[(2,), (1,)]])
    assert publisher.display_of(0) == "副"


def test_s5_overlap_only_counts_the_same_film() -> None:
    from amane.db.facet_names import DvdFilm

    def same(a: DvdFilm, b: DvdFilm, loose: bool) -> bool:
        return a.year == b.year

    a = {"MBR-006": (DvdFilm("通販", 2004, None),), "X-1": (DvdFilm("x", 2020, None),)}
    b = {
        "MBR-006": (DvdFilm("配信", 2008, None),),
        "Y-1": (DvdFilm("y", 2020, None),),
        "Y-2": (DvdFilm("y", 2020, None),),
    }
    assert not twin_overlap(a, b, same=same)  # 唯一的重合是被复用的番号
    a["X-1"] = (DvdFilm("x", 2020, None),)
    b["X-1"] = (DvdFilm("x", 2020, None),)
    assert twin_overlap(a, b, same=same)


# --- 第 6 轮: 证据分类 ---


def test_classify_sited_only_the_value_source_can_be_evidence_dmm_and_r18dev_are_conflicts() -> None:
    from amane.db.facet_names import FilmRef, SitedName, classify_sited

    ref = FilmRef(1, "AEG-003", 2020)

    def row(site: str, source: str | None, spelling: str = "SHIGEKI", current: str = "SHIGEKI") -> SitedName:
        return SitedName(ref=ref, current=current, spelling=spelling, site=site, source=source)

    assert classify_sited(row("local_nfo", "local_nfo"), "SHIGEKI", "縛激") == "side"  # 旧 NFO 即使是取值站也只算旁证
    assert classify_sited(row("local_nfo", "javlibrary"), "SHIGEKI", "縛激") == "side"  # 旧 NFO 写错, 不是取值站
    assert classify_sited(row("javlibrary", "dmm"), "SHIGEKI", "縛激") == "side"  # 母公司名
    assert classify_sited(row("mgstage", None), "SHIGEKI", "縛激") == "side"  # 没有取值记录: 不算证据
    assert classify_sited(row("dmm", "dmm"), "SHIGEKI", "縛激") == "conflict"  # AEG-003: DMM 与 r18dev 冲突
    assert classify_sited(row("r18dev:jp", "r18dev:jp"), "SHIGEKI", "縛激") == "conflict"
    assert classify_sited(row("local_nfo", "local_nfo", spelling="縛激"), "SHIGEKI", "縛激") is None  # 就是目标


def test_data_conflicts_are_listed_with_keep_rule_and_never_move_films() -> None:
    from amane.db.facet_names import FilmBrandId, FilmRef, RawFilm, data_conflicts

    plan = plan_names(
        FacetKind.PUBLISHER,
        [R18Row(20, "縛激", "SHIGEKI"), R18Row(21, "職業女子", None)],
        [NameSource.MANUAL, NameSource.JA],
        {},
    )
    raw = RawFilm(FilmRef(5, "AEG-003", 2020), "SHIGEKI", FilmBrandId(True, 21))
    [conflict] = data_conflicts(plan, {"SHIGEKI": ("縛激", [20])}, {"SHIGEKI": [raw]})
    assert conflict.keep_rule and conflict.samples == ("AEG-003",) and conflict.target == "縛激"
