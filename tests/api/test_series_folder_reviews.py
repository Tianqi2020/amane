"""/series-folder-reviews: 列出被拦下的文件, 三种处理."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.db.models import SeriesFolderResolution, SeriesFolderReviewStatus, TaskType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NUMBER = "AIAV-001"


async def _seed(repo: Repository, tmp_path: Path) -> tuple[int, int, int]:
    """文件在 ``旧系列/AIAV-001/`` 下, 条目系列是「新系列」; 返回 (待确认项, 条目, 文件)."""
    meta = await repo.upsert_metadata(
        NUMBER,
        title="标题",
        series="新系列",
        raw={"dmm": {"series": "新系列", "title": "T"}, "local_nfo": {"series": "旧系列", "studio": 3}},
    )
    root = tmp_path / "lib"
    library = await repo.create_library(name="lib", path=str(root))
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
