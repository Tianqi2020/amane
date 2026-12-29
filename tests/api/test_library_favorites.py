"""(fork) 片库与演员页的「只看收藏」(favorite 参数) 与片库「系列」页签 (/series-shelf)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import FacetKind, SavedQueryEntity

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


async def _films(repo: Repository, *numbers: str) -> dict[str, int]:
    ids: dict[str, int] = {}
    for number in numbers:
        item = await repo.upsert_metadata(number=number, actors=[f"演员{number}"])
        assert item.id is not None
        ids[number] = item.id
    return ids


async def _tag(repo: Repository, name: str, ids: list[int]) -> int:
    (tag,), _created = await repo.ensure_user_tags([name])
    assert tag.id is not None
    await repo.apply_metadata_user_tags(ids, [tag.id], action="attach")
    return tag.id


class TestMetadataFavoriteOnly:
    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            pytest.param({}, {"FAV-1", "FAV-2", "FAV-3"}, id="off-lists-all"),
            pytest.param({"favorite": "false"}, {"FAV-1", "FAV-2", "FAV-3"}, id="false-lists-all"),
            pytest.param({"favorite": "true"}, {"FAV-1", "FAV-2"}, id="favorites"),
            pytest.param({"favorite": "true", "search": "FAV-2"}, {"FAV-2"}, id="and-keyword"),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_filter(
        self, client: AsyncClient, repo: Repository, params: dict[str, str], expected: set[str]
    ) -> None:
        ids = await _films(repo, "FAV-1", "FAV-2", "FAV-3")
        resp = await client.post("metadata/batch", json={"ids": [ids["FAV-1"], ids["FAV-2"]], "action": "favorite"})
        assert resp.status_code == 200

        listing = await client.get("metadata", params={**params, "limit": 50})

        assert listing.status_code == 200
        assert {item["number"] for item in listing.json()["items"]} == expected
        assert listing.json()["total"] == len(expected)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_no_favorite_tag_yet_is_empty(self, client: AsyncClient, repo: Repository) -> None:
        await _films(repo, "FAV-1")

        listing = await client.get("metadata", params={"favorite": "true"})

        assert listing.status_code == 200
        assert (listing.json()["items"], listing.json()["total"]) == ([], 0)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_and_user_tags_match_any(self, client: AsyncClient, repo: Repository) -> None:
        """只看收藏与用户标签的「任一」匹配是 AND 关系: 收藏不被并进用户标签组."""
        ids = await _films(repo, "FAV-1", "FAV-2", "FAV-3")
        await client.post("metadata/batch", json={"ids": [ids["FAV-1"], ids["FAV-2"]], "action": "favorite"})
        wanted = await _tag(repo, "想看", [ids["FAV-2"], ids["FAV-3"]])
        other = await _tag(repo, "已看", [ids["FAV-3"]])

        listing = await client.get(
            "metadata",
            params={"favorite": "true", "user_tag_id": [wanted, other], "match_any": "user_tag"},
        )

        assert [item["number"] for item in listing.json()["items"]] == ["FAV-2"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_and_saved_query(self, client: AsyncClient, repo: Repository) -> None:
        ids = await _films(repo, "FAV-1", "FAV-2", "FAV-3")
        await client.post("metadata/batch", json={"ids": [ids["FAV-1"], ids["FAV-2"]], "action": "favorite"})
        session = await repo.create_agent_session(title="t")
        assert session.id is not None
        saved = await repo.create_saved_query(
            name="两部",
            sql=f"SELECT id FROM metadata WHERE id IN ({ids['FAV-2']}, {ids['FAV-3']})",
            entity=SavedQueryEntity.METADATA,
            session_id=session.id,
        )

        listing = await client.get("metadata", params={"favorite": "true", "saved_query_id": saved.id})

        assert [item["number"] for item in listing.json()["items"]] == ["FAV-2"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_follows_configured_name(self, client: AsyncClient, repo: Repository) -> None:
        """收藏标签按当前配置的名字解析: 改名后旧标签上的影片不再算收藏."""
        ids = await _films(repo, "FAV-1", "FAV-2")
        await client.post("metadata/batch", json={"ids": [ids["FAV-1"]], "action": "favorite"})
        await client.patch("config", json={"feature_tags": {"favorite": "红心"}})
        await client.post("metadata/batch", json={"ids": [ids["FAV-2"]], "action": "favorite"})

        listing = await client.get("metadata", params={"favorite": "true"})

        assert [item["number"] for item in listing.json()["items"]] == ["FAV-2"]

    @pytest.mark.parametrize("value", ["maybe", "2"])
    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejects_non_boolean(self, client: AsyncClient, value: str) -> None:
        assert (await client.get("metadata", params={"favorite": value})).status_code == 422


class TestActorsFavoriteOnly:
    @pytest.mark.parametrize(
        ("params", "expected"),
        [
            pytest.param({}, {"演员FAV-1", "演员FAV-2"}, id="off-lists-all"),
            pytest.param({"favorite": "true"}, {"演员FAV-1"}, id="favorites"),
            pytest.param({"favorite": "true", "search": "FAV-2"}, set(), id="and-keyword"),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_filter(
        self, client: AsyncClient, repo: Repository, params: dict[str, str], expected: set[str]
    ) -> None:
        await _films(repo, "FAV-1", "FAV-2")
        actors, _total = await repo.list_facets(FacetKind.ACTOR, search="演员FAV-1")
        resp = await client.post("actors/batch", json={"ids": [actors[0].id], "action": "favorite"})
        assert resp.status_code == 200

        listing = await client.get("actors", params={**params, "limit": 50})

        assert listing.status_code == 200
        assert {item["name"] for item in listing.json()["items"]} == expected
        assert listing.json()["total"] == len(expected)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_movie_favorites_are_not_actor_favorites(self, client: AsyncClient, repo: Repository) -> None:
        """影片与演员共用收藏标签名, 但只看收藏的演员不把收藏的影片 id 当演员 id."""
        ids = await _films(repo, "FAV-1")
        await client.post("metadata/batch", json={"ids": [ids["FAV-1"]], "action": "favorite"})

        listing = await client.get("actors", params={"favorite": "true"})

        assert listing.json()["items"] == []
        assert listing.json()["total"] == 0


class TestSeriesShelfHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_lists_rows(self, client: AsyncClient, repo: Repository) -> None:
        await repo.upsert_metadata(number="SS-001", series="旅の記録", release="2023-02-01", studio="Studio A")
        latest = await repo.upsert_metadata(number="SS-002", series="旅の記録", release="2025-06-01", studio="Studio A")
        await repo.upsert_metadata(number="SS-003", series="温泉", release="2021-10-01")
        series, _total = await repo.list_facets(FacetKind.SERIES, search="温泉")
        await repo.set_facets_favorite(FacetKind.SERIES, [series[0].id], True)

        everything = (await client.get("series-shelf")).json()
        favorites = (await client.get("series-shelf", params={"favorite": "true"})).json()
        searched = (await client.get("series-shelf", params={"search": "  旅  "})).json()
        blank = (await client.get("series-shelf", params={"search": "   "})).json()

        assert everything["total"] == 2
        assert everything["items"][0] == {
            "id": everything["items"][0]["id"],
            "name": "旅の記録",
            "is_favorite": False,
            "count": 2,
            "total_works": None,
            "owned_works": None,
            "release_first": "2023-02-01",
            "release_last": "2025-06-01",
            "studio": "Studio A",
            "latest_id": latest.id,
            "latest_number": "SS-002",
        }
        assert [item["name"] for item in favorites["items"]] == ["温泉"]
        assert [item["name"] for item in searched["items"]] == ["旅の記録"]
        assert blank["total"] == 2

    @pytest.mark.parametrize(
        "params",
        [
            pytest.param({"limit": 0}, id="limit-zero"),
            pytest.param({"limit": 201}, id="limit-too-big"),
            pytest.param({"offset": -1}, id="negative-offset"),
            pytest.param({"sort_by": "release"}, id="unknown-sort"),
            pytest.param({"order": "up"}, id="unknown-order"),
            pytest.param({"favorite": "maybe"}, id="non-boolean-favorite"),
        ],
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejects_bad_params(self, client: AsyncClient, params: dict[str, str | int]) -> None:
        assert (await client.get("series-shelf", params=params)).status_code == 422
