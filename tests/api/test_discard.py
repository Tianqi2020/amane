"""弃置相关接口: 设置校验、入队前的拒绝、预设原因并入、压缩包状态、撤销、列表筛选."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from amane.db.models import MediaFileStatus, TaskType

if TYPE_CHECKING:
    from pathlib import Path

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

    assert (await client.get(f"metadata/{meta.id}/discard/archives")).status_code == 409  # 还没弃置
    assert (await client.post(f"metadata/{meta.id}/discard/restore", json={})).status_code == 409
    assert (await client.get("metadata/999/discard/archives")).status_code == 404

    await _mark_discarded(repo, meta, video, archive)
    status = await client.get(f"metadata/{meta.id}/discard/archives")
    assert status.status_code == 200
    assert status.json()["archives"] == [{"archive_path": str(archive), "video_path": str(video), "exists": False}]

    missing = await client.post(f"metadata/{meta.id}/discard/restore", json={})
    assert missing.status_code == 409  # rar 缺失, 须带 clear_only

    cleared = await client.post(f"metadata/{meta.id}/discard/restore", json={"clear_only": True})
    assert cleared.status_code == 202
    task = await repo.get_task(cleared.json()["task_id"])
    assert task is not None and task.type == TaskType.DISCARD_RESTORE
    assert task.payload == {"metadata_id": meta.id, "clear_only": True}
    assert (await client.post(f"metadata/{meta.id}/discard/restore", json={"clear_only": True})).status_code == 409

    archive.parent.mkdir()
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
    assert everything.json()["total"] == 2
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

    assert (await numbers_of())[1] == 5
    assert await numbers_of(discarded="true") == (["ABC-002", "XYZ-002"], 2)
    assert await numbers_of(discarded="false") == (["ABC-001", "ABC-003", "XYZ-001"], 3)
    # 与搜索组合
    assert await numbers_of(search="ABC") == (["ABC-001", "ABC-002", "ABC-003"], 3)
    assert await numbers_of(search="ABC", discarded="true") == (["ABC-002"], 1)
    assert await numbers_of(search="ABC", discarded="false") == (["ABC-001", "ABC-003"], 2)
    # 与其它筛选组合
    assert await numbers_of(discarded="false", has_files="true") == (["ABC-001", "ABC-003", "XYZ-001"], 3)
    assert await numbers_of(discarded="true", has_files="false") == ([], 0)
    # 分页: total 是筛选后的总数, 与本页条数无关
    assert await numbers_of(discarded="false", limit=2, offset=0) == (["ABC-001", "ABC-003"], 3)
    assert await numbers_of(discarded="false", limit=2, offset=2) == (["XYZ-001"], 3)
    assert await numbers_of(search="ABC", discarded="false", limit=1, offset=1) == (["ABC-003"], 2)
