"""弃置相关接口: 设置校验、入队前的拒绝、预设原因并入、压缩包状态、撤销、列表筛选."""

from __future__ import annotations

import asyncio
import shutil
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func
from sqlmodel import select

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.models import MediaFileStatus, TaskGroup, TaskStatus, TaskType
from amane.db.models import Metadata as MetadataRow
from amane.handlers import DiscardPayload, DiscardRestorePayload
from amane.media.discard_internal import RestoreOutcome
from tests.helpers import LOAD_TOLERANT_TIMEOUT, await_for

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.models import Metadata
    from amane.db.repository import Repository


async def _movie(repo: Repository, tmp_path: Path, *, number: str = "ABC-123") -> tuple[Metadata, Path]:
    lib_root = tmp_path / "lib"
    folder = lib_root / number
    folder.mkdir(parents=True, exist_ok=True)
    library = await repo.get_library(1) or await repo.create_library(name="t", path=str(lib_root))
    assert library.id is not None
    meta = await repo.upsert_metadata(number=number, title=number)
    assert meta.id is not None
    video = folder / f"{number}.mp4"
    video.write_bytes(b"x" * 10)
    await repo.create_media_file(
        library.id, path=str(video), number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta.id
    )
    return meta, video


async def _configure(client: AsyncClient, rar: str, root: Path) -> None:
    root.mkdir(exist_ok=True)
    response = await client.patch("config", json={"discard": {"rar_path": rar, "archive_root": str(root)}})
    assert response.status_code == 200, response.text


@pytest.mark.asyncio(loop_scope="function")
async def test_config_archive_root_validation(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    lib_root = tmp_path / "lib"
    lib_root.mkdir()
    await repo.create_library(name="t", path=str(lib_root))
    inside = lib_root / "up"
    inside.mkdir()
    parent_of_library = tmp_path
    cases = [str(inside), str(lib_root), str(parent_of_library), "relative/dir"]

    for value in cases:
        response = await client.patch("config", json={"discard": {"archive_root": value}})
        assert response.status_code == 422, value

    ok = tmp_path / "upload"
    ok.mkdir()
    assert (await client.patch("config", json={"discard": {"archive_root": str(ok)}})).status_code == 200
    assert (await client.patch("config", json={"discard": {"archive_root": ""}})).status_code == 200


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_rejected_before_queueing(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    meta, _ = await _movie(repo, tmp_path)
    empty = await repo.upsert_metadata(number="NONE-001")

    # 未知字段 422, 且先于 404 / 409 判定 (写错字段名不被悄悄忽略).
    assert (await client.post(f"metadata/{meta.id}/discard", json={"reason": ["x"]})).status_code == 422
    assert (await client.post(f"metadata/{meta.id}/discard/restore", json={"clearonly": True})).status_code == 422
    assert (await client.post("metadata/999/discard", json={})).status_code == 404
    assert (await client.post(f"metadata/{empty.id}/discard", json={})).status_code == 409
    unset = await client.post(f"metadata/{meta.id}/discard", json={})
    assert unset.status_code == 409  # 没设等待上传文件夹

    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    assert (await client.post(f"metadata/{meta.id}/discard", json={})).status_code == 409  # 找不到 rar

    tasks = await repo.list_tasks(task_types=(TaskType.DISCARD,), limit=10)
    assert tasks == []


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_queues_once_and_merges_new_reasons(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    meta, _ = await _movie(repo, tmp_path)
    await _configure(client, fake_rar, tmp_path / "upload")
    presets = (await client.get("config")).json()["discard"]["preset_reasons"]
    assert presets

    response = await client.post(
        f"metadata/{meta.id}/discard", json={"reasons": [presets[0], "我自己的原因"], "comment": "评价"}
    )

    assert response.status_code == 202, response.text
    task = await repo.get_task(response.json()["task_id"])
    assert task is not None and task.type == TaskType.DISCARD
    assert task.payload == {"metadata_id": meta.id, "reasons": [presets[0], "我自己的原因"], "comment": "评价"}
    after = (await client.get("config")).json()["discard"]["preset_reasons"]
    assert after == [*presets, "我自己的原因"]
    # 同一部影片已有任务时不再入队, 也不再动预设
    again = await client.post(f"metadata/{meta.id}/discard", json={"reasons": ["另一个原因"]})
    assert again.status_code == 409
    assert (await client.get("config")).json()["discard"]["preset_reasons"] == after


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_task_types_not_in_generic_submit(client: AsyncClient) -> None:
    for kind in ("discard", "discard_restore"):
        response = await client.post("tasks", json={"task_type": kind, "payload": {"metadata_id": 1}})
        assert response.status_code == 422, (kind, response.text)


async def _mark_discarded(repo: Repository, meta: Metadata, video: Path, archive: Path) -> None:
    assert meta.id is not None
    record = DiscardRecord(
        reasons=["x"],
        comment="c",
        archives=[
            DiscardedArchive(
                library_id=1, archive_path=str(archive), video=DiscardedMember(path=str(video), size=10), subtitles=[]
            )
        ],
    )
    await repo.apply_metadata_discard(meta.id, record, [])


@pytest.mark.asyncio(loop_scope="function")
async def test_archives_status_and_restore_rules(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    meta, video = await _movie(repo, tmp_path)
    archive = tmp_path / "upload" / "ABC-123.rar"
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")

    assert (await client.get(f"metadata/{meta.id}/discard/archives")).status_code == 409  # 还没弃置
    assert (await client.post(f"metadata/{meta.id}/discard/restore", json={})).status_code == 409
    assert (await client.get("metadata/999/discard/archives")).status_code == 404

    await _mark_discarded(repo, meta, video, archive)
    status = await client.get(f"metadata/{meta.id}/discard/archives")
    assert status.status_code == 200
    packs = [{k: v for k, v in a.items() if not k.endswith("_pack")} for a in status.json()["archives"]]
    assert [a["video_pack"]["encrypted"] for a in status.json()["archives"]] == [False] * len(packs)
    assert packs == [
        {"archive_path": str(archive), "video_path": str(video), "exists": False, "state": "missing", "cause": None}
    ]

    missing = await client.post(f"metadata/{meta.id}/discard/restore", json={})
    assert missing.status_code == 409  # rar 缺失, 须带 clear_only

    cleared = await client.post(f"metadata/{meta.id}/discard/restore", json={"clear_only": True})
    assert cleared.status_code == 202
    task = await repo.get_task(cleared.json()["task_id"])
    assert task is not None and task.type == TaskType.DISCARD_RESTORE
    assert task.payload == {"metadata_id": meta.id, "clear_only": True}
    assert (await client.post(f"metadata/{meta.id}/discard/restore", json={"clear_only": True})).status_code == 409

    archive.parent.mkdir(exist_ok=True)
    archive.write_bytes(b"rar")
    exists = (await client.get(f"metadata/{meta.id}/discard/archives")).json()["archives"][0]["exists"]
    assert exists is True


@pytest.mark.asyncio(loop_scope="function")
async def test_list_filter_and_detail_show_discard(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    meta, video = await _movie(repo, tmp_path)
    await _movie(repo, tmp_path, number="KEEP-001")
    await _mark_discarded(repo, meta, video, tmp_path / "upload" / "ABC-123.rar")

    only = await client.get("metadata", params={"discarded": "true"})
    rest = await client.get("metadata", params={"discarded": "false"})
    everything = await client.get("metadata")

    assert [item["number"] for item in only.json()["items"]] == ["ABC-123"]
    assert [item["number"] for item in rest.json()["items"]] == ["KEEP-001"]
    # (fork) 弃置片的数据单独成一类: 不带 discarded 参数的默认列表不含弃置片, 只有 discarded=true 才看得到
    assert [item["number"] for item in everything.json()["items"]] == ["KEEP-001"]
    assert everything.json()["total"] == 1
    item = only.json()["items"][0]
    assert item["discarded_at"] is not None
    detail = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
    assert detail["discard"]["reasons"] == ["x"] and detail["discard"]["comment"] == "c"
    assert (await client.get("metadata", params={"discarded": "maybe"})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_list_discarded_filter_combines_with_search_and_paging(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    numbers = ["ABC-001", "ABC-002", "ABC-003", "XYZ-001", "XYZ-002"]
    for number in numbers:
        meta, video = await _movie(repo, tmp_path, number=number)
        if number in {"ABC-002", "XYZ-002"}:
            await _mark_discarded(repo, meta, video, tmp_path / "upload" / f"{number}.rar")

    async def numbers_of(**params: str | int) -> tuple[list[str], int]:
        response = await client.get("metadata", params={"sort_by": "number", "order": "asc", **params})
        assert response.status_code == 200, response.text
        body = response.json()
        return [item["number"] for item in body["items"]], body["total"]

    # (fork) 默认 (不带 discarded) 同 discarded=false: 弃置片的数据单独成一类
    assert await numbers_of() == (["ABC-001", "ABC-003", "XYZ-001"], 3)
    assert await numbers_of(discarded="true") == (["ABC-002", "XYZ-002"], 2)
    assert await numbers_of(discarded="false") == (["ABC-001", "ABC-003", "XYZ-001"], 3)
    assert await numbers_of(include_discarded="true") == (sorted(numbers), 5)  # (fork, Q589) 都显示
    # 与搜索组合
    assert await numbers_of(search="ABC") == (["ABC-001", "ABC-002", "ABC-003"], 3)  # (fork) 搜索时弃置片可搜到
    assert await numbers_of(search="ABC", discarded="true") == (["ABC-002"], 1)
    assert await numbers_of(search="ABC", discarded="false") == (["ABC-001", "ABC-003"], 2)
    # 与其它筛选组合
    assert await numbers_of(discarded="false", has_files="true") == (["ABC-001", "ABC-003", "XYZ-001"], 3)
    assert await numbers_of(discarded="true", has_files="false") == ([], 0)
    # 分页: total 是筛选后的总数, 与本页条数无关
    assert await numbers_of(discarded="false", limit=2, offset=0) == (["ABC-001", "ABC-003"], 3)
    assert await numbers_of(discarded="false", limit=2, offset=2) == (["XYZ-001"], 3)
    assert await numbers_of(search="ABC", discarded="false", limit=1, offset=1) == (["ABC-003"], 2)


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_discard_all_submitted_in_one_group(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    first, _ = await _movie(repo, tmp_path, number="AAA-001")
    second, _ = await _movie(repo, tmp_path, number="BBB-002")
    await _configure(client, fake_rar, tmp_path / "upload")
    presets = (await client.get("config")).json()["discard"]["preset_reasons"]

    response = await client.post(
        "metadata/discard/batch",
        json={
            "items": [
                {"metadata_id": first.id, "reasons": [presets[0], "新原因"], "comment": "甲"},
                {"metadata_id": second.id, "reasons": ["新原因", "另一个"], "comment": ""},
            ]
        },
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["submitted"] == 2 and body["skipped"] == [] and len(body["task_ids"]) == 2
    tasks = [await repo.get_task(task_id) for task_id in body["task_ids"]]
    assert all(task is not None and task.type == TaskType.DISCARD for task in tasks)
    assert [task.payload for task in tasks if task is not None] == [
        {"metadata_id": first.id, "reasons": [presets[0], "新原因"], "comment": "甲"},
        {"metadata_id": second.id, "reasons": ["新原因", "另一个"], "comment": ""},
    ]
    assert {task.group_id for task in tasks if task is not None} == {body["group_id"]}
    assert body["group_id"] is not None
    # 新原因整批只并入一次, 不重复
    assert (await client.get("config")).json()["discard"]["preset_reasons"] == [*presets, "新原因", "另一个"]


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_discard_skips_with_reasons_and_matches_single(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    ok, _ = await _movie(repo, tmp_path, number="OK-001")
    done, video = await _movie(repo, tmp_path, number="DONE-001")
    busy, _ = await _movie(repo, tmp_path, number="BUSY-001")
    empty = await repo.upsert_metadata(number="NONE-001")
    await _mark_discarded(repo, done, video, tmp_path / "upload" / "DONE-001.rar")
    await _configure(client, fake_rar, tmp_path / "upload")
    assert (await client.post(f"metadata/{busy.id}/discard", json={})).status_code == 202

    ids = [ok.id, done.id, busy.id, empty.id, 9999, ok.id]
    response = await client.post("metadata/discard/batch", json={"items": [{"metadata_id": i} for i in ids]})

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["submitted"] == 1
    skipped = {(item["metadata_id"], item["reason"]) for item in body["skipped"]}
    assert skipped == {
        (done.id, "already_discarded"),
        (busy.id, "task_active"),
        (empty.id, "no_media"),
        (9999, "not_found"),
        (ok.id, "duplicate"),
    }
    # 与单部端点的拒绝一致: 同一批影片再单部提交都是 409 / 404
    for meta_id in (done.id, busy.id, empty.id):
        assert (await client.post(f"metadata/{meta_id}/discard", json={})).status_code == 409
    assert (await client.post("metadata/9999/discard", json={})).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_discard_rejected_without_settings_or_over_limit(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    meta, _ = await _movie(repo, tmp_path)
    one = {"items": [{"metadata_id": meta.id}]}

    unset = await client.post("metadata/discard/batch", json=one)
    assert unset.status_code == 409  # 没设等待上传文件夹: 整批拒绝
    await _configure(client, fake_rar, tmp_path / "upload")
    assert (await client.post("metadata/discard/batch", json={"items": []})).status_code == 422
    too_many = {"items": [{"metadata_id": i} for i in range(1, 502)]}
    assert (await client.post("metadata/discard/batch", json=too_many)).status_code == 422
    assert await repo.list_tasks(task_types=(TaskType.DISCARD,), limit=10) == []

    nothing = await client.post("metadata/discard/batch", json={"items": [{"metadata_id": 9999}]})
    assert nothing.status_code == 202
    assert nothing.json()["submitted"] == 0 and nothing.json()["group_id"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_restore_submits_and_skips(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    gone, gone_video = await _movie(repo, tmp_path, number="GONE-001")
    kept, kept_video = await _movie(repo, tmp_path, number="KEPT-001")
    plain, _ = await _movie(repo, tmp_path, number="PLAIN-001")
    await _mark_discarded(repo, gone, gone_video, tmp_path / "upload" / "GONE-001.rar")  # 压缩包缺失
    archive = tmp_path / "upload" / "KEPT-001.rar"
    archive.parent.mkdir(exist_ok=True)
    archive.write_bytes(b"rar")
    await _mark_discarded(repo, kept, kept_video, archive)

    response = await client.post("metadata/discard/restore/batch", json={"ids": [gone.id, kept.id, plain.id, 9999]})

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["submitted"] == 1 and body["group_id"] is not None
    assert {(item["metadata_id"], item["reason"]) for item in body["skipped"]} == {
        (gone.id, "archive_missing"),
        (plain.id, "not_discarded"),
        (9999, "not_found"),
    }
    task = await repo.get_task(body["task_ids"][0])
    assert task is not None and task.type == TaskType.DISCARD_RESTORE
    assert task.payload == {"metadata_id": kept.id, "clear_only": False}

    # 缺压缩包的在 clear_only 下清状态; 压缩包还在的跳过 (archive_present); 已排队的跳过
    again = await client.post("metadata/discard/restore/batch", json={"ids": [gone.id, kept.id], "mode": "clear_only"})
    assert again.status_code == 202
    assert again.json()["submitted"] == 1
    assert [(i["metadata_id"], i["reason"]) for i in again.json()["skipped"]] == [(kept.id, "archive_present")]
    assert (await client.post("metadata/discard/restore/batch", json={"ids": []})).status_code == 422
    assert (await client.post("metadata/discard/restore/batch", json={"ids": list(range(1, 502))})).status_code == 422


async def _discarded(repo: Repository, tmp_path: Path, number: str, *, present: int, missing: int) -> Metadata:
    """造一部已弃置影片: 记录里有 present 个存在的压缩包和 missing 个缺失的压缩包."""
    meta, video = await _movie(repo, tmp_path, number=number)
    assert meta.id is not None
    upload = tmp_path / "upload"
    upload.mkdir(exist_ok=True)
    archives = []
    for index in range(present + missing):
        archive = upload / f"{number}-{index}.rar"
        if index < present:
            archive.write_bytes(b"rar")
        archives.append(
            DiscardedArchive(
                library_id=1,
                archive_path=str(archive),
                video=DiscardedMember(path=str(video.with_name(f"{number}-{index}.mp4")), size=10),
                subtitles=[],
            )
        )
    await repo.apply_metadata_discard(meta.id, DiscardRecord(reasons=["x"], comment="c", archives=archives), [])
    return meta


async def _corrupt(repo: Repository, meta: Metadata) -> None:
    async with repo._write_session() as session:
        row = await session.get(MetadataRow, meta.id)
        assert row is not None
        row.discard = {"archives": "不是列表"}
        session.add(row)
        await session.commit()


async def _group_count(repo: Repository) -> int:
    async with repo._session() as session:
        return (await session.exec(select(func.count()).select_from(TaskGroup))).one()


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_restore_modes_decided_per_film(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    kept = await _discarded(repo, tmp_path, "KEPT-001", present=1, missing=0)
    gone = await _discarded(repo, tmp_path, "GONE-001", present=0, missing=1)
    partial = await _discarded(repo, tmp_path, "PART-001", present=1, missing=1)
    bad = await _discarded(repo, tmp_path, "BAD-001", present=1, missing=0)
    await _corrupt(repo, bad)
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    ids = [kept.id, gone.id, partial.id, bad.id]
    base_groups = await _group_count(repo)

    # 试算: 不入队, 也不建组
    dry = await client.post("metadata/discard/restore/batch", json={"ids": ids, "mode": "auto", "dry_run": True})
    assert dry.status_code == 202, dry.text
    plan = dry.json()
    assert (plan["restore_count"], plan["clear_only_count"], plan["submitted"]) == (1, 1, 0)
    # 记录损坏的不替用户决定清除; 部分缺失的跳过
    assert {(i["metadata_id"], i["reason"]) for i in plan["skipped"]} == {
        (partial.id, "archive_partial"),
        (bad.id, "record_corrupt"),
    }
    assert await repo.list_tasks(task_types=(TaskType.DISCARD_RESTORE,), limit=10) == []
    assert await _group_count(repo) == base_groups

    # 只放回: 缺包的与损坏的都跳过, 不会被清状态
    restore_only = await client.post("metadata/discard/restore/batch", json={"ids": ids, "dry_run": True})
    assert {(i["metadata_id"], i["reason"]) for i in restore_only.json()["skipped"]} == {
        (gone.id, "archive_missing"),
        (partial.id, "archive_missing"),
        (bad.id, "record_corrupt"),
    }

    # 只清状态: 压缩包还在的 (含部分缺失的) 跳过, 不会留下没有记录指向的压缩包
    clear = await client.post(
        "metadata/discard/restore/batch", json={"ids": ids, "mode": "clear_only", "dry_run": True}
    )
    assert {(i["metadata_id"], i["reason"]) for i in clear.json()["skipped"]} == {
        (kept.id, "archive_present"),
        (partial.id, "archive_present"),
    }
    assert (clear.json()["restore_count"], clear.json()["clear_only_count"]) == (0, 2)

    # 真提交: 放回的 clear_only=False, 只清状态的 clear_only=True
    real = await client.post("metadata/discard/restore/batch", json={"ids": ids, "mode": "auto"})
    body = real.json()
    assert (body["submitted"], body["restore_count"], body["clear_only_count"]) == (2, 1, 1)
    payloads = {
        t.payload["metadata_id"]: t.payload["clear_only"]
        for t in [await repo.get_task(i) for i in body["task_ids"]]
        if t
    }
    assert payloads == {kept.id: False, gone.id: True}

    # 单部端点: clear_only 遇到完好压缩包被拒 (库里没有这部片的视频时); 原有文字不变
    for media in await repo.get_media_by_metadata_id(partial.id or 0):
        await repo.delete_media_file(media.id or 0)
    single = await client.post(f"metadata/{partial.id}/discard/restore", json={"clear_only": True})
    assert single.status_code == 409 and "压缩包还在" in single.json()["detail"]
    missing = await client.post(f"metadata/{partial.id}/discard/restore", json={})
    assert missing.status_code == 409 and missing.json()["detail"].startswith("压缩包不在原位置: ")

    # 重新下载到手 (库里又有这部片的视频): 压缩包还在也允许只清状态
    await repo.create_media_file(
        1, path=str(tmp_path / "lib" / "PART-001" / "new.mp4"), number="PART-001", metadata_id=partial.id
    )
    redownloaded = await client.post(f"metadata/{partial.id}/discard/restore", json={"clear_only": True})
    assert redownloaded.status_code == 202, redownloaded.text


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_skip_details_match_single_endpoint(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    done, video = await _movie(repo, tmp_path, number="DONE-001")
    await _mark_discarded(repo, done, video, tmp_path / "upload" / "DONE-001.rar")
    empty = await repo.upsert_metadata(number="NONE-001")
    plain, _ = await _movie(repo, tmp_path, number="PLAIN-001")
    bad = await _discarded(repo, tmp_path, "BAD-001", present=1, missing=0)
    await _corrupt(repo, bad)
    await _configure(client, fake_rar, tmp_path / "upload")

    batch = await client.post(
        "metadata/discard/batch",
        json={"items": [{"metadata_id": i} for i in (done.id, empty.id, 9999)]},
    )
    restore = await client.post("metadata/discard/restore/batch", json={"ids": [plain.id, bad.id, 9999]})
    singles = {
        (done.id, "discard"): await client.post(f"metadata/{done.id}/discard", json={}),
        (empty.id, "discard"): await client.post(f"metadata/{empty.id}/discard", json={}),
        (9999, "discard"): await client.post("metadata/9999/discard", json={}),
        (plain.id, "restore"): await client.post(f"metadata/{plain.id}/discard/restore", json={}),
        (bad.id, "restore"): await client.post(f"metadata/{bad.id}/discard/restore", json={}),
        (9999, "restore"): await client.post("metadata/9999/discard/restore", json={}),
    }
    for kind, response in (("discard", batch), ("restore", restore)):
        for item in response.json()["skipped"]:
            assert item["detail"] == singles[(item["metadata_id"], kind)].json()["detail"], item
    assert {i["reason"] for i in restore.json()["skipped"]} == {"not_discarded", "record_corrupt", "not_found"}


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_discard_overlap_empty_group_and_limits(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    first, _ = await _movie(repo, tmp_path, number="AAA-001")
    second, _ = await _movie(repo, tmp_path, number="BBB-002")
    third, _ = await _movie(repo, tmp_path, number="CCC-003")
    base_groups = await _group_count(repo)
    # 没配等待上传文件夹 / 找不到 rar: 整批 409, 不建组
    assert (await client.post("metadata/discard/batch", json={"items": [{"metadata_id": first.id}]})).status_code == 409
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    assert (await client.post("metadata/discard/batch", json={"items": [{"metadata_id": first.id}]})).status_code == 409
    assert await _group_count(repo) == base_groups
    await _configure(client, fake_rar, tmp_path / "upload")

    one = await client.post(
        "metadata/discard/batch", json={"items": [{"metadata_id": first.id}, {"metadata_id": second.id}]}
    )
    two = await client.post(
        "metadata/discard/batch", json={"items": [{"metadata_id": second.id}, {"metadata_id": third.id}]}
    )
    assert one.json()["submitted"] == 2 and two.json()["submitted"] == 1
    assert [(i["metadata_id"], i["reason"]) for i in two.json()["skipped"]] == [(second.id, "task_active")]
    assert one.json()["group_id"] != two.json()["group_id"]
    # 全部被跳过: 不建空组
    groups = await _group_count(repo)
    none = await client.post("metadata/discard/batch", json={"items": [{"metadata_id": first.id}]})
    assert none.json()["submitted"] == 0 and none.json()["group_id"] is None
    assert await _group_count(repo) == groups

    # 一批新增的预设原因有上限: 两部各 11 个不同的新原因 = 22 个, 整批 422 且不入队
    fourth, _ = await _movie(repo, tmp_path, number="DDD-004")
    fifth, _ = await _movie(repo, tmp_path, number="EEE-005")
    over = await client.post(
        "metadata/discard/batch",
        json={
            "items": [
                {"metadata_id": fourth.id, "reasons": [f"甲{i}" for i in range(11)]},
                {"metadata_id": fifth.id, "reasons": [f"乙{i}" for i in range(11)]},
            ]
        },
    )
    assert over.status_code == 422
    assert not await repo.list_tasks(task_types=(TaskType.DISCARD,), statuses=(TaskStatus.QUEUED,), limit=100) or all(
        t.payload["metadata_id"] not in (fourth.id, fifth.id)
        for t in await repo.list_tasks(task_types=(TaskType.DISCARD,), limit=100)
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_unreachable_archives_never_become_clear_only(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    gone = await _discarded(repo, tmp_path, "GONE-001", present=0, missing=1)
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    ids = {"ids": [gone.id]}

    # 等待上传文件夹可达而文件不在: 才是缺失, 可以只清状态
    assert (await client.get(f"metadata/{gone.id}/discard/archives")).json()["archives"][0]["state"] == "missing"
    ok = await client.post("metadata/discard/restore/batch", json={**ids, "mode": "auto", "dry_run": True})
    assert ok.json()["clear_only_ids"] == [gone.id]

    # 等待上传文件夹 (所在的盘 / 共享) 访问不了: 判不了, 任何模式都不产生只清状态的任务
    shutil.rmtree(tmp_path / "upload")
    assert (await client.get(f"metadata/{gone.id}/discard/archives")).json()["archives"][0]["state"] == "unreachable"
    for mode in ("auto", "clear_only", "restore"):
        response = await client.post("metadata/discard/restore/batch", json={**ids, "mode": mode})
        body = response.json()
        assert body["submitted"] == 0 and body["clear_only_ids"] == [] and body["group_id"] is None, mode
        assert [(i["metadata_id"], i["reason"]) for i in body["skipped"]] == [(gone.id, "archive_unreachable")], mode
    single = await client.post(f"metadata/{gone.id}/discard/restore", json={"clear_only": True})
    assert single.status_code == 409 and "等待上传文件夹不存在" in single.json()["detail"]
    assert await repo.list_tasks(task_types=(TaskType.DISCARD_RESTORE,), limit=10) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_unset_archive_root_is_unreachable_not_missing(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    gone = await _discarded(repo, tmp_path, "GONE-001", present=0, missing=1)
    response = await client.post("metadata/discard/restore/batch", json={"ids": [gone.id], "mode": "auto"})
    assert [i["reason"] for i in response.json()["skipped"]] == ["archive_unreachable"]


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_restore_plan_changed_between_dry_run_and_submit(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    gone = await _discarded(repo, tmp_path, "GONE-001", present=0, missing=1)
    kept = await _discarded(repo, tmp_path, "KEPT-001", present=1, missing=0)
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    ids = [gone.id, kept.id]

    dry = (
        await client.post("metadata/discard/restore/batch", json={"ids": ids, "mode": "auto", "dry_run": True})
    ).json()
    assert dry["clear_only_ids"] == [gone.id] and dry["restore_ids"] == [kept.id]

    # 试算之后: 缺的包回来了, 完好的包没了
    (tmp_path / "upload" / "GONE-001-0.rar").write_bytes(b"rar")
    (tmp_path / "upload" / "KEPT-001-0.rar").unlink()
    real = (
        await client.post(
            "metadata/discard/restore/batch",
            json={"ids": ids, "mode": "auto", "expected_clear_only_ids": dry["clear_only_ids"]},
        )
    ).json()
    assert real["submitted"] == 0 and real["clear_only_ids"] == [] and real["group_id"] is None
    assert {(i["metadata_id"], i["reason"]) for i in real["skipped"]} == {
        (gone.id, "plan_changed"),
        (kept.id, "plan_changed"),
    }
    assert await repo.list_tasks(task_types=(TaskType.DISCARD_RESTORE,), limit=10) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_discard_reuse_path_and_concurrent_requests(
    client: AsyncClient,
    stop_worker: None,
    repo: Repository,
    tmp_path: Path,
    fake_rar: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, _ = await _movie(repo, tmp_path, number="AAA-001")
    second, _ = await _movie(repo, tmp_path, number="BBB-002")
    await _configure(client, fake_rar, tmp_path / "upload")
    body = {"items": [{"metadata_id": first.id}, {"metadata_id": second.id}]}

    # 接口层的检查被绕过 (两个请求同时通过了检查): 入队时由数据库复用既有任务, 不算提交, 不留空组
    async def no_active(_repo: object, _ids: object) -> set[int]:
        return set()

    monkeypatch.setattr("amane.api.routes.metadata._active_discard_ids", no_active)
    one = (await client.post("metadata/discard/batch", json=body)).json()
    groups = await _group_count(repo)
    two = (await client.post("metadata/discard/batch", json=body)).json()
    assert one["submitted"] == 2
    assert two["submitted"] == 0 and two["group_id"] is None and two["task_ids"] == []
    assert {(i["metadata_id"], i["reason"]) for i in two["skipped"]} == {
        (first.id, "task_active"),
        (second.id, "task_active"),
    }
    assert await _group_count(repo) == groups
    assert len(await repo.list_tasks(task_types=(TaskType.DISCARD,), limit=10)) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_discard_two_requests_in_flight_at_once(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    metas = [(await _movie(repo, tmp_path, number=f"N-{i:03d}"))[0] for i in range(6)]
    await _configure(client, fake_rar, tmp_path / "upload")
    body = {"items": [{"metadata_id": m.id} for m in metas]}

    results = await asyncio.gather(
        client.post("metadata/discard/batch", json=body), client.post("metadata/discard/batch", json=body)
    )

    bodies = [r.json() for r in results]
    assert all(r.status_code == 202 for r in results)
    assert sum(b["submitted"] for b in bodies) == 6  # 每部影片只入队一次
    assert sum(len(b["skipped"]) for b in bodies) == 6
    assert len(await repo.list_tasks(task_types=(TaskType.DISCARD,), limit=50)) == 6


@pytest.mark.asyncio(loop_scope="function")
async def test_changed_archive_root_never_becomes_clear_only(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    gone = await _discarded(repo, tmp_path, "GONE-001", present=0, missing=1)
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    ids = {"ids": [gone.id]}
    ok = await client.post("metadata/discard/restore/batch", json={**ids, "mode": "auto", "dry_run": True})
    assert ok.json()["clear_only_ids"] == [gone.id]  # 路径在当前设置下面, 文件确实不在: 才是缺失

    # 改了等待上传文件夹: 旧记录的压缩包在旧位置, 不能按缺失只清状态
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload2")
    assert (await client.get(f"metadata/{gone.id}/discard/archives")).json()["archives"][0]["state"] == "relocated"
    for mode in ("auto", "clear_only", "restore"):
        body = (await client.post("metadata/discard/restore/batch", json={**ids, "mode": mode})).json()
        assert body["submitted"] == 0 and body["clear_only_ids"] == [], mode
        assert [(i["metadata_id"], i["reason"]) for i in body["skipped"]] == [(gone.id, "archive_relocated")], mode
        assert "旧的等待上传位置" in body["skipped"][0]["detail"] and "upload2" in body["skipped"][0]["detail"]
    single = await client.post(f"metadata/{gone.id}/discard/restore", json={"clear_only": True})
    assert single.status_code == 409 and "旧的等待上传位置" in single.json()["detail"]
    assert await repo.list_tasks(task_types=(TaskType.DISCARD_RESTORE,), limit=10) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_unreachable_details_by_cause(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    gone = await _discarded(repo, tmp_path, "GONE-001", present=0, missing=1)
    unset = await client.post(f"metadata/{gone.id}/discard/restore", json={"clear_only": True})
    assert unset.status_code == 409 and "尚未设置等待上传文件夹" in unset.json()["detail"]
    await _configure(client, str(tmp_path / "no-such-rar.exe"), tmp_path / "upload")
    shutil.rmtree(tmp_path / "upload")
    state = (await client.get(f"metadata/{gone.id}/discard/archives")).json()["archives"][0]
    assert (state["state"], state["cause"]) == ("unreachable", "root_missing")
    missing = await client.post(f"metadata/{gone.id}/discard/restore", json={"clear_only": True})
    assert "等待上传文件夹不存在" in missing.json()["detail"]


# ---- 补齐已弃置影片的 movie.nfo


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_movie_nfo_is_a_user_triggered_task(
    client: AsyncClient, stop_worker: None, repo: Repository
) -> None:
    first = await client.post("metadata/discard/movie-nfo/backfill")

    assert first.status_code == 202, first.text
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type == TaskType.DISCARD_MOVIE_NFO and task.status == TaskStatus.QUEUED
    again = await client.post("metadata/discard/movie-nfo/backfill")
    assert again.status_code == 409  # 已有同类任务在排队
    generic = await client.post("tasks", json={"type": "discard_movie_nfo"})
    assert generic.status_code == 422  # 不进通用提交入口


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_data_pack_is_user_triggered_and_held_until_released(
    client: AsyncClient, stop_worker: None, repo: Repository
) -> None:
    first = await client.post("metadata/discard/data-pack/backfill")

    assert first.status_code == 202, first.text
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type == TaskType.DISCARD_DATA_PACK and task.status == TaskStatus.QUEUED
    held = await client.get("tasks/worker")
    assert "discard_data_pack" in held.json()["held_types"]  # 排进队列但不会自己开跑, 要用户放行
    again = await client.post("metadata/discard/data-pack/backfill")
    assert again.status_code == 409
    generic = await client.post("tasks", json={"type": "discard_data_pack"})
    assert generic.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_released_data_pack_task_holds_its_type_again_after_a_cold_start(
    client: AsyncClient, repo: Repository
) -> None:
    """启动时建的处理器 (没发生过热重建) 开跑时也要重新挡上: 放行一次只管这一个, 之后重试的仍要用户放行."""
    first = await client.post("metadata/discard/data-pack/backfill")
    assert first.status_code == 202, first.text
    released = await client.post("tasks/worker/release", json={"types": ["discard_data_pack"]})
    assert "discard_data_pack" not in released.json()["held_types"]

    async def ran_and_held() -> bool:
        task = await repo.get_task(first.json()["task_id"])
        assert task is not None
        state = (await client.get("tasks/worker")).json()
        seen = (task.status, task.error, state)
        assert task.status in (TaskStatus.DONE, TaskStatus.FAILED), seen
        assert "discard_data_pack" in state["held_types"], seen
        return True

    assert await await_for(ran_and_held, timeout=LOAD_TOLERANT_TIMEOUT)


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_refused_while_test_mode_undo_is_active(
    client: AsyncClient, stop_worker: None, repo: Repository
) -> None:
    from amane.handlers import TestModeUndoPayload

    await repo.create_task(task_type=TaskType.TEST_MODE_UNDO, payload=TestModeUndoPayload())

    response = await client.post("metadata/discard/movie-nfo/backfill")

    assert response.status_code == 409 and "撤回" in response.json()["detail"]


@pytest.mark.asyncio(loop_scope="function")
async def test_batch_discard_endpoints_reject_unknown_fields(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path, fake_rar: str
) -> None:
    """Q190: 批量弃置 / 撤销多带不认识的字段 (如 dry_run) 返回 422, 不入队."""
    meta, _ = await _movie(repo, tmp_path)
    await _configure(client, fake_rar, tmp_path / "upload")
    bad_top = await client.post("metadata/discard/batch", json={"items": [{"metadata_id": meta.id}], "dry_run": True})
    assert bad_top.status_code == 422
    bad_item = await client.post("metadata/discard/batch", json={"items": [{"metadata_id": meta.id, "dry_run": True}]})
    assert bad_item.status_code == 422
    assert (await client.post("metadata/discard/restore/batch", json={"ids": [meta.id], "bogus": 1})).status_code == 422
    assert await repo.list_tasks(task_types=(TaskType.DISCARD,), limit=10) == []
    ok = await client.post("metadata/discard/batch", json={"items": [{"metadata_id": meta.id}]})
    assert ok.status_code == 202


@pytest.mark.asyncio(loop_scope="function")
async def test_search_finds_discarded_films_while_plain_listing_hides_them(
    client: AsyncClient, repo: Repository
) -> None:
    meta = await repo.upsert_metadata(number="GONE-7", title="找得到")
    assert meta.id is not None
    await repo.apply_metadata_discard(meta.id, DiscardRecord(), [])

    plain = await client.get("metadata")
    searched = await client.get("metadata", params={"search": "GONE-7"})
    excluded = await client.get("metadata", params={"search": "GONE-7", "discarded": "false"})

    assert plain.json()["total"] == 0 and excluded.json()["total"] == 0
    assert [(i["number"], i["discarded_at"] is not None) for i in searched.json()["items"]] == [("GONE-7", True)]


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_data_pack_refused_while_test_mode_undo_is_active(
    client: AsyncClient, stop_worker: None, repo: Repository
) -> None:
    from amane.handlers import TestModeUndoPayload

    await repo.create_task(task_type=TaskType.TEST_MODE_UNDO, payload=TestModeUndoPayload())

    response = await client.post("metadata/discard/data-pack/backfill")

    assert response.status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_pack_brought_back_to_another_folder_counts_as_present(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    """等待上传文件夹换过、包取回后放在子文件夹里: 状态给出实际位置, 撤销可以提交, 只清状态仍被拒绝."""
    meta, video = await _movie(repo, tmp_path)
    old = tmp_path / "old" / "ABC-123.rar"
    root = tmp_path / "upload"
    await _configure(client, str(tmp_path / "no-such-rar.exe"), root)
    await _mark_discarded(repo, meta, video, old)
    url = f"metadata/{meta.id}/discard"
    assert (await client.get(f"{url}/archives")).json()["archives"][0]["state"] == "relocated"
    back = root / "Amane" / "ABC-123.rar"
    back.parent.mkdir(parents=True)
    back.write_bytes(b"rar")

    pack = (await client.get(f"{url}/archives")).json()["archives"][0]

    assert (pack["state"], pack["exists"]) == ("present", True)
    assert (pack["video_pack"]["path"], pack["video_pack"]["found_path"]) == (str(old), str(back))
    batch = {"ids": [meta.id], "mode": "clear_only", "dry_run": True}
    refused = (await client.post("metadata/discard/restore/batch", json=batch)).json()
    assert [item["reason"] for item in refused["skipped"]] == ["archive_present"]
    assert (await client.post(f"{url}/restore", json={})).status_code == 202


@pytest.mark.parametrize("task_type", [TaskType.DISCARD, TaskType.DISCARD_RESTORE])
@pytest.mark.asyncio(loop_scope="function")
async def test_restore_internal_waits_for_discard_tasks_of_the_film(
    client: AsyncClient, stop_worker: None, repo: Repository, monkeypatch: pytest.MonkeyPatch, task_type: TaskType
) -> None:
    async def restored(*_a: object) -> RestoreOutcome:
        return RestoreOutcome(files=1)

    monkeypatch.setattr("amane.api.routes.metadata.restore_pending_internal", restored)
    meta = await repo.upsert_metadata(number="BUSY-001")
    other = await repo.upsert_metadata(number="IDLE-001")
    assert meta.id is not None and other.id is not None
    payload_t = DiscardPayload if task_type is TaskType.DISCARD else DiscardRestorePayload
    await repo.create_task(task_type=task_type, payload=payload_t(metadata_id=meta.id))

    assert (await client.post(f"metadata/{meta.id}/discard/restore-internal")).status_code == 409
    assert (await client.post(f"metadata/{other.id}/discard/restore-internal")).json()["files"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_reasons_merge_keeps_concurrent_edit_without_rebuild(
    client: AsyncClient,
    app: FastAPI,
    stop_worker: None,
    repo: Repository,
    tmp_path: Path,
    fake_rar: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验设置期间别处加了原因: 合并时保留; 只加原因不重建 worker."""
    meta, _ = await _movie(repo, tmp_path)
    await _configure(client, fake_rar, tmp_path / "upload")
    runtime = app.state.runtime
    presets = list(runtime.config.hot.discard.preset_reasons)
    worker = runtime.worker
    from amane.api.routes import metadata as route

    locate = route.locate_rar

    def add_then_locate(path: str) -> Any:
        runtime.config.update({"discard": {"preset_reasons": [*presets, "别处加的"]}})
        return locate(path)

    monkeypatch.setattr(route, "locate_rar", add_then_locate)
    response = await client.post(f"metadata/{meta.id}/discard", json={"reasons": ["我自己的原因"]})

    assert response.status_code == 202, response.text
    assert runtime.config.hot.discard.preset_reasons == [*presets, "别处加的", "我自己的原因"]
    assert runtime.worker is worker
