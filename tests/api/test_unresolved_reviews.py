"""/reviews: 落盘前确认的汇总、封面待审的处理、演员字段待审的确认."""

from typing import TYPE_CHECKING

import pytest
from sqlmodel import col, select

from amane.db.models import (
    Actor,
    ActorFieldReviewKind,
    ImageReviewKind,
    MediaFileStatus,
    NfoFieldReview,
    NfoReviewStatus,
    UnresolvedKind,
)
from amane.db.repos import ActorFieldReviewDraft, ImageFinding
from amane.enums import MetadataField

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _film(repo: Repository, number: str, **fields) -> int:
    meta = await repo.upsert_metadata(number=number, **fields)
    assert meta.id is not None
    return meta.id


@pytest.mark.asyncio(loop_scope="function")
async def test_unresolved_list_and_summary(client: AsyncClient, repo: Repository) -> None:
    a = await _film(repo, "AAA-001", actors=["甲"])
    b = await _film(repo, "AAA-002")
    c = await _film(repo, "AAA-003")
    lib = await repo.create_library(name="l", path="/l")
    assert lib.id is not None
    for number, meta_id in (("AAA-001", a), ("AAA-002", b), ("AAA-003", c)):
        await repo.create_media_file(
            lib.id, path=f"/l/{number}.mp4", number=number, status=MediaFileStatus.SCRAPED, metadata_id=meta_id
        )
    await repo.replace_nfo_reviews(
        a,
        [
            NfoFieldReview(
                metadata_id=0,
                field=MetadataField.TITLE,
                status=NfoReviewStatus.PENDING,
                nfo_value="x",
                online_value="y",
            )
        ],
    )
    await repo.replace_image_reviews(
        a,
        [ImageFinding(ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "u", "site": "dmm", "role": "primary"}])],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    body = (await client.get("reviews/unresolved")).json()
    assert body["summary"]["blocked_films"] == 1 and body["summary"]["ready_films"] == 2
    assert body["summary"]["by_kind"] == {"nfo_field": 1, "image": 1}
    assert set(body["summary"]["gate_kinds"]) == {k.value for k in UnresolvedKind}
    assert body["total"] == 1
    film = body["films"][0]
    assert (film["number"], film["metadata_id"]) == ("AAA-001", a)
    assert {(i["kind"], i["tab"]) for i in film["items"]} == {("nfo_field", "nfo"), ("image", "images")}
    assert all(i["ref_id"] is not None for i in film["items"])


@pytest.mark.asyncio(loop_scope="function")
async def test_image_review_choose_locks_cover(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-001", thumb_urls=["http://a/1.jpg", "http://b/2.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [
            ImageFinding(
                ImageReviewKind.COVER_MISMATCH,
                "差别大",
                [
                    {"url": "http://a/1.jpg", "site": "a", "role": "primary", "distance": 0},
                    {"url": "http://b/2.jpg", "site": "b", "role": "other", "distance": 40},
                ],
            )
        ],
        checked=[ImageReviewKind.COVER_MISMATCH],
    )
    listing = (await client.get("reviews/images")).json()
    assert listing["total"] == 1 and listing["items"][0]["number"] == "IMG-001"
    review_id = listing["items"][0]["id"]

    assert (await client.post(f"reviews/images/{review_id}/resolve", json={"action": "choose"})).status_code == 422
    resp = await client.post(f"reviews/images/{review_id}/resolve", json={"action": "choose", "url": "http://x/9.jpg"})
    assert resp.status_code == 422
    resp = await client.post(f"reviews/images/{review_id}/resolve", json={"action": "choose", "url": "http://b/2.jpg"})
    assert resp.status_code == 200 and resp.json()["resolution"] == "chosen"
    after = await repo.get_metadata(meta.id)
    assert after is not None
    assert after.thumb_urls == ["http://b/2.jpg", "http://a/1.jpg"] and "thumb_urls" in after.locked_fields
    # 结案后不再出现在待审里, 重复处理 409.
    assert (await client.get("reviews/images")).json()["total"] == 0
    assert (await client.post(f"reviews/images/{review_id}/resolve", json={"action": "keep"})).status_code == 409
    assert (await client.get("reviews/unresolved")).json()["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_image_review_keep_and_missing(client: AsyncClient, repo: Repository) -> None:
    meta = await repo.upsert_metadata(number="IMG-002", thumb_urls=["http://a/1.jpg"])
    assert meta.id is not None
    await repo.replace_image_reviews(
        meta.id,
        [
            ImageFinding(
                ImageReviewKind.LOW_RESOLUTION, "低清", [{"url": "http://a/1.jpg", "site": "a", "role": "primary"}]
            )
        ],
        checked=[ImageReviewKind.LOW_RESOLUTION],
    )
    review_id = (await client.get("reviews/images")).json()["items"][0]["id"]
    resp = await client.post(f"reviews/images/{review_id}/resolve", json={"action": "keep"})
    assert resp.status_code == 200 and resp.json()["resolution"] == "kept"
    after = await repo.get_metadata(meta.id)
    assert after is not None and "thumb_urls" not in after.locked_fields
    assert (await client.post("reviews/images/9999/resolve", json={"action": "keep"})).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_actor_field_resolve(client: AsyncClient, repo: Repository) -> None:
    await _film(repo, "AAA-001", actors=["甲"])
    async with repo._session() as session:
        actor_id = (await session.exec(select(Actor.id).where(col(Actor.name) == "甲"))).one()
    assert actor_id is not None
    await repo.replace_actor_field_reviews(
        actor_id,
        [ActorFieldReviewDraft("birthday", ActorFieldReviewKind.CONFLICT, {"1990-01-01": ["a"]}, None, "分歧")],
    )
    body = (await client.get("reviews/unresolved")).json()
    item = body["films"][0]["items"][0]
    assert item["kind"] == "actor_field"
    resp = await client.post(f"reviews/actor-field/{item['ref_id']}/resolve")
    assert resp.status_code == 200 and resp.json()["status"] == "resolved"
    assert (await client.get("reviews/unresolved")).json()["total"] == 0
    assert (await client.post("reviews/actor-field/9999/resolve")).status_code == 404
