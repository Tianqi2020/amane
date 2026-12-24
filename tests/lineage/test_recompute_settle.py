"""(fork) 采用后哪些字段还算有差异 (``lineage/recompute_settle.py``)."""

from __future__ import annotations

from amane.lineage.recompute_settle import unadopted_fields


def test_changed_or_matching_values_are_settled() -> None:
    detail = {
        "plot": {"stored": "旧译", "candidate": "新译"},
        "series": {"stored": "甲", "candidate": "甲（乙）"},
        "source_urls": {"stored": {"a": "1", "b": "2"}, "candidate": {"a": "1"}},
    }
    now = {"plot": "又一版译文", "series": "甲（乙）", "source_urls": {"a": "1", "b": "2"}}
    assert unadopted_fields(["plot", "series", "source_urls"], detail, now) == []


def test_untouched_value_with_something_new_stays() -> None:
    detail = {"external_ids": {"stored": {"a": "1"}, "candidate": {"a": "1", "c": "3"}}}
    assert unadopted_fields(["external_ids"], detail, {"external_ids": {"a": "1"}}) == ["external_ids"]
