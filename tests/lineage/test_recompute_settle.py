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
        ({"edition_reviews": ["title"]}, {}, "same"),
        ({"edition_reviews": ["title"]}, {"missing_edition_reviews": ["title"]}, "differs"),
        ({"source_changes": {"plot": {"stored": "local_nfo", "candidate": "dmm"}}}, {}, "differs"),
        ({"source_changes": {"studio": {"stored": "local_nfo", "candidate": "dmm"}}}, {}, "same"),
        (
            {"unmask_missing": {"title": [[1, "●"]]}},
            {"unmask_records": {"title": [{"start": 1, "masked": "●"}]}},
            "same",
        ),
        ({"unmask_missing": {"title": [[1, "●"]]}}, {"unmask_records": {"title": []}}, "differs"),
        (  # 采用后记成了待审: 结案
            {"unmask_missing": {"title": [[1, "●", "review"]]}},
            {"unmask_records": {"title": [{"start": 1, "masked": "●", "status": "review"}]}},
            "same",
        ),
        (
            {"unmask_missing": {"title": [[1, "●", "review"]]}},
            {"unmask_records": {"title": [{"start": 1, "masked": "●", "status": "kept"}]}},
            "differs",
        ),
        ({"identity_marks": ["javbus"]}, {}, "differs"),  # 该打的标记没写进库
        ({"identity_marks": ["javbus"]}, {"mark": {"state": "excluded"}}, "differs"),  # 换新标记的没写进去
        ({"identity_marks": ["javbus"], "identity_marks_cleared": ["javbus"]}, {}, "same"),  # 放行: 本就该没有标记
        (
            {"identity_marks": ["javbus"], "identity_marks_cleared": ["javbus"]},
            {"mark": {"state": "excluded"}},  # 旧格式标记还在
            "differs",
        ),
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
        snapshot: dict = {"_stale": {}}
        if mark := now.get("mark"):
            snapshot["_identity"] = mark
        metadata = Metadata(id=1, number="AAA-001", field_sources={"plot": "local_nfo"}, raw={"javbus": snapshot})

        await settle_adopted(store, metadata, **{k: v for k, v in now.items() if k != "mark"})

        [after] = await ao.current_rows(await store.connection(), store_api.RESULTS)
        assert (after["status"], after["changed_fields"]) == (status, "[]")
        assert after["note"].startswith("已采用") is (status == "same")
    finally:
        await store.close()


def test_result_row_keeps_what_settling_needs() -> None:
    cmp = store_api.Comparison(
        status="differs",
        identity_marks=["javbus"],
        identity_marks_cleared=["javbus"],
        unmask_missing={"title": [[1, "●"]]},
    )
    row = store_api.result_row(run_id="r", metadata_id=1, number="A-1", variant="", status="differs", comparison=cmp)
    detail = store_api.unpack_detail(row["detail"])
    assert detail["identity_marks"] == ["javbus"] and detail["unmask_missing"] == {"title": [[1, "●"]]}
    assert detail["identity_marks_cleared"] == ["javbus"]


async def _one_row(store: LineageStore, cmp: store_api.Comparison) -> None:
    row = store_api.result_row(
        run_id="r", metadata_id=1, number="AAA-001", variant="", status="differs", comparison=cmp
    )
    await store_api.save_results(store, [row])


async def _after(store: LineageStore) -> dict:
    [row] = await ao.current_rows(await store.connection(), store_api.RESULTS)
    return dict(row)


@pytest.mark.asyncio
async def test_an_image_still_in_use_waits_for_the_redo(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    try:
        cmp = store_api.Comparison(
            status="differs",
            changed=["poster_urls", "extrafanart_urls"],
            detail={
                "poster_urls": {"stored": "http://a/p", "candidate": "http://b/p"},
                "extrafanart_urls": {"stored": "http://a/e", "candidate": "http://b/e"},
            },
        )
        await _one_row(store, cmp)
        old = Metadata(id=1, number="AAA-001", poster_urls=["http://a/p"], extrafanart_urls={"javbus": ["http://a/e"]})

        before = await _after(store)
        await settle_adopted(store, old, images_redone=True)  # 还没采用过: 重做图片不替它下结论
        assert await _after(store) == before

        await settle_adopted(store, old)
        row = await _after(store)
        assert (row["status"], row["changed_fields"]) == ("differs", '["poster_urls", "extrafanart_urls"]')
        assert "等重做图片" in row["note"]

        await settle_adopted(store, old, images_redone=True)
        row = await _after(store)
        assert (row["status"], row["changed_fields"]) == ("same", "[]")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_an_image_already_replaced_is_settled(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    try:
        cmp = store_api.Comparison(
            status="differs",
            changed=["thumb_urls"],
            detail={"thumb_urls": {"stored": "http://a/t", "candidate": "http://b/t"}},
        )
        await _one_row(store, cmp)
        await settle_adopted(store, Metadata(id=1, number="AAA-001", thumb_urls=["http://b/t"]))
        assert (await _after(store))["status"] == "same"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_an_old_row_without_any_reason_is_left_alone(tmp_path: Path) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    try:
        await _one_row(store, store_api.Comparison(status="differs"))
        before = await _after(store)
        await settle_adopted(store, Metadata(id=1, number="AAA-001"))
        assert await _after(store) == before
    finally:
        await store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queued", "status"),
    [
        (set(), "same"),  # 重做过、比完保留原图: 这次采用没再排
        ({"thumb_urls"}, "differs"),
        (None, "differs"),  # 这次没核对图片
    ],
)
async def test_settle_waits_only_for_queued_image_redo(tmp_path: Path, queued: set[str] | None, status: str) -> None:
    store = LineageStore(tmp_path / "lineage.db")
    cover = "https://example.com/a.jpg"
    try:
        detail = {"thumb_urls": {"stored": cover, "candidate": "https://example.com/b.jpg"}}
        cmp = store_api.Comparison(status="differs", changed=["thumb_urls"], detail=detail)
        row = store_api.result_row(
            run_id="r", metadata_id=1, number="AAA-001", variant="", status="differs", comparison=cmp
        )
        await store_api.save_results(store, [row])

        await settle_adopted(store, Metadata(id=1, number="AAA-001", thumb_urls=[cover]), images_queued=queued)

        (saved,) = await ao.current_rows(await store.connection(), store_api.RESULTS)
        assert saved["status"] == status
        assert ("等重做图片" in saved["note"]) is (status == "differs")
    finally:
        await store.close()
