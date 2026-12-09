"""/identity-reviews: 列表与确认."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import IdentityResolution, IdentityReviewStatus, IdentityVerdict, TaskType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NUMBER = "AIAV-001"


async def _seed(repo: Repository, *, auto_organize: bool) -> tuple[int, int]:
    meta = await repo.upsert_metadata(NUMBER, title="标题")
    library = await repo.create_library(name="lib", path="/lib", auto_organize=auto_organize)
    assert meta.id is not None and library.id is not None
    media = await repo.create_media_file(library.id, path=f"/lib/{NUMBER}.mp4", metadata_id=meta.id, number=NUMBER)
    assert media.id is not None
    review = await repo.hold_identity(
        media.id,
        meta.id,
        verdict=IdentityVerdict.NO,
        confidence=0.8,
        reason="演员不同",
        file_duration=6000,
        difference_reasons=["actors_disjoint"],
        differences=[{"field": "actors", "nfo": ["甲"], "online": ["乙"]}],
    )
    assert review.id is not None
    return review.id, media.id


@pytest.mark.asyncio(loop_scope="function")
async def test_list(client: AsyncClient, repo: Repository) -> None:
    await _seed(repo, auto_organize=False)
    body = (await client.get("identity-reviews", params={"status": "pending"})).json()
    assert body["total"] == 1
    item = body["items"][0]
    assert (item["number"], item["verdict"], item["confidence"], item["reason"]) == (NUMBER, "no", 0.8, "演员不同")
    assert item["path"].endswith(f"{NUMBER}.mp4") and item["file_duration"] == 6000
    assert item["differences"] == [{"field": "actors", "nfo": ["甲"], "online": ["乙"], "site": None}]
    assert (await client.get("identity-reviews", params={"status": "resolved"})).json()["total"] == 0
    assert (await client.get("identity-reviews", params={"status": "bogus"})).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_same_queues_organize_when_library_auto_organizes(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    review_id, media_id = await _seed(repo, auto_organize=True)
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["review"]["status"], body["review"]["resolution"]) == ("resolved", "confirmed")
    [task_id] = body["organize_task_ids"]
    task = await repo.get_task(task_id)
    assert task is not None and task.type is TaskType.ORGANIZE
    assert task.payload["media_file_ids"] == [media_id]
    review = await repo.get_identity_review(review_id)
    assert review is not None
    assert (review.status, review.resolution) == (IdentityReviewStatus.RESOLVED, IdentityResolution.CONFIRMED)


@pytest.mark.asyncio(loop_scope="function")
async def test_same_without_auto_organize_queues_nothing(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    review_id, _ = await _seed(repo, auto_organize=False)
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})
    assert resp.status_code == 200
    assert resp.json()["organize_task_ids"] == []


@pytest.mark.asyncio(loop_scope="function")
async def test_resolve_errors(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    assert (await client.post("identity-reviews/999/resolve", json={"action": "same"})).status_code == 404
    review_id, _ = await _seed(repo, auto_organize=False)
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "nope"})).status_code == 422
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})).status_code == 200
    assert (await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})).status_code == 409


@pytest.mark.asyncio(loop_scope="function")
async def test_same_reuses_queued_organize(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    from amane.handlers import OrganizePayload

    review_id, media_id = await _seed(repo, auto_organize=True)
    media = await repo.get_media_file(media_id)
    assert media is not None
    queued = await repo.create_task(
        TaskType.ORGANIZE, OrganizePayload(library_id=media.library_id, media_file_ids=[media_id])
    )
    resp = await client.post(f"identity-reviews/{review_id}/resolve", json={"action": "same"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["organize_task_ids"] == [queued.id]
    assert len(await repo.list_tasks(task_types=[TaskType.ORGANIZE])) == 1
