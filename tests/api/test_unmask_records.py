"""/unmask-records: 列出当前还原记录与依据, 人工审定 (写第二层判定 + 排缓存重刮), 单站类别按来源统计."""

from typing import TYPE_CHECKING

import pytest

from amane.aggregate.unmask import (
    FieldUnmask,
    SourceGrade,
    UnmaskMethod,
    UnmaskSpan,
    UnmaskStatus,
    original_sha256,
)
from amane.aggregate.unmask_tags import TagRestore, TagRestoreItem
from amane.api.routes import unmask_records as unmask_route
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

    # (fork) 主模型没作答 (minor 类) 的待审单独筛
    assert (await client.get("unmask-records", params={"unanswered": True})).json()["total"] == 0
    marked = _title()
    marked.spans[0] = marked.spans[0].model_copy(update={"model_unanswered": True})
    await repo.record_unmask(metadata_id, [marked], tags=_tags())
    only = (await client.get("unmask-records", params={"unanswered": True})).json()
    assert [item["field"] for item in only["items"]] == ["title"] and only["total"] == 1
    assert only["items"][0]["spans"][0]["model_unanswered"] is True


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


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_tag_apply_category(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    metadata_id, ids = await _seed(repo)
    resp = await client.post(
        f"unmask-records/{ids[MetadataField.TAGS]}/resolve",
        json={"decisions": [{"start": -1, "masked": "ne", "action": "apply_category"}], "rescrape": False},
    )
    assert resp.status_code == 200, resp.text
    [row] = await repo.list_unmask_decisions(metadata_id)
    assert (row.field, row.action) == (MetadataField.TAGS, UnmaskDecisionAction.APPLY_CATEGORY)


@pytest.mark.parametrize(
    ("field", "decision", "status"),
    [
        (MetadataField.TITLE, {"start": 3, "masked": "●", "action": "keep_masked"}, 422),  # 没有这一处
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "fill", "fill": "校校"}, 422),  # 字数不对
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "fill", "fill": "○"}, 422),  # 含打码字
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "skip_category"}, 422),
        (MetadataField.TITLE, {"start": 2, "masked": "●", "action": "apply_category"}, 422),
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
            json={
                "key": school["key"],
                "action": "fill",
                "fill": "校",
                "rescrape": False,
                "spans": [span for film in school["films"] for span in film["spans"]],
            },
        )
    ).json()
    assert done == {"records": 2, "spans": 2, "failed": {}, "skipped": 0}
    for metadata_id in (first, second.id):
        decisions = await repo.list_unmask_decisions(metadata_id)
        assert [(d.masked, d.fill, d.action) for d in decisions] == [("●", "校", UnmaskDecisionAction.FILL)]

    # (Q592) 整组定完: 默认不列, 「显示已定的组」里还在, 那一块可以整块撤销.
    listed = (await client.get("unmask-records/groups")).json()["items"]
    assert school["key"] not in {g["key"] for g in listed}
    everything = (await client.get("unmask-records/groups", params={"include_decided": True})).json()["items"]
    done_group = next(g for g in everything if g["key"] == school["key"])
    assert {f["state"] for f in done_group["films"]} == {"film_manual"}
    undo = await client.post(
        "unmask-records/groups/resolve",
        json={
            "key": school["key"],
            "action": None,
            "scope": "state",
            "state": "film_manual",
            "rescrape": False,
            "spans": [span for film in done_group["films"] for span in film["spans"]],
        },
    )
    assert undo.json()["spans"] == 2, undo.text
    again = (await client.get("unmask-records/groups")).json()["items"]
    assert next(g for g in again if g["key"] == school["key"])["pending"] == 2


def _word_title(state: UnmaskStatus = UnmaskStatus.REVIEW, **detail: object) -> FieldUnmask:
    """「女子●生」: 几个整词都能填, 带全库同一打码的键 (女子校生/女子高生)."""
    span = UnmaskSpan.model_validate(
        {
            "start": 2,
            "end": 3,
            "masked": "●",
            "context": TITLE,
            "status": state,
            "options": ["校", "高"],
            "words": ["女子校生", "女子高生"],
        }
        | detail
    )
    return FieldUnmask(field=MetadataField.TITLE, original=TITLE, restored=TITLE, spans=[span])


async def _word_films(repo: Repository) -> dict[str, int]:
    """四部片: 待审、大模型按整词定的、全库人工判定定的、这部单独定的."""
    films = {
        "WRD-001": _word_title(),
        "WRD-002": _word_title(UnmaskStatus.APPLIED, fill="高", method="llm", by_word=True),
        "WRD-003": _word_title(UnmaskStatus.APPLIED, fill="校", method="manual", by_word=True),
        "WRD-004": _word_title(UnmaskStatus.KEPT, method="manual"),
    }
    ids: dict[str, int] = {}
    for number, record in films.items():
        meta = await repo.upsert_metadata(
            number, title=TITLE, raw={"dmm": {"title": TITLE}}, field_sources={"title": "dmm"}
        )
        assert meta.id is not None
        await repo.record_unmask(meta.id, [record])
        ids[number] = meta.id
    return ids


@pytest.mark.asyncio(loop_scope="function")
async def test_word_group_lists_every_film_with_how_it_was_decided(client: AsyncClient, repo: Repository) -> None:
    """有整词的处按候选整词归一组 (不论现在怎么定的), 每部片带现在的状态; 全部定下的组默认不列, include_decided 才列."""
    await _word_films(repo)
    body = (await client.get("unmask-records/groups")).json()
    [group] = body["items"]
    assert group["key"] == "word:女子校生/女子高生"
    assert (group["words"], group["options"], group["count"], group["pending"]) == (
        ["女子校生", "女子高生"],
        ["校", "高"],
        4,
        1,
    )
    assert [(f["number"], f["state"], f["fill"]) for f in group["films"]] == [
        ("WRD-001", "pending", None),
        ("WRD-002", "llm", "高"),
        ("WRD-003", "word_manual", "校"),
        ("WRD-004", "film_manual", None),
    ]
    assert {(f["title"], f["count"]) for f in group["films"]} == {(TITLE, 1)}
    assert group["word_decision"] is None

    decided = await repo.upsert_metadata("WRD-001", title=TITLE)
    assert decided.id is not None
    await repo.record_unmask(decided.id, [_word_title(UnmaskStatus.APPLIED, fill="高", method="llm", by_word=True)])
    assert (await client.get("unmask-records/groups")).json()["items"] == []
    [again] = (await client.get("unmask-records/groups", params={"include_decided": True})).json()["items"]
    assert again["pending"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_word_group_splits_a_film_by_how_each_spot_was_decided(client: AsyncClient, repo: Repository) -> None:
    """(fork) 同一部片里一处待审、两处大模型已定: 分两条, 各带处数, 合起来等于组的处数."""
    await _word_films(repo)
    meta = await repo.upsert_metadata("WRD-005", title=TITLE)
    assert meta.id is not None
    decided = _word_title(UnmaskStatus.APPLIED, fill="高", method="llm", by_word=True)
    waiting = _word_title()
    await repo.record_unmask(meta.id, [decided.model_copy(update={"spans": [*waiting.spans, *decided.spans * 2]})])

    [group] = (await client.get("unmask-records/groups")).json()["items"]
    assert (group["count"], group["pending"]) == (7, 2)
    assert [(f["state"], f["fill"], f["count"]) for f in group["films"] if f["number"] == "WRD-005"] == [
        ("pending", None, 1),
        ("llm", "高", 2),
    ]
    assert sum(f["count"] for f in group["films"]) == group["count"]


async def _listed_spans(client: AsyncClient, state: str | None = None) -> list[dict[str, int]]:
    """(fork) 清单里现在列出的处 (可只取某一块), 整组判定时带回."""
    groups = (await client.get("unmask-records/groups", params={"include_decided": True})).json()["items"]
    return [
        span
        for group in groups
        for film in group["films"]
        if state is None or (film["state"] or "pending") == state
        for span in film["spans"]
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_group_resolve_leaves_spots_that_appeared_after_listing(client: AsyncClient, repo: Repository) -> None:
    """(fork) 清单打开之后新进的同组影片, 整块处理不带上它."""
    ids = await _word_films(repo)
    seen = await _listed_spans(client, "pending")
    late = await repo.upsert_metadata(
        "WRD-009", title=TITLE, raw={"dmm": {"title": TITLE}}, field_sources={"title": "dmm"}
    )
    assert late.id is not None
    await repo.record_unmask(late.id, [_word_title()])
    body = {
        "key": "word:女子校生/女子高生",
        "action": "fill",
        "fill": "校",
        "scope": "state",
        "state": "pending",
        "rescrape": False,
    }
    assert (await client.post("unmask-records/groups/resolve", json=body)).status_code == 422
    done = (await client.post("unmask-records/groups/resolve", json=body | {"spans": seen})).json()
    assert (done["records"], done["skipped"]) == (1, 0)
    assert await repo.list_unmask_decisions(late.id) == []
    assert await repo.list_unmask_decisions(ids["WRD-001"]) != []


@pytest.mark.asyncio(loop_scope="function")
async def test_group_resolve_refuses_a_list_that_changed(client: AsyncClient, repo: Repository) -> None:
    """(G05b-14) 看到的几处里有一处已经不是那一块了: 回 409, 一处也不处理."""
    await _word_films(repo)
    other = await repo.upsert_metadata(
        "WRD-009", title=TITLE, raw={"dmm": {"title": TITLE}}, field_sources={"title": "dmm"}
    )
    assert other.id is not None
    await repo.record_unmask(other.id, [_word_title()])
    seen = await _listed_spans(client, "pending")
    assert len(seen) == 2
    body = {
        "key": "word:女子校生/女子高生",
        "action": "fill",
        "fill": "校",
        "scope": "state",
        "state": "pending",
        "rescrape": False,
    }
    assert (await client.post("unmask-records/groups/resolve", json=body | {"spans": seen[:1]})).status_code == 200
    decided_before = await repo.list_unmask_decisions(other.id)
    stale = await client.post("unmask-records/groups/resolve", json=body | {"spans": seen})
    assert stale.status_code == 409
    assert await repo.list_unmask_decisions(other.id) == decided_before


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    ("state", "number"),
    [("pending", "WRD-001"), ("llm", "WRD-002"), ("word_manual", "WRD-003"), ("film_manual", "WRD-004")],
)
async def test_word_group_scope_state_only_touches_that_block(
    client: AsyncClient, repo: Repository, state: str, number: str
) -> None:
    """(fork) 只改某一块: 只给现在这样定的处写单部判定, 别的块与全库判定不动."""
    ids = await _word_films(repo)
    body = {"key": "word:女子校生/女子高生", "action": "fill", "fill": "校", "scope": "state", "state": state}
    sent = body | {"rescrape": False, "spans": await _listed_spans(client, state)}
    done = (await client.post("unmask-records/groups/resolve", json=sent)).json()
    assert done == {"records": 1, "spans": 1, "failed": {}, "skipped": 0}
    decided = {n: [(d.action, d.fill) for d in await repo.list_unmask_decisions(i)] for n, i in ids.items()}
    assert decided == {n: [(UnmaskDecisionAction.FILL, "校")] if n == number else [] for n in ids}
    # 还没重刮完就归到「单独定过」, 整组再定也不会改它
    [group] = (await client.get("unmask-records/groups", params={"include_decided": True})).json()["items"]
    assert next((f["state"], f["fill"]) for f in group["films"] if f["number"] == number) == ("film_manual", "校")
    assert await repo.list_unmask_word_decisions() == {}


@pytest.mark.asyncio(loop_scope="function")
async def test_word_group_scope_state_leaves_other_spots_of_the_same_film(
    client: AsyncClient, repo: Repository
) -> None:
    """(fork) 同一部片里一处待审、一处大模型已定: 只改待审的那处; 单独定过的那块可以整块撤销."""
    waiting = _word_title().spans[0]
    text = TITLE + TITLE
    by_llm = waiting.model_copy(
        update={
            "start": 2 + len(TITLE),
            "end": 3 + len(TITLE),
            "status": UnmaskStatus.APPLIED,
            "fill": "高",
            "method": UnmaskMethod.LLM,
        }
    )
    meta = await repo.upsert_metadata(
        "WRD-006", title=text, raw={"dmm": {"title": text}}, field_sources={"title": "dmm"}
    )
    assert meta.id is not None
    record = FieldUnmask(field=MetadataField.TITLE, original=text, restored=text, spans=[waiting, by_llm])
    await repo.record_unmask(meta.id, [record])
    body = {"key": "word:女子校生/女子高生", "scope": "state", "rescrape": False}
    pending = await _listed_spans(client, "pending")
    done = await client.post(
        "unmask-records/groups/resolve",
        json=body | {"action": "fill", "fill": "校", "state": "pending", "spans": pending},
    )
    assert done.json() == {"records": 1, "spans": 1, "failed": {}, "skipped": 0}
    assert [(d.start, d.fill) for d in await repo.list_unmask_decisions(meta.id)] == [(2, "校")]

    # 按判定重新生成以后, 那一处归到「单独定过」
    manual = waiting.model_copy(update={"status": UnmaskStatus.APPLIED, "fill": "校", "method": UnmaskMethod.MANUAL})
    await repo.record_unmask(meta.id, [record.model_copy(update={"spans": [manual, by_llm]})])
    manual_spans = await _listed_spans(client, "film_manual")
    revoked = await client.post(
        "unmask-records/groups/resolve", json=body | {"action": None, "state": "film_manual", "spans": manual_spans}
    )
    assert revoked.json() == {"records": 1, "spans": 1, "failed": {}, "skipped": 0}
    assert await repo.list_unmask_decisions(meta.id) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_word_group_scopes_all_and_chosen_films(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    """「这一组全部」写全库判定并给没单独定过的片排重刮; 「勾选的几部」只写那几部的单部判定; 全部撤销回到自动判定."""
    ids = await _word_films(repo)
    key = "word:女子校生/女子高生"

    done = (
        await client.post("unmask-records/groups/resolve", json={"key": key, "action": "fill", "fill": "高"})
    ).json()
    assert done == {"records": 3, "spans": 3, "failed": {}, "skipped": 0}  # WRD-004 单独定过, 不排
    assert {k: (d.action, d.word) for k, d in (await repo.list_unmask_word_decisions()).items()} == {
        "女子校生/女子高生": (UnmaskDecisionAction.FILL, "女子高生")
    }
    scrapes = {t.payload["number"] for t in await repo.list_tasks(task_types=[TaskType.SCRAPE])}
    assert scrapes == {"WRD-001", "WRD-002", "WRD-003"}
    for metadata_id in ids.values():
        assert await repo.list_unmask_decisions(metadata_id) == []  # 全库判定不写单部判定
    # (fork) 还没重刮完也按刚定的显示: 不再算待审, 单独定过的仍是单独定
    assert (await client.get("unmask-records/groups")).json()["items"] == []
    [group] = (await client.get("unmask-records/groups", params={"include_decided": True})).json()["items"]
    assert group["word_decision"] == {"action": "fill", "word": "女子高生"}
    assert [(f["state"], f["fill"]) for f in group["films"]] == [*[("word_manual", "高")] * 3, ("film_manual", None)]

    same = (
        await client.post("unmask-records/groups/resolve", json={"key": key, "action": "fill", "fill": "高"})
    ).json()
    assert same["records"] == 0  # 与当前判定相同: 不重写、不重排

    chosen = (
        await client.post(
            "unmask-records/groups/resolve",
            json={
                "key": key,
                "action": "keep_masked",
                "scope": "films",
                "metadata_ids": [ids["WRD-002"]],
                "spans": await _listed_spans(client),
                "rescrape": False,
            },
        )
    ).json()
    assert (chosen["records"], chosen["spans"], chosen["failed"]) == (1, 1, {})
    assert [(d.action, d.fill) for d in await repo.list_unmask_decisions(ids["WRD-002"])] == [
        (UnmaskDecisionAction.KEEP_MASKED, None)
    ]
    assert await repo.list_unmask_decisions(ids["WRD-001"]) == []

    revoked = (
        await client.post("unmask-records/groups/resolve", json={"key": key, "action": None, "rescrape": False})
    ).json()
    assert revoked["records"] == 2  # WRD-002 刚单独定过, 不受影响
    assert await repo.list_unmask_word_decisions() == {}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"key": "word:女子校生/女子高生", "action": "fill", "fill": "X"}, 422),  # 不是候选写法
        ({"key": "word:女子校生/女子高生", "action": "skip_category"}, 422),  # 「这类不补」只用于标签
        ({"key": "word:女子校生/女子高生", "action": "apply_category"}, 422),  # 「补上这类」也只用于标签
        ({"key": "word:女子校生/女子高生", "action": "fill", "fill": "高", "scope": "films"}, 422),  # 没给影片
        (
            {"key": "word:女子校生/女子高生", "action": "fill", "fill": "高", "scope": "films", "metadata_ids": [999]},
            422,
        ),
        ({"key": "word:別/無", "action": "fill", "fill": "高"}, 404),  # 没有这一组
        ({"key": "●|校/高", "action": None}, 404),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_word_group_rejects_bad_requests(
    client: AsyncClient, repo: Repository, body: dict[str, object], status: int
) -> None:
    await _word_films(repo)
    assert (await client.post("unmask-records/groups/resolve", json=body)).status_code == status


@pytest.mark.asyncio(loop_scope="function")
async def test_groups_over_one_page_keep_order_and_content(client: AsyncClient, repo: Repository) -> None:
    """(fork) 一次读全: 超过 200 条时与原来按页读的顺序 (条目、字段) 和内容一致."""
    ids: list[int] = []
    for i in range(205):
        meta = await repo.upsert_metadata(f"ABC-{300 - i:03d}", title=TITLE)
        assert meta.id is not None
        ids.append(meta.id)
        await repo.record_unmask(meta.id, [_title()], tags=_tags() if i % 50 == 0 else None)

    paged = []
    for offset in (0, 200):
        page, total = await repo.page_unmask_records(offset=offset, limit=200)
        paged.extend(page)
    assert total == len(paged) == 210
    for tags in (False, True):
        rows = await repo.list_unmask_span_rows(tags=tags)
        assert [(r.record_id, r.metadata_id, r.number, r.spans) for r in rows] == [
            (p.record.id, p.record.metadata_id, p.number, p.record.spans)
            for p in paged
            if (p.record.field is MetadataField.TAGS) is tags
        ]

    body = (await client.get("unmask-records/groups")).json()
    assert [(g["masked"], g["count"], g["pending"]) for g in body["items"]] == [("●", 205, 205)] * 2
    for group in body["items"]:
        assert [f["number"] for f in group["films"]] == sorted(f"ABC-{300 - i:03d}" for i in range(205))
        assert {f["metadata_id"] for f in group["films"]} == set(ids)
    sources = (await client.get("unmask-records/tag-sources")).json()
    assert [(s["source"], s["titles"], s["categories"]) for s in sources["items"]] == [("javbus", 5, 5)]


@pytest.mark.asyncio(loop_scope="function")
async def test_rescrape_picks_the_copy_with_a_duration(seed_library: Repository, stop_worker: None):
    """(fork) 选文件同按条目重刮: 第一份读不到时长时用读得到的那份."""
    meta = await seed_library.upsert_metadata(number="ABC-001")
    await seed_library.create_media_file(library_id=1, path="/v/a.mp4", metadata_id=meta.id)
    timed = await seed_library.create_media_file(library_id=1, path="/v/b.mp4", metadata_id=meta.id, duration=3600)
    payload = await unmask_route._payload(seed_library, meta)
    assert payload.media_file_id == timed.id


@pytest.mark.asyncio(loop_scope="function")
async def test_group_films_list_the_scoring_model_per_spot(client: AsyncClient, repo: Repository) -> None:
    """(fork) 归组里每处打分带型号, 与 ``scores`` 一一对应; 旧记录没记的为空, 没打分的处两边都不列."""
    records = {
        "WRD-001": _word_title(scores={"校": 0.6, "高": 0.3}, model="claude-opus-5-5"),
        "WRD-002": _word_title(scores={"校": 0.6, "高": 0.3}),
        "WRD-003": _word_title(),
    }
    for number, record in records.items():
        meta = await repo.upsert_metadata(number, title=TITLE)
        assert meta.id is not None
        await repo.record_unmask(meta.id, [record])
    [group] = (await client.get("unmask-records/groups")).json()["items"]
    assert [(f["number"], len(f["scores"]), f["score_models"]) for f in group["films"]] == [
        ("WRD-001", 1, ["claude-opus-5-5"]),
        ("WRD-002", 1, [""]),
        ("WRD-003", 0, []),
    ]
