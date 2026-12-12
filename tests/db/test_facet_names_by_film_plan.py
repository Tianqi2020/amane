"""按片反查的规划 (纯函数): 名字级 / 片级 / 认不回的原因 / 已有的按片规则."""

from __future__ import annotations

from collections.abc import Mapping

from amane.db.facet_names import (
    ByFilmPlan,
    FilmBrandId,
    FilmRef,
    NameSource,
    R18Row,
    UnmappedReason,
    classify_library_names,
    diff_rules,
    plan_by_film,
    plan_names,
)
from amane.db.models import FacetKind

ORDER = [NameSource.MANUAL, NameSource.EN, NameSource.JA]
ROWS = [
    R18Row(1, "エー社", "Alpha"),
    R18Row(2, "ビー社", "Beta"),
    R18Row(3, "ダブり", "Twin A"),
    R18Row(4, "ダブり", "Twin B"),
    R18Row(5, "ディー社", "Same"),
    R18Row(6, "イー社", "Same"),  # 英文名撞了: 两个牌子都不处理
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
) -> tuple[ByFilmPlan, dict[str, UnmappedReason]]:
    plan = plan_names(FacetKind.STUDIO, ROWS, ORDER, {}, exclude=exclude or [])
    in_use = names or {n: len(v) for n, v in films.items()}
    reasons = classify_library_names(plan, in_use, {})
    out = plan_by_film(plan, reasons, films, exclude=exclude or [], existing=existing or {}, present=in_use)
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
    ok, _ = _run({"ダブり": [(_film(1), _id(4))]})
    assert ok.rules["ダブり"].target == "Twin B"
    foreign, reasons = _run({"ダブり": [(_film(1), _id(1))]})
    assert foreign.rules == {} and foreign.unmapped_reasons(reasons) == {"ダブり": UnmappedReason.MULTIPLE}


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
    assert out.unmapped_reasons(reasons) == {"旧エー": UnmappedReason.NONE}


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
    assert diff_rules({"x": ("T", a)}, {"x": ("T", c)}).changed == ("x",)


CONTEST_ROWS = [
    R18Row(10, "アパッチ", "Apache"),
    R18Row(11, "アパッチ（北）", "Apache\n"),
    R18Row(12, "ロイヤル", "Royal"),
    R18Row(13, "ROYAL", None),
]


def test_names_are_stripped_before_comparing_and_displaying() -> None:
    plan = plan_names(FacetKind.STUDIO, CONTEST_ROWS, ORDER, {})
    assert plan.brand_of(1).names() == ("アパッチ（北）", "Apache")
    assert plan.contested_of(0) == ("Apache", frozenset({1}))  # 同一个英文名: 只因争用被跳过
    assert plan.display_of(0) is None


def _contest(
    films: dict[str, list[tuple[FilmRef, FilmBrandId]]], present: dict[str, int] | None = None
) -> tuple[ByFilmPlan, dict[str, UnmappedReason]]:
    plan = plan_names(FacetKind.STUDIO, CONTEST_ROWS, ORDER, {})
    in_use = present or {n: len(v) for n, v in films.items()}
    reasons = classify_library_names(plan, in_use, {})
    return plan_by_film(plan, reasons, films, present=in_use), reasons


def test_contested_brand_is_usable_when_nothing_in_the_library_belongs_to_the_other() -> None:
    out, reasons = _contest({"旧": [(_film(1), _id(10))]})
    rule = out.rules["旧"]
    assert (rule.target, rule.ids, rule.contested_with) == ("Apache", (10,), (11,))
    assert out.extra_rules["アパッチ"].contested_with == (11,)  # 争用没占的日文名一并写
    assert out.unmapped_reasons(reasons) == {}


def test_contested_brand_is_blocked_when_a_film_or_a_name_of_the_other_is_in_the_library() -> None:
    by_film, reasons = _contest({"旧": [(_film(1), _id(10))], "別": [(_film(2), _id(11))]})
    assert by_film.rules == {} and by_film.extra_rules == {}
    assert by_film.unmapped_reasons(reasons) == {
        "旧": UnmappedReason.CONTESTED_IN_LIBRARY,
        "別": UnmappedReason.CONTESTED_IN_LIBRARY,
    }
    # 11 号牌子在库里有只属于它的名字「アパッチ（北）」.
    by_name, _ = _contest({"旧": [(_film(1), _id(10))]}, {"旧": 1, "アパッチ（北）": 1})
    assert by_name.rules == {}


def test_one_of_two_contested_brands_in_the_library_is_still_usable() -> None:
    out, _ = _contest({"ロ1": [(_film(1), _id(12))], "ロ2": [(_film(2), _id(12))]})
    assert out.rules["ロ1"].target == "Royal" and out.rules["ロ2"].contested_with == (13,)
