"""scripts/recompute_preview.py: 两侧重算结果归类成 data-change 清单."""

from __future__ import annotations

from typing import Any

from scripts import recompute_preview as preview


def film(changed: dict[str, tuple[Any, Any]], *, adopted: bool = True, **more: Any) -> dict[str, Any]:
    return {
        "number": "ABC-001",
        "variant": "",
        "status": "differs",
        "changed": list(changed),
        "detail": {name: {"stored": old, "candidate": new} for name, (old, new) in changed.items()},
        "adopted": adopted,
        **more,
    }


def test_rows_are_split_by_which_code_changes_them() -> None:
    base = film({"title": ("旧", "新"), "runtime": (100, 90), "studio": ("S", "T")})
    pr = film({"title": ("旧", "新"), "runtime": (100, 120), "release": (None, "2020-01-01")})

    rows, images, only_base = preview.film_rows({"1": base}, {"1": pr}, {"1": ["rule-a"]})

    assert {r["field"]: r["category"] for r in rows} == {
        "title": preview.BOTH_SAME,
        "runtime": preview.BOTH_DIFFER,
        "release": preview.ONLY_PR,
    }
    assert [r["field"] for r in only_base] == ["studio"]
    assert not images
    by_field = {r["field"]: r for r in rows}
    assert (by_field["release"]["before"], by_field["release"]["after"]) == ("", "2020-01-01")
    assert "基线会改成 90" in by_field["runtime"]["reason"]
    assert "rule-a" in by_field["release"]["reason"]


def test_held_and_unchanged_films_are_not_listed() -> None:
    held = film({"title": ("旧", "")}, adopted=False)
    same = film({"title": ("旧", "新")}) | {"status": "same"}

    rows, _, only_base = preview.film_rows({}, {"1": held, "2": same}, {})

    assert not rows
    assert not only_base


def test_image_rows_do_not_claim_the_result() -> None:
    pr = film({"thumb_urls": ("http://a/1.jpg", "http://b/2.jpg")}, images={"thumb_urls": "换首张"})

    rows, images, _ = preview.film_rows({}, {"1": pr}, {})

    assert rows[0]["after"] == "(联网重做图片后才知道; 现算候选: http://b/2.jpg)"
    assert rows[0]["reason"].startswith("换首张")
    assert [i["kind"] for i in images] == ["换首张"]


def test_changes_outside_compared_fields_are_listed() -> None:
    pr = film({}, extra={"costar_changes": ["甲|"], "source_changes": {"plot": {"stored": "a", "candidate": "b"}}})

    rows, _, _ = preview.film_rows({}, {"1": pr}, {})

    assert {r["field"] for r in rows} == {"costars", "field_sources.plot"}


def test_series_bookkeeping_is_counted_not_listed() -> None:
    work = dict.fromkeys((*preview.SERIES_COLUMNS, *preview.SERIES_BOOKKEEPING))
    work |= {"catalog_id": 3, "number": "ABC-001", "official_release": "2020-01-01"}
    before = {"1": work, "2": work | {"number": "ABC-002"}}
    after = {"1": work | {"official_release": None}, "2": before["2"] | {"kind_version": 6}}

    changes, bookkeeping = preview.series_changes(before, after)
    rows, only_base = preview.series_rows({}, changes)

    assert bookkeeping == 1
    assert not only_base
    assert rows == [
        {
            "target": "系列清单 3 ABC-001",
            "field": "official_release",
            "before": "2020-01-01",
            "after": "",
            "reason": preview.CATEGORY_TEXT[preview.ONLY_PR],
            "category": preview.ONLY_PR,
        }
    ]
