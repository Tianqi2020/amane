"""按片反查的规划 (纯函数): 名字级 / 片级 / 认不回的原因 / 已有的按片规则."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from amane.db.facet_names import (
    ByFilmPlan,
    FilmBrandId,
    FilmChange,
    FilmRef,
    NameSource,
    R18Row,
    RawFilm,
    UnmappedReason,
    classify_library_names,
    diff_rules,
    plan_by_film,
    plan_names,
)
from amane.db.facet_rules import RuleEntry
from amane.db.models import FacetKind, FacetRuleAction

ORDER = [NameSource.MANUAL, NameSource.EN, NameSource.JA]
ROWS = [
    R18Row(1, "エー社", "Alpha"),
    R18Row(2, "ビー社", "Beta"),
    R18Row(3, "ダブり", "Twin A"),
    R18Row(4, "ダブり", "Twin B"),
    R18Row(5, "Same", "Other"),
    R18Row(6, "Other", "Same"),  # 两个牌子的日文名与英文名互相交叉争用: 所有显示名来源都被占, 两个牌子都不处理
]


def _film(i: int, number: str | None = None) -> FilmRef:
    return FilmRef(metadata_id=i, number=number or f"F-{i}", year=2020)


NOT_IN = FilmBrandId(in_r18=False, brand_id=None)
NO_ID = FilmBrandId(in_r18=True, brand_id=None)


def _id(brand_id: int) -> FilmBrandId:
    return FilmBrandId(in_r18=True, brand_id=brand_id)


def _run(
    films: dict[str, list[tuple[FilmRef, FilmBrandId]]],
    names: dict[str, int] | None = None,
    *,
    existing: Mapping[str, tuple[str | None, Mapping[str, object] | None]] | None = None,
    exclude: list[str] | None = None,
    manual: Mapping[str, RuleEntry] | None = None,
    **kwargs: Any,
) -> tuple[ByFilmPlan, dict[str, UnmappedReason]]:
    plan = plan_names(FacetKind.STUDIO, ROWS, ORDER, manual or {}, exclude=exclude or [])
    in_use = names or {n: len(v) for n, v in films.items()}
    reasons = classify_library_names(plan, in_use, manual or {})
    out = plan_by_film(plan, reasons, films, exclude=exclude or [], existing=existing or {}, present=in_use, **kwargs)
    return out, reasons


def test_all_films_one_brand_is_a_name_rule_with_counts() -> None:
    out, _ = _run({"旧エー": [(_film(1), _id(1)), (_film(2), _id(1)), (_film(3), NOT_IN), (_film(4), NO_ID)]})
    rule = out.rules["旧エー"]
    assert (rule.target, rule.ids) == ("Alpha", (1,))
    assert rule.by_film() == {"films": 4, "resolved": 2, "not_in_r18": 1, "no_brand": 1}
    assert out.film_changes == [] and out.unmapped_reasons({"旧エー": UnmappedReason.NONE}) == {}


def test_two_brands_become_film_changes_and_leftovers_are_split() -> None:
    out, reasons = _run({"混ざり": [(_film(1), _id(1)), (_film(2), _id(2)), (_film(3), NOT_IN)]})
    assert out.rules == {}
    assert sorted((c.metadata_id, c.new) for c in out.film_changes) == [(1, "Alpha"), (2, "Beta")]
    assert out.unmapped_reasons(reasons) == {"混ざり": UnmappedReason.SPLIT}


def test_two_brands_without_leftover_is_fully_handled() -> None:
    out, reasons = _run({"混ざり": [(_film(1), _id(1)), (_film(2), _id(2))]})
    assert len(out.film_changes) == 2 and out.unmapped_reasons(reasons) == {}


def test_no_resolved_film_gives_not_in_r18_or_no_brand() -> None:
    out, reasons = _run({"幽霊": [(_film(1), NOT_IN)], "無印": [(_film(2), NO_ID), (_film(3), NOT_IN)]})
    assert out.unmapped_reasons(reasons) == {
        "幽霊": UnmappedReason.NOT_IN_R18,
        "無印": UnmappedReason.NO_BRAND_IN_R18,
    }
    assert out.rules == {} and out.film_changes == []


def test_brand_skipped_for_a_manual_reason_keeps_the_original_reason() -> None:
    from amane.db.facet_rules import RuleEntry
    from amane.db.models import FacetRuleAction

    manual = {"Alpha": RuleEntry(action=FacetRuleAction.BLOCK, target_name=None)}  # 显示名有手动规则: 不是争用
    plan = plan_names(FacetKind.STUDIO, ROWS, ORDER, manual)
    reasons = classify_library_names(plan, {"撞名": 1}, manual)
    out = plan_by_film(plan, reasons, {"撞名": [(_film(1), _id(1))]}, present={"撞名": 1})
    assert out.rules == {} and out.film_changes == []
    assert out.unmapped_reasons(reasons) == {"撞名": UnmappedReason.NONE}
    [brand] = out.stats["撞名"].brands
    assert brand.usable is False


def test_contesting_brands_both_in_the_library_are_not_guessed() -> None:
    out, reasons = _run({"撞名": [(_film(1), _id(5))], "撞名2": [(_film(2), _id(6))]})
    assert out.rules == {} and out.film_changes == []
    assert out.unmapped_reasons(reasons) == {
        "撞名": UnmappedReason.CONTESTED_IN_LIBRARY,
        "撞名2": UnmappedReason.CONTESTED_IN_LIBRARY,
    }


def test_name_owned_by_brands_only_acts_when_films_point_to_its_owners() -> None:
    # 「ダブり」是 3 / 4 号牌子的名字 (对应多个); 片指向 4 号 → 认; 指向 1 号 (不是它的牌子) → 不猜.
    # 比对键属于两个牌子的名字不写名字级规则 (第 4 轮 M1), 只逐片改成片指向的牌子.
    ok, _ = _run({"ダブり": [(_film(1), _id(4)), (_film(2), _id(4))]})
    assert ok.rules == {} and [(c.metadata_id, c.new) for c in ok.film_changes] == [(1, "Twin B"), (2, "Twin B")]
    foreign, reasons = _run({"ダブり": [(_film(1), _id(1))]})
    assert foreign.rules == {} and foreign.film_changes == []
    assert foreign.unmapped_reasons(reasons) == {"ダブり": UnmappedReason.OWNER_MISMATCH}


def test_excluded_names_and_names_without_films_are_untouched() -> None:
    out, reasons = _run({"旧エー": [(_film(1), _id(1))]}, exclude=["旧エー"])
    assert out.rules == {} and out.unmapped_reasons(reasons) == reasons
    empty, reasons2 = _run({}, {"孤児": 0})
    assert empty.rules == {} and empty.unmapped_reasons(reasons2) == reasons2


def test_existing_rule_is_retained_when_the_name_is_gone_and_target_is_recomputed() -> None:
    existing = {"旧エー": ("Old Display", {"table": "derived_maker", "ids": [1], "by_film": {"films": 2}})}
    out, _ = _run({}, {}, existing=existing)
    rule = out.rules["旧エー"]
    assert (rule.target, rule.ids, rule.retained) == ("Alpha", (1,), True)
    assert rule.by_film() == {"films": 2}


def test_existing_rule_is_dropped_when_its_brand_is_gone_or_skipped() -> None:
    gone = {"旧エー": ("Alpha", {"table": "derived_maker", "ids": [99], "by_film": {"films": 1}})}
    skipped = {"旧エー": ("Same", {"table": "derived_maker", "ids": [5], "by_film": {"films": 1}})}
    assert _run({}, {}, existing=gone)[0].rules == {}
    assert _run({}, {}, existing=skipped)[0].rules == {}


def test_existing_rule_with_a_film_of_another_brand_is_a_conflict_not_a_removal() -> None:
    existing = {"旧エー": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 1}})}
    out, reasons = _run({"旧エー": [(_film(1), _id(1)), (_film(2), _id(2))]}, existing=existing)
    assert out.rules == {} and out.film_changes == []
    [conflict] = out.conflicts
    assert (conflict.name, conflict.target, conflict.others) == ("旧エー", "Alpha", ("Beta",))
    assert out.unmapped_reasons(reasons) == {"旧エー": UnmappedReason.BY_FILM_CONFLICT}


def test_existing_rule_with_only_unresolved_or_same_brand_films_stays_a_rule() -> None:
    existing = {"旧エー": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 1}})}
    out, _ = _run({"旧エー": [(_film(1), _id(1)), (_film(2), NOT_IN)]}, existing=existing)
    assert out.rules["旧エー"].by_film() == {"films": 2, "resolved": 1, "not_in_r18": 1, "no_brand": 0}
    out2, _ = _run({"旧エー": [(_film(2), NOT_IN)]}, existing=existing)
    assert out2.rules["旧エー"].target == "Alpha" and not out2.conflicts


def test_by_film_counts_take_part_in_the_rule_diff() -> None:
    a = {"table": "derived_maker", "ids": [1], "imported_at": "t1", "by_film": {"films": 1}}
    b = {"table": "derived_maker", "ids": [1], "imported_at": "t2", "by_film": {"films": 1}}
    c = {"table": "derived_maker", "ids": [1], "imported_at": "t2", "by_film": {"films": 2}}
    assert diff_rules({"x": ("T", a)}, {"x": ("T", b)}).total == 0
    # 只有依据变了 (目标没变) 不算规则「改」, 只更新依据 (stamped).
    diff = diff_rules({"x": ("T", a)}, {"x": ("T", c)})
    assert diff.changed == () and diff.stamped == ("x",) and diff.total == 0
    assert diff_rules({"x": ("T", a)}, {"x": ("U", b)}).changed == ("x",)


CONTEST_ROWS = [
    R18Row(10, "Apache", "Apache"),  # 只有一个名字, 与 11 号的英文名同键: 所有来源都被争用
    R18Row(11, "アパッチ（北）", "Apache\n"),  # 英文名被占: 显示名退到日文名
    R18Row(12, "ロイヤル", "Royal"),  # 英文名被 13 号的日文名占着: 退到日文名
    R18Row(13, "ROYAL", None),  # 只有一个名字: 所有来源都被争用
]


def test_names_are_stripped_before_comparing_and_displaying() -> None:
    plan = plan_names(FacetKind.STUDIO, CONTEST_ROWS, ORDER, {})
    assert plan.brand_of(1).names() == ("アパッチ（北）", "Apache")
    assert plan.contested_of(0) == ("Apache", frozenset({1}))  # 所有来源都被占: 只因争用被跳过
    assert plan.display_of(0) is None
    assert plan.display_of(1) == "アパッチ（北）"
    fallback = plan.fallback_of(1)
    assert fallback is not None and (fallback.wanted, fallback.used, fallback.contested_with) == ("en", "ja", (10,))
    assert plan.rules == {}  # 争用的英文名不当来源, 日文名就是显示名


def _contest(
    films: dict[str, list[tuple[FilmRef, FilmBrandId]]], present: dict[str, int] | None = None
) -> tuple[ByFilmPlan, dict[str, UnmappedReason]]:
    plan = plan_names(FacetKind.STUDIO, CONTEST_ROWS, ORDER, {})
    in_use = present or {n: len(v) for n, v in films.items()}
    reasons = classify_library_names(plan, in_use, {})
    return plan_by_film(plan, reasons, films, present=in_use), reasons


def _two(brand: int, first: int = 1) -> list[tuple[FilmRef, FilmBrandId]]:
    return [(_film(first), _id(brand)), (_film(first + 1), _id(brand))]


def test_contested_brand_is_usable_when_nothing_in_the_library_belongs_to_the_other() -> None:
    out, reasons = _contest({"旧": _two(10)})
    rule = out.rules["旧"]
    assert (rule.target, rule.ids, rule.contested_with) == ("Apache", (10,), (11,))
    assert out.unmapped_reasons(reasons) == {}


def test_contested_brand_is_blocked_when_a_film_or_a_name_of_the_other_is_in_the_library() -> None:
    by_film, reasons = _contest({"旧": [(_film(1), _id(10))], "別": [(_film(2), _id(11))]})
    assert by_film.rules == {} and by_film.extra_rules == {}
    assert by_film.unmapped_reasons(reasons) == {"旧": UnmappedReason.CONTESTED_IN_LIBRARY}
    assert [(c.metadata_id, c.new) for c in by_film.film_changes] == [
        (2, "アパッチ（北）")
    ]  # 11 号有自己的显示名, 照改
    # 11 号牌子在库里有只属于它的名字「アパッチ（北）」.
    by_name, _ = _contest({"旧": _two(10)}, {"旧": 2, "アパッチ（北）": 1})
    assert by_name.rules == {}


def test_brand_with_a_fallback_display_needs_no_activation_and_the_contested_one_follows_it() -> None:
    out, _ = _contest({"ロ1": _two(12), "ロ2": _two(12, 3)})
    assert out.rules["ロ1"].target == "ロイヤル" and out.rules["ロ2"].contested_with == ()
    fallback = out.rules["ロ1"].fallback
    assert fallback is not None and (fallback.wanted, fallback.used) == ("en", "ja")
    # 13 号的所有来源都被占; 12 号不在库里 -> 启用, 显示名用 ROYAL
    used, _ = _contest({"ロ3": _two(13)})
    assert used.rules["ロ3"].target == "ROYAL" and used.rules["ロ3"].contested_with == (12,)


# --- 第 3 轮审核 M2: 「库里在」要把比对键被共用、片又认不全的名字 / 孤儿实体算进去 ---

M2_ROWS = [
    R18Row(50, "ミルA", "Milu"),  # 日文名与 51 号争用, 英文名与 52 号争用: 所有来源都被争用
    R18Row(51, "ミルA", "Milu Other"),
    R18Row(52, "Milu", "Milu C"),
]


def _m2(
    films: dict[str, list[tuple[FilmRef, FilmBrandId]]], present: dict[str, int], **kwargs: object
) -> tuple[ByFilmPlan, dict[str, UnmappedReason]]:
    plan = plan_names(FacetKind.STUDIO, M2_ROWS, ORDER, {})
    reasons = classify_library_names(plan, present, {})
    return plan_by_film(plan, reasons, films, present=present, **kwargs), reasons  # type: ignore[arg-type]


def test_m2_name_sharing_a_key_with_the_contester_and_not_fully_recognised_counts_as_in_the_library() -> None:
    films = {"ミルA": [(_film(1), _id(50))], "Milu": [(_film(2), NOT_IN)]}
    out, reasons = _m2(films, {"ミルA": 1, "Milu": 1})
    assert out.rules == {} and out.film_changes == []
    assert out.unmapped_reasons(reasons)["ミルA"] is UnmappedReason.CONTESTED_IN_LIBRARY


def test_m2_orphan_entity_of_the_contester_counts_as_in_the_library() -> None:
    films = {"ミルA": [(_film(1), _id(50))]}
    out, _ = _m2(films, {"ミルA": 1}, entity_names={"ミルA", "Milu"})  # 「Milu」是没有影片的孤儿实体
    assert out.rules == {}


def test_m2_name_whose_films_all_point_to_the_brand_itself_does_not_count() -> None:
    films = {"ミルA": _two(50, 1), "Milu": [(_film(3), _id(50))]}
    out, reasons = _m2(films, {"ミルA": 2, "Milu": 1})
    # 两个名字的比对键都属于两个牌子: 不写名字级规则, 只逐片改成 50 号的显示名 Milu (不被争用方挡住).
    assert out.rules == {}
    assert [(c.metadata_id, c.old, c.new) for c in out.film_changes] == [(1, "ミルA", "Milu"), (2, "ミルA", "Milu")]
    assert out.unmapped_reasons(reasons) == {}


# --- 名字级规则的门槛 (M3 / S2) 与泛称闸 ---


def test_name_rule_needs_two_resolved_films_and_half_of_all_films() -> None:
    one, reasons = _run({"旧エー": [(_film(1), _id(1))]})
    assert one.rules == {} and [(c.metadata_id, c.old, c.new) for c in one.film_changes] == [(1, "旧エー", "Alpha")]
    assert one.unmapped_reasons(reasons) == {}  # 唯一的一部已改完

    few = [(_film(1), _id(1)), (_film(2), _id(1))] + [(_film(i), NOT_IN) for i in (3, 4, 5)]
    weak, reasons = _run({"旧エー": few})
    assert weak.rules == {} and len(weak.film_changes) == 2  # 2 / 5 不到一半: 只改认到的片
    assert weak.unmapped_reasons(reasons) == {"旧エー": UnmappedReason.SPLIT}

    enough = [(_film(1), _id(1)), (_film(2), _id(1)), (_film(3), NOT_IN), (_film(4), NOT_IN)]
    strong, _ = _run({"旧エー": enough})
    assert strong.rules["旧エー"].by_film()["resolved"] == 2 and strong.film_changes == []


def test_generic_name_only_gets_film_level_changes() -> None:
    films = {"旧エー": [(_film(1), _id(1)), (_film(2), _id(1)), (_film(3), _id(1))]}
    out, reasons = _run(films, generic={"旧エー"})
    assert out.rules == {} and len(out.film_changes) == 3
    assert out.unmapped_reasons(reasons) == {}


def test_existing_rule_of_a_generic_name_is_not_kept() -> None:
    existing = {"旧エー": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 3}})}
    out, _ = _run({}, {}, existing=existing, generic={"旧エー"})
    assert out.rules == {}


# --- S3: 按片规则同样不形成多跳 ---


def test_retained_by_film_rule_whose_source_is_a_manual_target_is_dropped() -> None:
    manual = {"foo": RuleEntry(FacetRuleAction.ALIAS, "旧エー")}
    existing = {"旧エー": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 2}})}
    out, _ = _run({}, {}, existing=existing, manual=manual)
    assert out.rules == {}  # 手动规则 foo → 旧エー 不再往别处指


def test_retained_rule_whose_source_is_a_display_name_is_dropped_so_no_chain_forms() -> None:
    existing = {
        "Alpha": ("Beta", {"table": "derived_maker", "ids": [2], "by_film": {"films": 2}}),
        "旧エー": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 2}}),
    }
    out, _ = _run({}, {}, existing=existing)
    # 「Alpha → Beta」的来源名是 1 号牌子的显示名 (旧エー → Alpha → Beta 会形成两跳), 不保留.
    assert {n: r.target for n, r in out.rules.items()} == {"旧エー": "Alpha"}


# --- 已有按片规则再按原始快照核对 ---


def test_rule_is_checked_against_raw_snapshots_and_the_films_are_fixed() -> None:
    existing = {"旧エー": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 3}})}
    raw = {
        "旧エー": [
            RawFilm(_film(9), "Alpha", _id(2)),  # 规则把它改成了 Alpha, 它在 r18dev 里是 Beta 的片
            RawFilm(_film(10), "Alpha", _id(1)),  # 同一个牌子: 没问题
            RawFilm(_film(11), "旧エー", _id(2)),  # 值还是来源名: 已由按名字核对处理
            RawFilm(_film(12), "用户改的", _id(2)),  # 值不是规则目标 (用户改过): 不碰
            RawFilm(_film(13), "Alpha", NOT_IN),  # 认不到: 不动
        ]
    }
    out, _ = _run({}, {}, existing=existing, raw_films=raw)
    # 第 4 轮 S2: raw 已证明来源名两家共用 -> 不保留名字级规则, 只逐片改.
    [conflict] = out.conflicts
    assert (conflict.name, conflict.target, conflict.others, conflict.films, conflict.samples) == (
        "旧エー",
        "Alpha",
        ("Beta",),
        1,
        ("F-9",),
    )
    assert out.film_changes == [FilmChange(9, "F-9", "Alpha", "Beta", (2,))]
    assert out.rules == {}  # S2: 规则不保留


# --- M1 (纯函数): 启用的争用牌子的显示名 ---


def test_activated_display_name_with_films_of_the_contester_is_a_conflict() -> None:
    existing = {
        "旧": ("Apache", {"table": "derived_maker", "ids": [10], "contested_with": [11], "by_film": {"films": 2}})
    }
    plan = plan_names(FacetKind.STUDIO, CONTEST_ROWS, ORDER, {})
    films = {"Apache": [(_film(1), _id(10)), (_film(2), _id(11))]}
    reasons = classify_library_names(plan, {"Apache": 2}, {})
    out = plan_by_film(plan, reasons, films, existing=existing, present={"Apache": 2})
    [conflict] = out.conflicts
    assert (conflict.name, conflict.contested, conflict.films, conflict.others) == (
        "Apache",
        True,
        1,
        ("アパッチ（北）",),
    )
    # 第 4 轮 S1: 对方牌子有可用的、不同的显示名 -> 它的片逐片改成它自己的显示名 (冲突照列), 不再留给人补.
    assert [(c.metadata_id, c.old, c.new) for c in out.film_changes] == [(2, "Apache", "アパッチ（北）")]
    assert out.unmapped_reasons(reasons) == {}
    ok = plan_by_film(plan, reasons, {"Apache": _two(10)}, existing=existing, present={"Apache": 2})
    assert ok.conflicts == [] and ok.unmapped_reasons(reasons) == {}


def test_evidence_identity_includes_twins_and_display_fallback() -> None:
    a = {"table": "derived_maker", "ids": [1]}
    assert diff_rules({"x": ("T", a)}, {"x": ("T", {**a, "twins": [1, 2]})}).stamped == ("x",)
    assert diff_rules(
        {"x": ("T", a)}, {"x": ("T", {**a, "display_fallback": {"wanted": "en", "used": "ja"}})}
    ).stamped == ("x",)
    same = {**a, "display_fallback": {"wanted": "en", "used": "ja", "contested_with": [3]}, "imported_at": "t"}
    assert diff_rules({"x": ("T", same)}, {"x": ("T", {**same, "imported_at": "u"})}).total == 0


# --- 第 4 轮 ---


def test_m1_name_shared_by_two_brands_never_gets_a_name_rule() -> None:
    rows = [R18Row(1, "A社", "Shared"), R18Row(2, "B社", "SHARED"), R18Row(3, "C社", "Other")]
    plan = plan_names(FacetKind.STUDIO, rows, ORDER, {})
    reasons = classify_library_names(plan, {"Shared": 2}, {})
    films = {"Shared": _two(1)}
    out = plan_by_film(plan, reasons, films, present={"Shared": 2})
    assert out.rules == {}
    assert [(c.metadata_id, c.old, c.new) for c in out.film_changes] == [(1, "Shared", "A社"), (2, "Shared", "A社")]
    assert out.unmapped_reasons(reasons) == {}


def test_s1_films_of_the_other_brand_in_an_activated_display_name_move_to_its_own_display_name() -> None:
    existing = {
        "旧": ("Apache", {"table": "derived_maker", "ids": [10], "contested_with": [11], "by_film": {"films": 2}})
    }
    plan = plan_names(FacetKind.STUDIO, CONTEST_ROWS, ORDER, {})
    films = {"Apache": [(_film(1), _id(10)), (_film(2), _id(11))]}
    reasons = classify_library_names(plan, {"Apache": 2}, {})
    out = plan_by_film(plan, reasons, films, existing=existing, present={"Apache": 2})
    assert [(c.metadata_id, c.old, c.new) for c in out.film_changes] == [(2, "Apache", "アパッチ（北）")]
    assert len(out.conflicts) == 1
    assert out.unmapped_reasons(reasons) == {}


def test_s3_retained_rule_is_dropped_when_the_source_name_now_belongs_to_another_brand() -> None:
    """S3 (P7): 以前写过「Neo → Alpha」, 新数据包里出现牌子 ネオ / Neo -> 来源名现在归别的牌子, 不保留 (否则形成两跳并走新牌子的片)."""
    rows = [*ROWS, R18Row(9, "ネオ", "Neo")]
    plan = plan_names(FacetKind.STUDIO, rows, ORDER, {})
    existing = {"Neo": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 2}})}
    out = plan_by_film(plan, {}, {}, existing=existing, present={})
    assert out.rules == {}


def test_s3_retained_rule_is_dropped_when_its_source_is_a_display_name_or_a_rule_target() -> None:
    rows = [*ROWS, R18Row(9, "ネオ", "Neo")]
    plan = plan_names(FacetKind.STUDIO, rows, ORDER, {})
    assert plan.display_of(plan.brand_index(9) or 0) == "Neo"
    existing = {"ネオ": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 2}})}
    out = plan_by_film(plan, {}, {}, existing=existing, present={})
    assert out.rules == {}


def test_s2_raw_snapshots_pointing_elsewhere_stop_the_name_rule() -> None:
    raw = {"旧エー": [RawFilm(_film(9), "旧エー", _id(2))]}
    out, _ = _run({"旧エー": _two(1)}, raw_films=raw)
    assert out.rules == {}
    assert [(c.old, c.new) for c in out.film_changes] == [("旧エー", "Alpha")] * 2


def test_small_2_excluded_source_does_not_keep_the_contested_brand_activated() -> None:
    rows = [
        R18Row(60, "ミナミ共有", "Own Name"),
        R18Row(61, "ミナミ共有", "Other"),
    ]  # 厂牌只用日文名: 60 号被 61 号占着, 英文名没人占
    existing = {
        "旧共有": (
            "ミナミ共有",
            {"table": "derived_label", "ids": [60], "contested_with": [61], "by_film": {"films": 2}},
        )
    }
    plan = plan_names(FacetKind.PUBLISHER, rows, [NameSource.MANUAL, NameSource.JA], {})
    reasons = classify_library_names(plan, {}, {})
    kept = plan_by_film(plan, reasons, {}, existing=existing, present={})
    assert "旧共有" in kept.rules and set(kept.extra_rules) == {"Own Name"}  # 没排除: 牌子启用, 补写英文名的规则
    out = plan_by_film(plan, reasons, {}, existing=existing, present={}, exclude=["旧共有"])
    assert out.rules == {} and out.extra_rules == {}  # 排除名单里的来源名不再维持启用: 一次同步就收敛


def test_small_3_stats_keep_how_many_brands_own_the_name() -> None:
    out, _ = _run({"ダブり": [(_film(1), NOT_IN)]})
    assert out.stats["ダブり"].name_brands == 2


# --- 第 4 轮审核小问题: 原样保留的规则 (raw_kept) 不形成多跳、显示名换了目标重算; 守卫挡下的名字只认同一个牌子的旧规则 ---

# 别家 (2 号) 的片被规则改成了 Alpha: 原始快照是唯一拦截原因
_RAW_AGAINST = {"旧エー": [RawFilm(_film(9), "Alpha", _id(2))]}


def test_raw_kept_rule_whose_source_is_a_manual_target_is_not_kept() -> None:
    existing = {"旧エー": ("Alpha", {"table": "derived_maker", "ids": [1], "by_film": {"films": 2}})}
    kept, _ = _run({}, {}, existing=existing, raw_films=_RAW_AGAINST)
    assert kept.raw_kept == {"旧エー"}  # 对照: 原样保留
    manual = {"foo": RuleEntry(FacetRuleAction.ALIAS, "旧エー")}
    out, _ = _run({}, {}, existing=existing, manual=manual, raw_films=_RAW_AGAINST)
    assert out.raw_kept == set() and out.rules == {} and out.retained_rules == {}  # foo → 旧エー → Alpha 会成两跳


def test_raw_kept_rule_target_follows_the_brands_current_display_name() -> None:
    existing = {"旧エー": ("Old Display", {"table": "derived_maker", "ids": [1], "by_film": {"films": 2}})}
    raw = {"旧エー": [RawFilm(_film(9), "Old Display", _id(2))]}
    out, _ = _run({}, {}, existing=existing, raw_films=raw)
    assert out.raw_kept == {"旧エー"} and out.rules == {}  # 仍只逐片处理, 不整体改名
    rule = out.retained_rules["旧エー"]
    assert (rule.target, rule.ids, rule.retained, rule.by_film()) == ("Alpha", (1,), True, {"films": 2})
    assert out.film_changes == [FilmChange(9, "F-9", "Old Display", "Beta", (2,))]
    same, _ = _run({}, {}, existing={"旧エー": ("Alpha", existing["旧エー"][1])}, raw_films=_RAW_AGAINST)
    assert same.raw_kept == {"旧エー"} and same.retained_rules == {}  # 显示名没换: 原样保留, 不重写


def test_guarded_name_whose_old_row_points_to_another_brand_is_not_raw_kept() -> None:
    plan = plan_names(FacetKind.STUDIO, ROWS, ORDER, {})
    assert plan.rules["エー社"].target == "Alpha"
    owner = plan.brand_index(1)
    assert owner is not None
    del plan.rules["エー社"]  # 守卫挡下 (guard_rules_by_raw 同样从 plan.rules 删掉)
    raw = {"エー社": [RawFilm(_film(9), "Alpha", _id(2))]}
    same = {"エー社": ("Alpha", {"table": "derived_maker", "ids": [1]})}
    other = {"エー社": ("Beta", {"table": "derived_maker", "ids": [2], "by_film": {"films": 2}})}
    kept = plan_by_film(plan, {}, {}, existing=same, present={}, raw_films=raw, guarded={"エー社": owner})
    assert kept.raw_kept == {"エー社"}
    out = plan_by_film(plan, {}, {}, existing=other, present={}, raw_films=raw, guarded={"エー社": owner})
    assert out.raw_kept == set()  # 指向别的牌子的旧按片规则因别的原因作废, 不算只被原始快照挡下
