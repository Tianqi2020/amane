"""片长核对设置: 保存后后台按新容差重判已有数据; 审核接口带出「片长不符」; 补读任务可经任务接口提交."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from amane.config import VideoInfoConfig
from amane.db.models import IdentityResolution, IdentityReviewKind, IdentityReviewStatus, TaskType
from amane.handlers.duration_review import check_durations

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _film(repo: Repository, number: str, runtime: int, minutes: float) -> int:
    lib = await repo.create_library(name=f"lib-{number}", path=f"/lib-{number}")
    meta = await repo.upsert_metadata(number=number, runtime=runtime)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id, path=f"/lib-{number}/{number}.mp4", number=number, metadata_id=meta.id, duration=minutes * 60
    )
    assert media.id is not None
    return media.id


@pytest.mark.asyncio(loop_scope="function")
async def test_saving_tolerance_rejudges_existing_data(app: FastAPI, client: AsyncClient, repo: Repository) -> None:
    runtime = app.state.runtime
    a = await _film(repo, "AAA-001", 100, 112)  # 默认容差 (10 分) 下超出
    b = await _film(repo, "BBB-001", 100, 106)  # 默认容差下相符
    await check_durations(repo, VideoInfoConfig())
    assert await repo.get_identity_review_by_media(a, IdentityReviewKind.DURATION) is not None
    assert await repo.get_identity_review_by_media(b, IdentityReviewKind.DURATION) is None

    # 与片长无关的配置不触发.
    assert (await client.patch("config", json={"watermark": {"enabled": True}})).status_code == 200
    await runtime.wait_duration_recheck()
    assert (
        await repo.get_identity_review_by_media(a, IdentityReviewKind.DURATION)
    ).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]

    # 放宽比例: a 的待审撤掉.
    resp = await client.patch("config", json={"video_info": {"duration_tolerance_percent": 15}})
    assert resp.status_code == 200
    await runtime.wait_duration_recheck()
    review_a = await repo.get_identity_review_by_media(a, IdentityReviewKind.DURATION)
    assert review_a is not None and review_a.resolution is IdentityResolution.RECHECKED
    assert (await client.get("config")).json()["video_info"]["duration_tolerance_percent"] == 15

    # 收紧: 分钟数 2、比例 3: b 新进审核, a 重新转待审.
    resp = await client.patch(
        "config", json={"video_info": {"duration_tolerance_percent": 3, "duration_tolerance_minutes": 2}}
    )
    assert resp.status_code == 200
    await runtime.wait_duration_recheck()
    assert (
        await repo.get_identity_review_by_media(a, IdentityReviewKind.DURATION)
    ).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]
    assert (
        await repo.get_identity_review_by_media(b, IdentityReviewKind.DURATION)
    ).status is IdentityReviewStatus.PENDING  # type: ignore[union-attr]

    # 非法取值被拒绝, 不改审核.
    assert (await client.patch("config", json={"video_info": {"duration_tolerance_percent": -1}})).status_code == 422
    assert (await client.patch("config", json={"video_info": {"probe_concurrency": 0}})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_duration_review_listed_and_resolvable(client: AsyncClient, repo: Repository) -> None:
    media_id = await _film(repo, "CCC-001", 100, 130)
    await check_durations(repo, VideoInfoConfig())
    body = (await client.get("identity-reviews", params={"status": "pending"})).json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["verdict"] == "duration"
    assert item["reason"] == "片长不符：标称 100 分 / 实际 130 分"
    assert item["file_duration"] == 7800
    assert item["differences"] == [{"field": "runtime", "nfo": 100, "online": 130}]
    assert item["media_file_id"] == media_id

    resolved = await client.post(f"identity-reviews/{item['id']}/resolve", json={"action": "same"})
    assert resolved.status_code == 200
    assert (
        await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)
    ).resolution is IdentityResolution.CONFIRMED  # type: ignore[union-attr]
    # 确认过的不会被再次核对改回待审.
    await check_durations(repo, VideoInfoConfig())
    assert (
        await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)
    ).status is IdentityReviewStatus.RESOLVED  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="function")
async def test_submit_video_info_backfill(client: AsyncClient, stop_worker: None, repo: Repository) -> None:
    lib = await repo.create_library(name="t", path="/t")
    assert lib.id is not None
    response = await client.post("tasks", json={"type": "video_info_backfill", "library_id": lib.id})
    assert response.status_code == 202, response.text
    task = await repo.get_task(response.json()["id"])
    assert task is not None and task.type is TaskType.VIDEO_INFO_BACKFILL
    assert task.payload == {"library_id": lib.id}
    bare = await client.post("tasks", json={"type": "video_info_backfill"})
    assert bare.status_code == 202


@pytest.mark.asyncio(loop_scope="function")
async def test_confirm_via_api_organizes_whole_copy(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    from amane.db.models import MediaFileStatus, TaskType

    lib = await repo.create_library(name="t", path=str(tmp_path), auto_organize=True)
    meta = await repo.upsert_metadata(number="LLL-001", runtime=120)
    assert lib.id is not None and meta.id is not None
    ids = []
    for index in (1, 2):
        media = await repo.create_media_file(
            lib.id,
            path=str(tmp_path / f"LLL-001-cd{index}.mp4"),
            metadata_id=meta.id,
            duration=30 * 60.0,
            status=MediaFileStatus.SCRAPED,
        )
        assert media.id is not None
        ids.append(media.id)
    await check_durations(repo, VideoInfoConfig())
    review = await repo.get_identity_review_by_media(ids[0], IdentityReviewKind.DURATION)
    assert review is not None
    response = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "same"})
    assert response.status_code == 200
    assert len(response.json()["organize_task_ids"]) == 1
    tasks = await repo.list_tasks(task_types=[TaskType.ORGANIZE])
    assert tasks[0].payload["media_file_ids"] == sorted(ids)


@pytest.mark.asyncio(loop_scope="function")
async def test_shutdown_cancels_running_duration_recheck(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    started = asyncio.Event()

    async def slow(*_args: object, **_kwargs: object) -> None:
        started.set()
        await asyncio.sleep(60)

    monkeypatch.setattr("amane.app.runtime.check_durations", slow)
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        runtime.config.update({"video_info": {"duration_tolerance_percent": 20}})
        assert runtime.schedule_duration_recheck() is True
        await asyncio.wait_for(started.wait(), 5)
        task = runtime._duration_task
        assert task is not None and not task.done()
    assert task.done() and task.cancelled()
