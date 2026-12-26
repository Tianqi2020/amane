"""(fork) 批量收藏、批量改性别之后撤销: 只撤这一步改过的."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.api.support.undo_header import UNDO_BATCH_HEADER
from amane.config import HotSettings
from amane.db.models import ActorGender, FacetKind

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repo_types import UserTagScope
    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio


async def _favorites(repo: Repository, ids: list[int], scope: UserTagScope = "metadata") -> list[bool]:
    tag = await repo.find_user_tag(HotSettings().feature_tags.favorite)
    assert tag is not None and tag.id is not None
    marked = await repo.list_user_tag_marked_ids(user_tag_id=tag.id, entity_ids=ids, scope=scope)
    return [i in marked for i in ids]


async def test_undoing_a_batch_favorite_keeps_what_was_already_favorite(client: AsyncClient, repo: Repository) -> None:
    first = await repo.upsert_metadata(number="BU-001")
    second = await repo.upsert_metadata(number="BU-002")
    assert first.id is not None and second.id is not None
    ids = [first.id, second.id]
    await client.post("metadata/batch", json={"ids": [first.id], "action": "favorite"})

    done = await client.post("metadata/batch", json={"ids": ids, "action": "favorite"})
    assert done.json()["changed"] == 1
    assert await _favorites(repo, ids) == [True, True]

    restored = await client.post(f"undo/batch/{done.headers[UNDO_BATCH_HEADER]}/restore")

    assert restored.status_code == 200, restored.text
    assert await _favorites(repo, ids) == [True, False]


async def test_undoing_a_batch_unfavorite_brings_the_marks_back(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(number="BU-003", actors=["甲", "乙"])
    people = [a["id"] for a in (await client.get("actors")).json()["items"]]
    await client.post("actors/batch", json={"ids": people, "action": "favorite"})

    done = await client.post("actors/batch", json={"ids": people, "action": "unfavorite"})
    await client.post(f"undo/batch/{done.headers[UNDO_BATCH_HEADER]}/restore")

    assert await _favorites(repo, people, "actor") == [True, True]


async def test_nothing_changed_leaves_no_record(client: AsyncClient, repo: Repository) -> None:
    film = await repo.upsert_metadata(number="BU-004")
    done = await client.post("metadata/batch", json={"ids": [film.id], "action": "unfavorite"})
    assert UNDO_BATCH_HEADER not in done.headers
    assert (await client.get("undo")).json()["total"] == 0


async def test_undoing_a_batch_gender_restores_value_and_lock(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(number="BU-005", actors=["丙"])
    [person] = (await client.get("actors")).json()["items"]
    before = await repo.get_actor(person["id"])
    assert before is not None

    done = await client.post("actors/batch/gender", json={"ids": [person["id"]], "gender": "male"})
    await client.post(f"undo/batch/{done.headers[UNDO_BATCH_HEADER]}/restore")

    after = await repo.get_actor(person["id"])
    assert after is not None
    assert (after.gender, after.locked_fields, after.field_sources) == (
        before.gender,
        before.locked_fields,
        before.field_sources,
    )
    assert after.gender is not ActorGender.MALE


async def test_undoing_a_batch_facet_favorite_keeps_earlier_ones(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata(number="BU-006", studio="甲社")
    await repo.upsert_metadata(number="BU-007", studio="乙社")
    studios = {s["name"]: s["id"] for s in (await client.get("facets/studio")).json()["items"]}
    await repo.set_facets_favorite(FacetKind.STUDIO, [studios["甲社"]], is_favorite=True)

    done = await client.post("facets/studio/batch", json={"facet_ids": list(studios.values()), "action": "favorite"})
    await client.post(f"undo/batch/{done.headers[UNDO_BATCH_HEADER]}/restore")

    marks = {s["name"]: s["is_favorite"] for s in (await client.get("facets/studio")).json()["items"]}
    assert marks == {"甲社": True, "乙社": False}
