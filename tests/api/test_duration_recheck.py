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
    assert item["differences"] == [{"field": "runtime", "nfo": 100, "online": 130, "site": None}]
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


async def _three_parts(repo: Repository, root: Path, number: str) -> list[int]:
    """标称 120 分、三段各 30 分: 片长不符, 审核挂在 cd1 上."""
    from amane.db.models import MediaFileStatus

    lib = await repo.create_library(name=f"lib-{number}", path=str(root))
    meta = await repo.upsert_metadata(number=number, runtime=120)
    assert lib.id is not None and meta.id is not None
    ids = []
    for index in (1, 2, 3):
        media = await repo.create_media_file(
            lib.id,
            path=str(root / f"{number}-cd{index}.mp4"),
            metadata_id=meta.id,
            duration=30 * 60.0,
            status=MediaFileStatus.SCRAPED,
        )
        assert media.id is not None
        ids.append(media.id)
    await check_durations(repo, VideoInfoConfig())
    assert await repo.get_identity_review_by_media(ids[0], IdentityReviewKind.DURATION) is not None
    return ids


async def _assert_rest_held(repo: Repository, removed: int, rest: list[int]) -> None:
    from amane.handlers.identity import identity_gate

    assert await repo.get_identity_review_by_media(removed, IdentityReviewKind.DURATION) is None  # 外键级联删了
    for media_id in rest:
        media = await repo.get_media_file(media_id)
        assert media is not None and await identity_gate(repo, media) is not None


@pytest.mark.asyncio(loop_scope="function")
async def test_api_delete_rechecks_remaining_parts(client: AsyncClient, repo: Repository, tmp_path: Path) -> None:
    """API 的仓储与生产同一个引擎 (外键开着): 单个删除与批量删除挂审核的 cd1 后, cd2 / cd3 仍被拦."""
    async with repo._session() as session:  # 夹具与生产同一套引擎设置
        assert (await (await session.connection()).exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1
    single = await _three_parts(repo, tmp_path / "a", "DEL-001")
    assert (await client.delete(f"media/{single[0]}")).status_code == 204
    await _assert_rest_held(repo, single[0], single[1:])

    batch = await _three_parts(repo, tmp_path / "b", "DEL-002")
    response = await client.post("media/batch/delete", json={"ids": [batch[0], 99999]})
    assert response.status_code == 200 and response.json() == {"deleted": 1, "missing": 1}
    await _assert_rest_held(repo, batch[0], batch[1:])


@pytest.mark.asyncio(loop_scope="function")
async def test_confirm_returns_organize_to_holding_group(
    client: AsyncClient, stop_worker: None, repo: Repository, tmp_path: Path
) -> None:
    """确认片长不符后补排的整理回到拦下它的任务分组, 是自动整理 (已整理过的执行时跳过)."""
    from amane.db.models import MediaFileStatus, TaskGroupKind
    from amane.db.task_group_context import current_group_id

    lib = await repo.create_library(name="t", path=str(tmp_path), auto_organize=True)
    meta = await repo.upsert_metadata(number="GRP-001", runtime=120)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id,
        path=str(tmp_path / "GRP-001.mp4"),
        metadata_id=meta.id,
        duration=30 * 60.0,
        status=MediaFileStatus.SCRAPED,
    )
    assert media.id is not None
    group = await repo.create_task_group(TaskGroupKind.SUBMIT)
    token = current_group_id.set(group.id)
    try:
        await check_durations(repo, VideoInfoConfig())
    finally:
        current_group_id.reset(token)
    review = await repo.get_identity_review_by_media(media.id, IdentityReviewKind.DURATION)
    assert review is not None and review.group_id == group.id
    response = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "same"})
    assert response.status_code == 200
    (task_id,) = response.json()["organize_task_ids"]
    task = await repo.get_task(task_id)
    assert task is not None and task.group_id == group.id
    assert task.payload["media_file_ids"] == [media.id] and task.payload["skip_organized"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_confirm_without_auto_organize_queues_nothing(
    client: AsyncClient, repo: Repository, tmp_path: Path
) -> None:
    """Q130 同类: 库没开自动整理时, 确认片长不符只记下结论、提示可以去整理, 不替用户排整理 (整理只由用户本人发起)."""
    from amane.db.models import MediaFileStatus, TaskType

    lib = await repo.create_library(name="t", path=str(tmp_path), auto_organize=False)
    meta = await repo.upsert_metadata(number="LLL-002", runtime=120)
    assert lib.id is not None and meta.id is not None
    media = await repo.create_media_file(
        lib.id,
        path=str(tmp_path / "LLL-002.mp4"),
        metadata_id=meta.id,
        duration=60 * 60.0,
        status=MediaFileStatus.SCRAPED,
    )
    assert media.id is not None
    await check_durations(repo, VideoInfoConfig())
    review = await repo.get_identity_review_by_media(media.id, IdentityReviewKind.DURATION)
    assert review is not None

    response = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "same"})

    assert response.status_code == 200
    assert response.json()["organize_task_ids"] == []
    assert response.json()["organize_ready"] is True
    assert not await repo.list_tasks(task_types=[TaskType.ORGANIZE])
    assert (
        await repo.get_identity_review_by_media(media.id, IdentityReviewKind.DURATION)
    ).resolution is IdentityResolution.CONFIRMED  # type: ignore[union-attr]


@pytest.mark.asyncio(loop_scope="function")
async def test_confirm_records_user_note_in_lineage(client: AsyncClient, repo: Repository, app: FastAPI) -> None:
    """确认片长不符时用户的说明 (``note``) 记进第二层, ``decided_by`` 记服务端判定的操作者 (界面 ``ui``); 不排重刮."""
    from amane.db.models import TaskType
    from amane.lineage.store import JUDGMENTS

    media_id = await _film(repo, "CCC-002", 100, 130)
    await check_durations(repo, VideoInfoConfig())
    review = await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)
    assert review is not None
    store = app.state.runtime.lineage_store

    response = await client.post(
        f"identity-reviews/{review.id}/resolve",
        json={"action": "same", "note": "用户原话: 确认是同一部"},
        headers={"Origin": "http://test"},
    )

    assert response.status_code == 200
    current = await store.rows(JUDGMENTS, {"number": "CCC-002"})
    assert [(r["decided_by"], r["witness_decision"], r["review_id"], r["note"]) for r in current] == [
        ("ui", "user_same", review.id, "用户原话: 确认是同一部")
    ]
    assert not await repo.list_tasks(task_types=[TaskType.SCRAPE])


@pytest.mark.asyncio(loop_scope="function")
async def test_note_is_length_limited(client: AsyncClient, repo: Repository) -> None:
    media_id = await _film(repo, "CCC-003", 100, 130)
    await check_durations(repo, VideoInfoConfig())
    review = await repo.get_identity_review_by_media(media_id, IdentityReviewKind.DURATION)
    assert review is not None
    resp = await client.post(f"identity-reviews/{review.id}/resolve", json={"action": "same", "note": "x" * 501})
    assert resp.status_code == 422
