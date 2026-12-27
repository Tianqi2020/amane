"""(fork) 现名按单人作品上各名字的使用时间定 (清单 B-07): 不重叠取最新, 重叠不改名."""

from __future__ import annotations

from datetime import date

import pytest

from amane.aggregate.film_name_credits import NameCredit, film_credit
from amane.aggregate.latest_stage_name import (
    decide_current_name,
    name_usage,
    overlapping_periods,
    settle_current_name,
)
from amane.crawlers.actor import ActorMetadata
from amane.crawlers.actor.avbase_credits import is_solo_work

OLD, NEW = "架空旧名", "架空新名"


def _pages(solo: dict[str, list[list[str]]]) -> dict[str, ActorMetadata]:
    """avbase 页 (没给 ``current_name``) 加一个记着两个名字的别站页面."""
    return {
        "avbase": ActorMetadata(name=OLD, solo_credits=solo),
        "minnano": ActorMetadata(name=OLD, aliases=[NEW]),
    }


def test_names_used_at_separate_times_take_the_newest_without_current_name() -> None:
    pages = _pages({OLD: [["2022-04-01", "ZZA-001"]], NEW: [["2026-05-01", "ZZA-002"]]})
    decided = settle_current_name(pages, None, OLD)
    assert decided is not None and decided.name == NEW
    assert "ZZA-002" in decided.basis and "ZZA-001" in decided.basis


def test_a_name_used_again_much_later_is_not_an_overlap() -> None:
    solo = {
        OLD: [["2021-01-01", "ZZA-001"], ["2026-05-01", "ZZA-003"]],
        NEW: [["2023-01-01", "ZZA-002"]],
    }
    assert not overlapping_periods(name_usage(_pages(solo), None, NEW))
    decided = decide_current_name(_pages(solo), None, NEW)
    assert decided is not None and decided.name == OLD


def test_overlapping_times_keep_the_name() -> None:
    solo = {
        OLD: [["2024-01-01", "ZZA-001"], ["2024-09-01", "ZZA-003"]],
        NEW: [["2024-05-01", "ZZA-002"]],
    }
    assert len(overlapping_periods(name_usage(_pages(solo), None, OLD))) == 1
    assert settle_current_name(_pages(solo), None, OLD) is None


def test_names_only_avbase_records_are_not_counted() -> None:
    pages = _pages({OLD: [["2024-01-01", "ZZA-001"]], "一回限り": [["2026-01-01", "ZZA-002"]]})
    decided = decide_current_name(pages, None, OLD)
    assert decided is not None and decided.name == OLD


def test_cut_from_an_older_library_film_is_not_counted() -> None:
    pages = _pages({OLD: [["2025-01-01", "ZZB-100", "ZZA-001"]], NEW: [["2024-12-01", "ZZA-002"]]})
    credit = NameCredit("ZZA-001", date(2018, 4, 1), OLD, solo=True)
    assert [p.last for p in name_usage(pages, None, OLD, [credit])] == ["2018-04-01", "2024-12-01"]


@pytest.mark.parametrize(
    ("work", "solo"),
    [
        pytest.param({"actors": [{}], "title": "ある日", "work_id": "SIRO-001"}, True, id="素人"),
        pytest.param({"actors": [{}, {}], "title": "ある日", "work_id": "ZZA-001"}, False, id="多人"),
        pytest.param({"actors": [{}], "title": "総集編", "work_id": "ZZA-001"}, False, id="合集"),
    ],
)
def test_solo_work(work: dict[str, object], solo: bool) -> None:
    assert is_solo_work(work) is solo


@pytest.mark.parametrize(("cast", "solo"), [(["甲"], True), (["甲", "乙"], False)])
def test_library_film_solo_mark(cast: list[str], solo: bool) -> None:
    raw = {"avbase": {"actors": [{"name": n} for n in cast]}}
    found = film_credit("ZZA-001", "2024-01-01", "ある日", raw, {"甲"})
    assert found is not None and found.solo is solo
