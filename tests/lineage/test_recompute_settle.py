"""(fork) 采用后哪些字段还算有差异 (``lineage/recompute_settle.py``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import Metadata
from amane.lineage import append_only as ao
from amane.lineage import recompute as store_api
from amane.lineage.recompute_settle import settle_adopted, unadopted_fields
from amane.lineage.store import LineageStore

if TYPE_CHECKING:
    from pathlib import Path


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


@pytest.mark.asyncio
async def test_settle_adopted_rewrites_the_result_row(tmp_path: Path) -> None:
    """真写一次库: 采用后「有差异」要能结掉, 备注说明原因; 仍没动的字段留着."""
    store = LineageStore(tmp_path / "lineage.db")
    try:
        rows = []
        for metadata_id, field, stored, candidate in (
            (1, "title", "旧", "新"),
            (2, "external_ids", {"a": "1"}, {"a": "1", "c": "3"}),
        ):
            cmp = store_api.Comparison(
                status="differs", changed=[field], detail={field: {"stored": stored, "candidate": candidate}}
            )
            rows.append(
                store_api.result_row(
                    run_id="r", metadata_id=metadata_id, number="AAA-001", variant="", status="differs", comparison=cmp
                )
            )
        await store_api.save_results(store, rows)

        await settle_adopted(store, Metadata(id=1, number="AAA-001", title="新"))
        await settle_adopted(store, Metadata(id=2, number="AAA-001", title="t", external_ids={"a": "1"}))

        conn = await store.connection()
        first, second = await ao.current_rows(conn, store_api.RESULTS)
        assert (first["metadata_id"], first["status"], first["changed_fields"]) == (1, "same", "[]")
        assert first["note"].startswith("已采用")
        assert (second["metadata_id"], second["status"]) == (2, "differs")
        assert "external_ids" in second["note"]
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra", "now", "status"),
    [
        ({"stale_hashes": ["old"]}, {"stale_hashes": []}, "same"),
        ({"stale_hashes": ["old"]}, {"stale_hashes": ["old"]}, "differs"),
        ({"stale_hashes": ["old"]}, {"stale_hashes": None}, "differs"),
        ({"legacy_reviews": ["title"]}, {}, "same"),
        ({"legacy_reviews": ["title"]}, {"legacy_reviews": ["title"]}, "differs"),
        ({"stale_costars": ["甲（"]}, {"stale_costars": ["甲（"]}, "differs"),
        ({"source_changes": {"plot": {"stored": "local_nfo", "candidate": "dmm"}}}, {}, "differs"),
        ({"source_changes": {"studio": {"stored": "local_nfo", "candidate": "dmm"}}}, {}, "same"),
        (
            {"unmask_missing": {"title": [[1, "●"]]}},
            {"unmask_records": {"title": [{"start": 1, "masked": "●"}]}},
            "same",
        ),
        ({"unmask_missing": {"title": [[1, "●"]]}}, {"unmask_records": {"title": []}}, "differs"),
        ({"identity_marks": ["javbus"]}, {}, "differs"),
    ],
)
async def test_rows_without_changed_fields_are_settled_only_when_the_reason_is_gone(
    tmp_path: Path, extra: dict, now: dict, status: str
) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    try:
        cmp = store_api.Comparison(status="differs")
        row = store_api.result_row(
            run_id="r", metadata_id=1, number="AAA-001", variant="", status="differs", comparison=cmp
        )
        row["detail"] = store_api.pack_detail({}, extra=extra)
        await store_api.save_results(store, [row])
        metadata = Metadata(id=1, number="AAA-001", field_sources={"plot": "local_nfo"}, raw={"javbus": {"_stale": {}}})

        await settle_adopted(store, metadata, **now)

        [after] = await ao.current_rows(await store.connection(), store_api.RESULTS)
        assert (after["status"], after["changed_fields"]) == (status, "[]")
        assert after["note"].startswith("已采用") is (status == "same")
    finally:
        await store.close()


def test_result_row_keeps_what_settling_needs() -> None:
    cmp = store_api.Comparison(status="differs", identity_marks=["javbus"], unmask_missing={"title": [[1, "●"]]})
    row = store_api.result_row(run_id="r", metadata_id=1, number="A-1", variant="", status="differs", comparison=cmp)
    detail = store_api.unpack_detail(row["detail"])
    assert detail["identity_marks"] == ["javbus"] and detail["unmask_missing"] == {"title": [[1, "●"]]}
