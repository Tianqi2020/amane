"""(fork) 离线重判的保险: 规则改动后与冲突各站都不再判为不同片的主站标记作废, 别的标记照旧挡."""

from typing import Any

import pytest

from amane.aggregate.engine import void_rule_marks
from amane.aggregate.models import AggregateResult
from amane.handlers.scrape import ScrapeHandler

_ACTORS = [{"name": "浜辺栞帆"}]


def _snapshots(site: str = "dmm", runtime: int | None = None, **mark: Any) -> dict[str, dict[str, Any]]:
    """实体版发售日比另一站的配信日早 (VDD-002 的形状): 现行规则下不判为不同片; ``runtime`` 与对方差很远时仍是另一部."""
    old = {"number": "VDD-002", "title": "女子社員の誘惑とその一部始終", "actors": _ACTORS}
    return {
        "r18dev": {**old, "release": "2007-03-21", "release_digital": "2007-03-21", "runtime": 120},
        site: {
            **old,
            "release": "2006-07-05",
            "release_physical": "2006-07-05",
            "runtime": runtime,
            "_identity": {
                "state": "excluded",
                "conflicts_with": ["r18dev"],
                "dimensions": ["date"],
                "basis": "confirmed_anchor",
                "reason": "confirmed_anchor",
                **mark,
            },
        },
    }


def _guard(raw: dict[str, dict[str, Any]], site: str = "dmm") -> list[str]:
    result = AggregateResult.__new__(AggregateResult)
    result.field_sources = {"release": site}
    result.witness = None
    return ScrapeHandler._rejudge_conflict(result, raw)


def test_stale_main_mark_is_void() -> None:
    raw = _snapshots()
    assert void_rule_marks(raw) == {"dmm"}
    assert _guard(raw) == []


@pytest.mark.parametrize(
    "mark",
    [
        {"basis": "user_witness", "reason": "user_witness"},
        {"basis": "file_duration", "reason": "file_duration"},
        {"basis": None, "reason": "rescue_conflict"},
        {"basis": None, "reason": "source_conflict", "conflicts_with": ["r18dev", "file_witness"]},
        {"conflicts_with": ["r18dev", "javdb"]},
        {"conflicts_with": []},
    ],
)
def test_other_marks_still_block(mark: dict[str, Any]) -> None:
    raw = _snapshots(**mark)
    assert void_rule_marks(raw) == frozenset()
    assert _guard(raw)


def test_mark_left_by_the_old_nfo_narrowing_does_not_block() -> None:
    """(fork) 旧 NFO 窄化打的标记不是站与站之间比出来的, 重判后不拿它挡回 (清单 A-16)."""
    assert _guard(_snapshots(basis=None, reason="nfo_narrowed")) == []


def test_main_mark_without_a_reason_still_blocks() -> None:
    raw = _snapshots()
    del raw["dmm"]["_identity"]["reason"], raw["dmm"]["_identity"]["basis"]
    assert void_rule_marks(raw) == frozenset()
    assert _guard(raw)


def test_another_film_with_the_same_number_still_blocks() -> None:
    raw = _snapshots(runtime=45)
    raw["dmm"].update(title="別の作品のまったく違う題名です", actors=[{"name": "別の女優"}])
    assert void_rule_marks(raw) == frozenset()
    assert _guard(raw)
