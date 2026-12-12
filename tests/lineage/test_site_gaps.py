"""``lineage.site_gaps``: 判定「这个站没拿到」的依据; 以及清单与补抓接口."""

from __future__ import annotations

from typing import Any

from amane.aggregate.stale import STALE_MARK
from amane.lineage.site_gaps import classify_snapshots


def _stale(reason: str) -> dict[str, Any]:
    return {STALE_MARK: {"reason": reason, "tried_at": "2026-12-10T00:00:00+00:00"}}


class TestClassify:
    def test_healthy_snapshot_is_not_a_gap(self) -> None:
        assert classify_snapshots({"javdb": {"title": "t"}, "dmm": _stale("timeout")}, "javdb") is None

    def test_no_snapshot_is_missing(self) -> None:
        assert classify_snapshots({"dmm": {"title": "t"}}, "javdb") == ("missing", None, None)

    def test_failure_reason_is_failed(self) -> None:
        state, reason, tried = classify_snapshots({"javdb": _stale("login_required")}, "javdb") or (None, None, None)
        assert (state, reason, tried) == ("failed", "login_required", "2026-12-10T00:00:00+00:00")

    def test_not_fetched_is_missing_and_definite_answers_are_not_gaps(self) -> None:
        assert classify_snapshots({"javdb": _stale("not_fetched")}, "javdb") == (
            "missing",
            "not_fetched",
            "2026-12-10T00:00:00+00:00",
        )
        for reason in ("skipped_by_prefix", "ambiguous", "clue_mismatch", "nfo_not_found"):
            assert classify_snapshots({"javdb": _stale(reason)}, "javdb") is None

    def test_multilanguage_any_healthy_language_counts(self) -> None:
        snaps = {"r18dev:zh_cn": _stale("timeout"), "r18dev:jp": {"title": "t"}}
        assert classify_snapshots(snaps, "r18dev") is None
