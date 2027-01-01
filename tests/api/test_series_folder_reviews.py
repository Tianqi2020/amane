"""/series-folder-reviews: 列出被拦下的文件, 三种处理."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import SeriesFolderResolution, SeriesFolderReviewStatus, TaskType
from amane.db.undo_models import UndoRecord

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NUMBER = "AIAV-001"


async def _seed(repo: Repository, tmp_path: Path, *, auto_organize: bool = True) -> tuple[int, int, int]:
    """文件在 ``旧系列/AIAV-001/`` 下, 条目系列是「新系列」; 返回 (待确认项, 条目, 文件)."""
    meta = await repo.upsert_metadata(
        NUMBER,
        title="标题",
        series="新系列",
        raw={"dmm": {"series": "新系列", "title": "T"}, "local_nfo": {"series": "旧系列", "studio": 3}},
    )
    root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(root), auto_organize=auto_organize)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(
        library.id, path=str(root / "旧系列" / NUMBER / f"{NUMBER}.mp4"), metadata_id=meta.id, number=NUMBER
    )
    assert media.id is not None
    review = await repo.hold_series_folder(media.id, meta.id, "旧系列", "新系列", None, None)
    assert review.id is not None
    return review.id, meta.id, media.id


async def _assert_queued(repo: Repository, body: dict, media_id: int) -> None:
    assert len(body["organize_task_ids"]) == 1
    task = await repo.get_task(body["organize_task_ids"][0])
    assert task is not None and task.type is TaskType.ORGANIZE
    assert task.payload["media_file_ids"] == [media_id]


@pytest.mark.asyncio(loop_scope="function")
async def test_list_has_sources(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    await _seed(repo, tmp_path)
    body = (await client.get("series-folder-reviews", params={"status": "pending"})).json()
    assert body["total"] == 1
    item = body["items"][0]
    assert (item["number"], item["folder_name"], item["series"]) == (NUMBER, "旧系列", "新系列")
    assert item["path"].endswith(f"{NUMBER}.mp4")
    assert item["sources"]["dmm"] == {"series": "新系列", "studio": None, "publisher": None, "title": "T"}
    # 非字符串值按空处理.
    assert item["sources"]["local_nfo"] == {"series": "旧系列", "studio": None, "publisher": None, "title": None}
    assert (await client.get("series-folder-reviews", params={"status": "resolved"})).json()["total"] == 0
    assert (await client.get("series-folder-reviews", params={"status": "bogus"})).status_code == 422
    assert (await client.get("series-folder-reviews", params={"limit": 0})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_folder(client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None) -> None:
    review_id, meta_id, media_id = await _seed(repo, tmp_path)
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": "keep_folder"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["status"], body["review"]["resolution"]) == ("resolved", "keep_folder")
    await _assert_queued(repo, body, media_id)
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.series == "旧系列" and "series" in meta.locked_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_folder_without_auto_organize_only_hints(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    """库没开自动整理 (Q130): 结论照记, 不排整理, 回 ``organize_manual`` 让界面提示用户自己发起."""
    review_id, meta_id, _media_id = await _seed(repo, tmp_path, auto_organize=False)
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": "keep_folder"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["review"]["resolution"] == "keep_folder"
    assert body["organize_task_ids"] == [] and body["organize_manual"] is True
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.series == "旧系列"


@pytest.mark.asyncio(loop_scope="function")
async def test_accept_new(client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None) -> None:
    review_id, meta_id, media_id = await _seed(repo, tmp_path)
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": "accept_new"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["resolution"], body["review"]["approved_series"]) == ("accept_new", "新系列")
    await _assert_queued(repo, body, media_id)
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.series == "新系列" and "series" not in meta.locked_fields


@pytest.mark.asyncio(loop_scope="function")
async def test_accept_new_rejects_empty_series(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    review_id, meta_id, _ = await _seed(repo, tmp_path)
    await repo.update_metadata(meta_id, series=None)
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": "accept_new"})
    assert resp.status_code == 409
    review = await repo.get_series_folder_review(review_id)
    assert review is not None and review.status is SeriesFolderReviewStatus.PENDING
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_recheck(client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None) -> None:
    review_id, meta_id, media_id = await _seed(repo, tmp_path)
    # 仍不一致: 409, 不入队, 快照刷新.
    await repo.update_metadata(meta_id, studio="片商")
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": "recheck"})
    assert resp.status_code == 409
    body = resp.json()
    assert body["detail"] == "系列文件夹仍与系列不一致"
    assert body["review"]["studio"] == "片商" and body["review"]["status"] == "pending"
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []

    # 换源后一致: 放行并入队.
    await repo.update_metadata(meta_id, series="旧系列")
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": "recheck"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["status"], body["review"]["resolution"]) == (
        "resolved",
        SeriesFolderResolution.SOURCE_CHANGED,
    )
    await _assert_queued(repo, body, media_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_rejects_invalid(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    review_id, _, _ = await _seed(repo, tmp_path)
    cases = [
        (999999, {"action": "keep_folder"}, 404),
        (review_id, {"action": "bogus"}, 422),
        (review_id, {}, 422),
    ]
    for rid, body, status in cases:
        resp = await client.post(f"series-folder-reviews/{rid}/resolve", json=body)
        assert resp.status_code == status, (rid, body, resp.text)
    review = await repo.get_series_folder_review(review_id)
    assert review is not None and review.status is SeriesFolderReviewStatus.PENDING
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []


async def _no_organize(repo: Repository) -> None:
    assert await repo.list_tasks(task_types=[TaskType.ORGANIZE]) == []


@pytest.mark.asyncio(loop_scope="function")
async def test_accept_new_empty_series_uses_studio(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    review_id, meta_id, media_id = await _seed(repo, tmp_path)
    await repo.update_metadata(meta_id, series=None, studio="  S2 ")
    resp = await client.post(
        f"series-folder-reviews/{review_id}/resolve", json={"action": "accept_new", "expected": "s2"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["review"]["approved_series"] == "S2"
    await _assert_queued(repo, body, media_id)


@pytest.mark.asyncio(loop_scope="function")
async def test_accept_new_expected_mismatch(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    review_id, meta_id, _ = await _seed(repo, tmp_path)
    await repo.update_metadata(meta_id, series="再新的系列")
    resp = await client.post(
        f"series-folder-reviews/{review_id}/resolve", json={"action": "accept_new", "expected": "新系列"}
    )
    assert resp.status_code == 409
    body = resp.json()
    assert body["detail"] == "系列已变化, 请重新确认"
    assert body["review"]["series"] == "再新的系列" and body["review"]["status"] == "pending"
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
async def test_resolved_review_rejects_keep_folder(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None
) -> None:
    review_id, meta_id, _ = await _seed(repo, tmp_path)
    await repo.resolve_series_folder(review_id, SeriesFolderResolution.ACCEPT_NEW, "新系列")
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": "keep_folder"})
    assert resp.status_code == 409
    assert resp.json()["review"]["resolution"] == "accept_new"
    meta = await repo.get_metadata(meta_id)
    assert meta is not None and meta.series == "新系列"
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("action", ["keep_folder", "accept_new"])
async def test_no_longer_mismatched_marks_source_changed(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, action: str
) -> None:
    review_id, meta_id, _ = await _seed(repo, tmp_path)
    await repo.update_metadata(meta_id, series="旧系列")
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": action})
    assert resp.status_code == 409
    assert resp.json()["detail"] == "已无需确认"
    review = await repo.get_series_folder_review(review_id)
    assert review is not None
    assert (review.status, review.resolution) == (
        SeriesFolderReviewStatus.RESOLVED,
        SeriesFolderResolution.SOURCE_CHANGED,
    )
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("action", ["keep_folder", "accept_new"])
async def test_metadata_id_changed(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, action: str
) -> None:
    review_id, meta_id, media_id = await _seed(repo, tmp_path)
    # 番号是文件夹名的前缀, 仍适用系列文件夹校验.
    other = await repo.upsert_metadata("AIAV-0", series="别的系列")
    assert other.id is not None
    await repo.update_media_file(media_id, metadata_id=other.id)
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": action})
    assert resp.status_code == 409
    body = resp.json()
    assert body["detail"] == "情况已变化, 请重新确认"
    assert body["review"]["metadata_id"] == other.id
    original = await repo.get_metadata(meta_id)
    assert original is not None and original.series == "新系列" and "series" not in original.locked_fields
    updated = await repo.get_metadata(other.id)
    assert updated is not None and updated.series == "别的系列" and "series" not in updated.locked_fields
    await _no_organize(repo)


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("action", ["keep_folder", "accept_new"])
async def test_resolution_can_be_undone(
    client: AsyncClient, repo: Repository, tmp_path: Path, stop_worker: None, action: str
) -> None:
    """(Q592) 处理结果记进修改记录: 放回后系列、锁和待审状态一起还原."""
    review_id, meta_id, _ = await _seed(repo, tmp_path, auto_organize=False)
    before = await repo.get_metadata(meta_id)
    assert before is not None
    resp = await client.post(f"series-folder-reviews/{review_id}/resolve", json={"action": action})
    assert resp.status_code == 200

    async with repo._session() as session:
        records = (await session.exec(select(UndoRecord).where(col(UndoRecord.kind) == "review_series_folder"))).all()
    [record] = records
    assert record.id is not None
    restored = await repo.restore_undo(record.id)

    assert restored is not None and restored.restored
    after = await repo.get_metadata(meta_id)
    review = await repo.get_series_folder_review(review_id)
    assert after is not None and review is not None
    assert (after.series, after.locked_fields) == (before.series, before.locked_fields)
    assert (review.status, review.resolution, review.approved_series) == (SeriesFolderReviewStatus.PENDING, None, None)
