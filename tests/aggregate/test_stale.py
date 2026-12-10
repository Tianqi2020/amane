"""aggregate/stale.py: 旧数据标记的原因优先级与 current_sources 过滤."""

from __future__ import annotations

from amane.aggregate.stale import STALE_MARK, StalePlan, current_sources, merge_raw_keep_stale, stale_marks, stale_sites


def test_marks_reason_priority() -> None:
    marks = stale_marks(
        ["javdb", "r18dev:jp"], [], skipped_by_prefix=["mgstage", "javdb"], clue_mismatch=["dmm", "r18dev:jp"]
    )
    assert marks["mgstage"]["reason"] == "skipped_by_prefix"
    assert marks["javdb"]["reason"] == "unknown"  # 失败压过前缀跳过 (没有 outcome 明细时原因未知)
    assert marks["dmm"]["reason"] == "clue_mismatch"
    assert marks["r18dev"]["reason"] == "clue_mismatch"  # 线索对不上压过失败


def test_current_sources_and_merge() -> None:
    plan = StalePlan(at="t", default_reason="ambiguous")
    merged = merge_raw_keep_stale({"a": {"x": 1}, "b:jp": {"x": 2}}, {}, plan)
    assert merged["a"][STALE_MARK] == {"at": "t", "reason": "ambiguous"}
    assert current_sources(merged) == {}
    assert stale_sites(merged, "t") == ["a", "b:jp"]
    # 已有标记的快照没有新理由时保持原标记 (不刷新时间).
    again = merge_raw_keep_stale(merged, {}, StalePlan(at="t2"))
    assert again["a"][STALE_MARK]["at"] == "t"
