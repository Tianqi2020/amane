"""/media HTTP 接线: 状态码、JSON 形状、422. 列表筛选见 tests/db/test_repository.py."""

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest_asyncio.fixture(autouse=True)
async def _seed_library(repo: Repository) -> None:
    """FK 约束要求归属库存在; 这些测试以 library_id=1 创建 MediaFile."""
    if await repo.get_library(1) is None:
        await repo.create_library(name="default", path="/")


class TestMediaHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_get_update_delete(self, client: AsyncClient, repo: Repository):
        empty = await client.get("media")
        assert empty.status_code == 200
        assert empty.json()["items"] == []
        assert empty.json()["total"] == 0
        assert (await client.get("media?definition=not-a-def")).status_code == 422

        media = await repo.create_media_file(
            library_id=1, path="/video/MIDV-001-C.mp4", number="XYZ-001", size=42, has_external_subtitle=True
        )
        listed = await client.get("media?search=MIDV-001")
        assert listed.status_code == 200
        item = listed.json()["items"][0]
        assert item["has_subtitle"] is True
        assert item["mosaic"] is None
        assert item["size"] == 42

        legacy = await repo.create_media_file(library_id=1, path="/video/MIDV-002-HD.mp4", number="XYZ-002")
        for value in ("720p", "HD"):
            filtered = await client.get("media", params={"definition": value})
            assert [item["id"] for item in filtered.json()["items"]] == [legacy.id]

        got = await client.get(f"media/{media.id}")
        assert got.status_code == 200
        assert got.json()["number"] == "XYZ-001"
        assert (await client.get("media/9999")).status_code == 404

        patched = await client.patch(f"media/{media.id}", json={"number": "NEW-001", "status": "scraped"})
        assert patched.status_code == 200
        assert patched.json()["number"] == "NEW-001"
        assert patched.json()["status"] == "scraped"
        assert patched.json()["size"] == 42
        same_path = await client.patch(f"media/{media.id}", json={"path": media.path})
        assert same_path.status_code == 200
        assert same_path.json()["size"] == 42
        meta = await repo.upsert_metadata(number="ABC-123")
        moved = await client.patch(f"media/{media.id}", json={"path": "/new/location/x.mp4", "metadata_id": meta.id})
        assert moved.json()["path"] == "/new/location/x.mp4"
        assert moved.json()["metadata_id"] == meta.id
        assert moved.json()["size"] is None
        extra = await client.patch(f"media/{media.id}", json={"number": "NEW", "unknown_field": "should_be_ignored"})
        assert extra.status_code == 200
        assert extra.json()["number"] == "NEW"
        assert (await client.patch("media/9999", json={"number": "X"})).status_code == 404
        assert (await client.patch(f"media/{media.id}", json={})).status_code == 422
        for bad in ({"status": "invalid_status"}, {"number": 12345}):
            assert (await client.patch(f"media/{media.id}", json=bad)).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("new_path", "kept"),
        [
            pytest.param("/video/OTHER.mp4", False, id="换了文件: 大小与实测值作废"),
            pytest.param("/video/A-1.mp4", True, id="同一路径: 保留"),
            pytest.param(None, True, id="不改路径: 保留"),
        ],
    )
    async def test_patch_path_clears_measurements(
        self, client: AsyncClient, repo: Repository, new_path: str | None, kept: bool
    ):
        media = await repo.create_media_file(
            library_id=1,
            path="/video/A-1.mp4",
            size=42,
            video_width=1920,
            video_height=1080,
            video_frame_rate=29.97,
        )
        body = {"number": "A-1"} if new_path is None else {"path": new_path}

        resp = await client.patch(f"media/{media.id}", json=body)

        assert resp.status_code == 200
        item = resp.json()
        assert (item["size"], item["video_width"], item["video_height"], item["video_frame_rate"]) == (
            (42, 1920, 1080, 29.97) if kept else (None, None, None, None)
        )
        # 文件名里没有分辨率标记, 实测值清掉后有效分辨率随之清空.
        assert (item["definition"] == "1080p") is kept

        deleted = await client.delete(f"media/{media.id}")
        assert deleted.status_code == 204
        assert (await client.delete("media/9999")).status_code == 404

    @pytest.mark.asyncio(loop_scope="function")
    async def test_phase_derived_from_entry_type(self, client: AsyncClient, repo: Repository):
        """文件行的有码 / 无码按条目类型派生; 未绑定条目的文件只看自身标记."""
        censored = await repo.upsert_metadata(number="MIDV-123")
        uncensored = await repo.upsert_metadata(number="HEYZO-1234")
        assert censored.id is not None and uncensored.id is not None
        plain = await repo.create_media_file(library_id=1, path="/v/MIDV-123.mp4", metadata_id=censored.id)
        marked = await repo.create_media_file(library_id=1, path="/v/MIDV-124-无码.mp4", metadata_id=censored.id)
        inherited = await repo.create_media_file(library_id=1, path="/v/HEYZO-1234.mp4", metadata_id=uncensored.id)
        orphan = await repo.create_media_file(library_id=1, path="/v/PLAIN-1.mp4")
        assert plain.id and marked.id and inherited.id and orphan.id

        listed = await client.get("media?limit=50")
        rows = {row["id"]: row for row in listed.json()["items"]}
        assert (rows[plain.id]["censored"], rows[plain.id]["uncensored"]) == (True, False)
        # 有码番号上带无码标记的副本按破解: 不挂有码, 也不算无码
        assert (rows[marked.id]["censored"], rows[marked.id]["uncensored"]) == (False, False)
        assert (rows[inherited.id]["censored"], rows[inherited.id]["uncensored"]) == (False, True)
        assert (rows[orphan.id]["censored"], rows[orphan.id]["uncensored"]) == (False, False)
        assert rows[marked.id]["mosaic"] == "cracked"

        single = await client.get(f"media/{inherited.id}")
        assert (single.json()["censored"], single.json()["uncensored"]) == (False, True)

        # 按所属条目类型筛: 未绑定条目的文件不命中任何类型
        by_type = await client.get("media?content_type=uncensored")
        assert [row["id"] for row in by_type.json()["items"]] == [inherited.id]
        assert by_type.json()["total"] == 1
        assert (await client.get("media?content_type=bogus")).status_code == 422
