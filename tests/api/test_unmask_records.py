"""/unmask-records: 列出当前还原记录与依据, 人工审定 (写第二层判定 + 排缓存重刮), 单站类别按来源统计."""

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.unmask import (
    FieldUnmask,
    SourceGrade,
    UnmaskSpan,
    UnmaskStatus,
    original_sha256,
)
from amane.aggregate.unmask_tags import TagRestore, TagRestoreItem
from amane.db.models import TaskType
from amane.enums import MetadataField, UnmaskDecisionAction

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

TITLE = "女子●生とJ●"


def _title() -> FieldUnmask:
    return FieldUnmask(
        field=MetadataField.TITLE,
        original=TITLE,
        restored=TITLE,
        spans=[
            UnmaskSpan(start=2, end=3, masked="●", context=TITLE, status=UnmaskStatus.REVIEW, options=["校", "高"]),
            UnmaskSpan(start=6, end=7, masked="●", context=TITLE, status=UnmaskStatus.REVIEW, options=["K", "C"]),
        ],
    )


def _tags() -> TagRestore:
    item = TagRestoreItem(
        status=UnmaskStatus.APPLIED,
        code="ne",
        tag="レイプ",
        grade=SourceGrade.ARCHIVE_SINGLE,
        sources={"javbus": "レイプ"},
        reason="只有一个收录站给了这个类别",
    )
    return TagRestore(original=["巨乳"], tags=["巨乳", "レイプ"], items=[item])


async def _seed(repo: Repository) -> tuple[int, dict[MetadataField, int]]:
    meta = await repo.upsert_metadata(
        "ABC-123",
        title=TITLE,
        tags=["巨乳", "レイプ"],
        raw={"dmm": {"title": TITLE, "_stale": {"reason": "x"}}, "javbus": {"tags": ["レイプ"]}},
        field_sources={"title": "dmm", "tags": "dmm"},
    )
    assert meta.id is not None
    await repo.record_unmask(meta.id, [_title()], tags=_tags())
    records = await repo.list_unmask_records(meta.id)
    return meta.id, {r.field: r.id for r in records if r.id is not None}


@pytest.mark.asyncio(loop_scope="function")
async def test_list_shows_spans_tags_and_pending_filter(client: AsyncClient, repo: Repository) -> None:
    metadata_id, _ = await _seed(repo)

    body = (await client.get("unmask-records", params={"metadata_id": metadata_id})).json()
    assert body["total"] == 2
    by_field = {item["field"]: item for item in body["items"]}
    assert by_field["title"]["number"] == "ABC-123"
    assert [s["options"] for s in by_field["title"]["spans"]] == [["校", "高"], ["K", "C"]]
    assert by_field["title"]["pending"] == 2
    assert by_field["tags"]["tag_items"][0]["grade"] == "archive_single"

    pending = (await client.get("unmask-records", params={"pending_only": True})).json()
    assert [item["field"] for item in pending["items"]] == ["title"]


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_writes_decisions_and_queues_cached_rescrape(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    metadata_id, ids = await _seed(repo)

    resp = await client.post(
        f"unmask-records/{ids[MetadataField.TITLE]}/resolve",
        json={
            "decisions": [
                {"start": 2, "masked": "●", "action": "fill", "fill": "校"},
                {"start": 6, "masked": "●", "action": "keep_masked", "note": "JK/JC 定不下"},
            ]
        },
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["written"] == 2
    assert [(d["start"], d["action"], d["fill"]) for d in body["item"]["decisions"]] == [
        (2, "fill", "校"),
        (6, "keep_masked", None),
    ]
    rows = await repo.list_unmask_decisions(metadata_id)
    assert {(r.original_sha256, r.source) for r in rows} == {(original_sha256(TITLE), "dmm")}
    assert all(r.source_payload_sha256 and len(r.source_payload_sha256) == 64 for r in rows)
    task = await repo.get_task(body["rescrape_task_id"])
    assert task is not None and task.type is TaskType.SCRAPE
    assert task.payload["number"] == "ABC-123"
    assert sorted(task.payload["use_cache"]) == ["metadata", "trans"]
    assert not task.payload.get("legacy_nfo")
    assert task.payload["no_organize"] is True

    # 再交一次相同判定: 不重写, 不再排重刮.
    again = (
        await client.post(
            f"unmask-records/{ids[MetadataField.TITLE]}/resolve",
            json={"decisions": [{"start": 2, "masked": "●", "action": "fill", "fill": "校"}]},
        )
    ).json()
    assert (again["written"], again["rescrape_task_id"]) == (0, None)

    # 撤销人工判定.
    undo = (
        await client.post(
            f"unmask-records/{ids[MetadataField.TITLE]}/resolve",
            json={"decisions": [{"start": 6, "masked": "●", "action": None}], "rescrape": False},
        )
    ).json()
    assert (undo["written"], undo["rescrape_task_id"]) == (1, None)
    assert [r.start for r in await repo.list_unmask_decisions(metadata_id)] == [2]


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_tag_skip_category(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    metadata_id, ids = await _seed(repo)
    resp = await client.post(
        f"unmask-records/{ids[MetadataField.TAGS]}/resolve",
        json={"decisions": [{"start": -1, "masked": "ne", "action": "skip_category"}], "rescrape": False},
    )
    assert resp.status_code == 200, resp.text
    [row] = await repo.list_unmask_decisions(metadata_id)
    assert (row.field, row.original_sha256, row.action) == (MetadataField.TAGS, "", UnmaskDecisionAction.SKIP_CATEGORY)


@pytest.mark.parametrize(
    ("field", "decision", "status"),
    [
        (MetadataField.TITLE, {"start": 3, "masked": "●", "action": "keep_masked"}, 422),  # 没有这一处
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "fill", "fill": "校校"}, 422),  # 字数不对
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "fill", "fill": "○"}, 422),  # 含打码字
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "skip_category"}, 422),
        (MetadataField.TAGS, {"start": -1, "masked": "ne", "action": "keep_masked"}, 422),
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "fill"}, 422),  # 没给字
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_rejects_mismatched_decisions(
    client: AsyncClient, repo: Repository, field: MetadataField, decision: dict, status: int
) -> None:
    metadata_id, ids = await _seed(repo)
    resp = await client.post(f"unmask-records/{ids[field]}/resolve", json={"decisions": [decision]})
    assert resp.status_code == status
    assert await repo.list_unmask_decisions(metadata_id) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_superseded_record_conflicts(client: AsyncClient, repo: Repository) -> None:
    metadata_id, ids = await _seed(repo)
    await repo.record_unmask(metadata_id, [])  # 重刮后这次没有打码: 旧记录被取代
    resp = await client.post(
        f"unmask-records/{ids[MetadataField.TITLE]}/resolve",
        json={"decisions": [{"start": 2, "masked": "●", "action": "keep_masked"}]},
    )
    assert resp.status_code == 409
    assert (
        await client.post(
            "unmask-records/999999/resolve", json={"decisions": [{"start": 0, "masked": "x", "action": None}]}
        )
    ).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_tag_sources_counts_single_archive_restores(client: AsyncClient, repo: Repository) -> None:
    await _seed(repo)
    body = (await client.get("unmask-records/tag-sources")).json()
    assert body["items"] == [{"source": "javbus", "titles": 1, "categories": 1, "excluded": False}]


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_rescrapes_legacy_import_with_its_file(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    """来自旧 NFO 兜底的片 (raw 里有 local_nfo 且有文件): 重刮绑定到文件, 不读旧 NFO (库里的快照照常用), 只重新合并文本字段."""
    metadata_id, ids = await _seed(repo)
    await repo.upsert_metadata("ABC-123", raw={"local_nfo": {"title": "旧标题"}}, merge_raw=True)
    library = await repo.create_library(name="lib", path="/lib")
    assert library.id is not None
    media = await repo.create_media_file(library_id=library.id, path="/lib/ABC-123.mp4", metadata_id=metadata_id)

    body = (
        await client.post(
            f"unmask-records/{ids[MetadataField.TITLE]}/resolve",
            json={"decisions": [{"start": 2, "masked": "●", "action": "fill", "fill": "校"}]},
        )
    ).json()

    task = await repo.get_task(body["rescrape_task_id"])
    assert task is not None
    assert (task.payload["media_file_id"], task.payload.get("legacy_nfo", False), task.payload["no_organize"]) == (
        media.id,
        False,
        True,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_groups_collect_the_same_masked_word_across_films_and_resolve_in_one_action(
    client: AsyncClient, repo: Repository
) -> None:
    """待审处按「打码字 + 候选写法」归组: 两部片里同样的「●」[校, 高] 一组, 一次填「校」两部都写人工判定."""
    first, _ = await _seed(repo)
    second = await repo.upsert_metadata(
        "ABC-124", title=TITLE, raw={"dmm": {"title": TITLE}}, field_sources={"title": "dmm"}
    )
    assert second.id is not None
    await repo.record_unmask(second.id, [_title()])

    groups = (await client.get("unmask-records/groups")).json()
    assert groups["total"] == 2  # [校, 高] 与 [K, C] 两个组
    school = next(g for g in groups["items"] if g["options"] == ["校", "高"])
    assert school["count"] == 2 and {f["number"] for f in school["films"]} == {"ABC-123", "ABC-124"}

    bad = await client.post("unmask-records/groups/resolve", json={"key": school["key"], "action": "fill", "fill": "X"})
    assert bad.status_code == 422
    done = (
        await client.post(
            "unmask-records/groups/resolve",
            json={"key": school["key"], "action": "fill", "fill": "校", "rescrape": False},
        )
    ).json()
    assert done == {"records": 2, "spans": 2, "failed": {}}
    for metadata_id in (first, second.id):
        decisions = await repo.list_unmask_decisions(metadata_id)
        assert [(d.masked, d.fill, d.action) for d in decisions] == [("●", "校", UnmaskDecisionAction.FILL)]
