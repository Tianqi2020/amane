"""(fork) 「重做失败项」接口: 只重做没做成的部分, 只能点一次."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from amane.config import HotSettings
from amane.db.models import RESULT_REDO_KEY, FacetKind, TaskType
from amane.db.repo_types import FacetRename
from amane.handlers import NfoFieldSyncHandler, NfoFieldSyncPayload, nfo_field_sync
from amane.media.nfo_marks import FileMarksNfoOutcome, FileMarksNfoResult


@pytest.mark.asyncio(loop_scope="function")
async def test_redo_failed_items_queues_only_the_failed_part(client: AsyncClient, app: FastAPI) -> None:
    runtime = app.state.runtime
    runtime.worker.retire()  # 只暂停的话, 已经在认领的那一次会把下面的任务拿走
    await runtime.worker.wait_stopped()
    task = await runtime.repo.create_task(TaskType.ACTOR_SCRAPE, {"actor_id": 1})
    assert await runtime.repo.claim_next_task() is not None
    only = {"actor_id": 1, "only_sites": ["wikipedia"]}
    await runtime.repo.complete_task_with_followups(task.id, {RESULT_REDO_KEY: only}, [])

    response = await client.post(f"tasks/{task.id}/redo-failed")
    assert response.status_code == 202, response.text
    created = await runtime.repo.get_task(response.json()["id"])
    assert created is not None and created.id != task.id and created.payload == only
    assert (await client.post(f"tasks/{task.id}/redo-failed")).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_redo_failed_items_never_organizes(
    client: AsyncClient, app: FastAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """改名时勾过「同时按模板整理」: 第一次照排, 「重做失败项」不再排 (整理只由用户本人发起)."""
    runtime = app.state.runtime
    runtime.worker.retire()
    await runtime.worker.wait_stopped()
    repo = runtime.repo
    library = await repo.create_library(name="lib", path=str(tmp_path))
    meta = await repo.upsert_metadata("NFS-050", studio="旧片商")
    video = tmp_path / "旧片商" / "NFS-050" / "NFS-050.mp4"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"v")

    async def unwritable(*_: object, **__: object) -> FileMarksNfoResult:
        return FileMarksNfoResult(outcome=FileMarksNfoOutcome.FAILED, reason="写不进")

    monkeypatch.setattr(nfo_field_sync, "patch_nfo_facet_renames", unwritable)
    await repo.create_media_file(library.id, path=str(video), metadata_id=meta.id, number="NFS-050")
    sync = NfoFieldSyncPayload(
        renames=[FacetRename(kind=FacetKind.STUDIO, old="旧片商", new="新片商")],
        metadata_ids=[meta.id],
        reorganize=True,
    )
    handler = NfoFieldSyncHandler(repo, HotSettings())
    first = await handler.handle(sync)
    assert [f.task_type for f in first.followups] == [TaskType.ORGANIZE]
    assert first.retry is not None and first.retry.payload is not None

    task = await repo.create_task(TaskType.NFO_FIELD_SYNC, sync.model_dump(mode="json"))
    assert await repo.claim_next_task() is not None
    await repo.complete_task_with_followups(task.id, {RESULT_REDO_KEY: first.retry.payload}, [])
    response = await client.post(f"tasks/{task.id}/redo-failed")

    assert response.status_code == 202, response.text
    created = await repo.get_task(response.json()["id"])
    assert created is not None and created.payload == {**first.retry.payload, "reorganize": False}
    again = await handler.handle(NfoFieldSyncPayload.model_validate(created.payload))
    assert again.followups == []


@pytest.mark.asyncio(loop_scope="function")
async def test_redo_of_missing_images_fetches_them_now(client: AsyncClient, app: FastAPI) -> None:
    """用户点「重做失败项」重做图片: 不等再试间隔."""
    runtime = app.state.runtime
    runtime.worker.retire()
    await runtime.worker.wait_stopped()
    task = await runtime.repo.create_task(TaskType.SCRAPE, {"number": "RDI-001"})
    assert await runtime.repo.claim_next_task() is not None
    only = {"number": "RDI-001", "parts": ["images"], "no_organize": True}
    await runtime.repo.complete_task_with_followups(task.id, {RESULT_REDO_KEY: only}, [])

    response = await client.post(f"tasks/{task.id}/redo-failed")

    assert response.status_code == 202, response.text
    created = await runtime.repo.get_task(response.json()["id"])
    assert created is not None and created.payload == {**only, "refetch_images": True}
