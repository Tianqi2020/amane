"""多语言站 (``r18dev:jp`` / ``r18dev:zh_cn``) 的按组字段: 来源列保持站名, 快照哈希取这个组自己的快照 (W15)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from amane.lineage.recorder import build_values
from amane.lineage.store import payload_sha256


def _meta(external_ids: dict[str, Any]) -> Any:
    return SimpleNamespace(
        id=1,
        number="ABC-001",
        variant="",
        locked_fields=[],
        raw={},
        **dict.fromkeys(("plot", "studio", "publisher", "series", "release", "release_physical", "release_digital")),
        title=None,
        runtime=None,
        actors=[],
        directors=[],
        tags=[],
        poster_urls=[],
        thumb_urls=[],
        trailer_urls=[],
        extrafanart_urls={},
        scores={},
        external_ids=external_ids,
        source_urls={},
        rating=None,
    )


JP = {"number": "ABC-001", "title": "日", "external_ids": {"content_id": "abc001"}}
ZH = {"number": "ABC-001", "title": "中", "external_ids": {"content_id": "abc001z"}}


@pytest.mark.parametrize(
    ("groups", "snapshots", "expected"),
    [
        pytest.param(
            {"r18dev:jp": {"content_id": "abc001"}},
            {"r18dev:jp": JP, "r18dev:zh_cn": ZH},
            {"r18dev:jp": JP},
            id="日文组",
        ),
        pytest.param(
            {"r18dev:jp": {"content_id": "abc001"}, "r18dev:zh_cn": {"content_id": "abc001z"}},
            {"r18dev:jp": JP, "r18dev:zh_cn": ZH},
            {"r18dev:jp": JP, "r18dev:zh_cn": ZH},
            id="两种语言各取各的哈希",
        ),
    ],
)
def test_group_rows_carry_the_group_snapshot_hash(
    groups: dict[str, Any], snapshots: dict[str, Any], expected: dict[str, Any]
) -> None:
    meta = _meta(groups)
    rows = [
        r for r in build_values(meta, {"external_ids": "r18dev"}, snapshots, task_id=3) if r["field"] == "external_ids"
    ]
    assert {r["item_group"] for r in rows} == set(expected)
    for row in rows:
        assert row["source_key"] == "r18dev"  # 追溯按站过滤的口径不变
        assert row["payload_sha256"] == payload_sha256(expected[row["item_group"]])
        assert row["payload_sha256"] is not None


def test_group_without_a_snapshot_keeps_the_hash_empty_and_plain_site_is_unchanged() -> None:
    meta = _meta({"r18dev:jp": {"content_id": "abc001"}})
    (row,) = [
        r for r in build_values(meta, {"external_ids": "r18dev"}, {}, task_id=None) if r["field"] == "external_ids"
    ]
    assert row["payload_sha256"] is None  # 没有这个组的快照就不编造
    plain = _meta({"dmm": {"content_id": "x"}})
    snapshots = {"dmm": {"number": "ABC-001", "external_ids": {"content_id": "x"}}}
    (row,) = [
        r for r in build_values(plain, {"external_ids": "dmm"}, snapshots, task_id=None) if r["field"] == "external_ids"
    ]
    assert row["source_key"] == "dmm" and row["payload_sha256"] == payload_sha256(snapshots["dmm"])
