"""(fork) 按部分重刮的第二层: 范围外字段名换算与沿用旧行时锁定状态按当前算."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from amane.lineage.recorder import build_values, lineage_names
from amane.lineage.store import value_hash


@pytest.mark.parametrize(
    ("keep", "links", "expected"),
    [
        ([], False, set()),
        (["title", "poster_urls"], False, {"title", "poster_urls"}),
        (["extrafanart"], False, {"extrafanart_urls"}),
        (["score"], False, {"scores", "rating"}),
        (["release"], False, {"release", "release_physical", "release_digital"}),
        (["plot"], True, {"plot", "external_ids", "source_urls"}),
        ([], True, {"external_ids", "source_urls"}),
    ],
)
def test_lineage_names(keep: list[str], links: bool, expected: set[str]) -> None:
    assert lineage_names(keep, links) == expected


@pytest.mark.parametrize("locked_now", [True, False])
def test_inherited_row_takes_the_lock_state_from_the_current_entry(locked_now: bool) -> None:
    meta: Any = SimpleNamespace(title="T", locked_fields=["title"] if locked_now else [])
    old = {
        "item_index": 0,
        "item_group": None,
        "value_hash": value_hash("T"),
        "origin": "site",
        "source_key": "javdb",
        "payload_sha256": "abc",
        "locked": 0 if locked_now else 1,  # 旧行记的锁定状态与现在相反
        "resource_url": None,
    }
    rows = build_values(meta, {}, {}, task_id=1, inherit={"title": [old]})
    (row,) = [r for r in rows if r["field"] == "title"]
    assert (row["source_key"], row["payload_sha256"]) == ("javdb", "abc")
    assert row["locked"] == (1 if locked_now else 0)
