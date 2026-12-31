"""/metadata HTTP 接线: 状态码、JSON 形状、422. 列表筛选/级联删除见 tests/db; 合并规则见 tests/aggregate."""

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from PIL import Image

from amane.api.routes import metadata as metadata_route
from amane.db.models import FacetKind, MediaFileStatus, Metadata, TaskType
from amane.enums import ActorGender

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest_asyncio.fixture(autouse=True)
async def _seed_library(repo: Repository) -> None:
    """FK 约束要求归属库存在; 这些测试以 library_id=1 创建 MediaFile."""
    if await repo.get_library(1) is None:
        await repo.create_library(name="default", path="/")


_FILTER_LIMIT_CASES = [
    ({"actor_id": list(range(101)), "match_any": "actor"}, 422, "actor_id"),
    ({"actor_id": list(range(100)), "tag_id": list(range(100)), "director_id": [1]}, 422, "合计"),
    ({"actor_id": [*range(100), 1], "match_any": "actor"}, 200, None),
]


class TestMetadataHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_filter_query(self, client: AsyncClient, repo: Repository) -> None:
        for params, status, detail_part in _FILTER_LIMIT_CASES:
            response = await client.get("metadata", params=params)
            assert response.status_code == status, (params, response.json())
            if detail_part is not None:
                assert detail_part in response.json()["detail"]

        invalid = await client.get("metadata", params={"match_any": ["actor", "studio"]})
        assert invalid.status_code == 422
        error = invalid.json()["detail"][0]
        assert error["loc"] == ["query", "match_any", 1]
        assert error["input"] == "studio"

        await repo.upsert_metadata(number="MATCH-001", actors=["Alice"], tags=["t1"])
        await repo.upsert_metadata(number="MATCH-002", actors=["Bob"], tags=["t2"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        tags, _ = await repo.list_facets(FacetKind.TAG)
        page = await client.get(
            "metadata",
            params={
                "actor_id": [actor.id for actor in actors],
                "tag_id": [tag.id for tag in tags],
                "match_any": ["actor", "tag", "actor"],
                "sort_by": "number",
                "order": "asc",
                "offset": 1,
                "limit": 1,
            },
        )
        assert page.status_code == 200
        body = page.json()
        assert body["total"] == 2
        assert [item["number"] for item in body["items"]] == ["MATCH-002"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_item_omits_raw_and_field_sources(self, client: AsyncClient, repo: Repository):
        """列表项是精简模型, raw / field_sources 只在详情返回; 聚合字段仍在."""
        meta = await repo.upsert_metadata(
            number="SLIM-001",
            title="Slim",
            raw={"javdb": {"title": "Slim"}},
            field_sources={"title": "javdb"},
        )
        assert meta.id is not None

        listed = (await client.get("metadata?search=SLIM-001")).json()["items"][0]
        assert "raw" not in listed
        assert "field_sources" not in listed
        assert listed["file_count"] == 0
        assert "file_phase" in listed
        assert listed["locked_fields"] == []

        detail = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
        assert detail["raw"] == {"javdb": {"title": "Slim"}}
        assert detail["field_sources"] == {"title": "javdb"}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_phase_comes_from_number_without_files(self, client: AsyncClient, repo: Repository):
        """有码 / 无码取番号类别: 没有挂载文件也亮, 无码再并上文件的无码标记."""
        uncensored = await repo.upsert_metadata(number="HEYZO-1234")
        marked = await repo.upsert_metadata(number="MIDV-002")
        assert uncensored.id is not None and marked.id is not None
        media = await repo.create_media_file(library_id=1, path="/video/MIDV-002-无码.mp4")
        assert media.id is not None
        await repo.update_media_file(media.id, metadata_id=marked.id)

        listed = await client.get("metadata?sort_by=number&order=asc")
        items = {item["number"]: item for item in listed.json()["items"]}
        assert items["HEYZO-1234"]["file_count"] == 0
        assert items["HEYZO-1234"]["file_phase"] == {
            "has_subtitle": False,
            "censored": False,
            "uncensored": True,
            "mosaics": [],
            "definition": None,
        }
        assert items["MIDV-002"]["file_phase"]["censored"] is True
        assert items["MIDV-002"]["file_phase"]["uncensored"] is False
        assert items["MIDV-002"]["file_phase"]["mosaics"] == ["cracked"]

        detail = await client.get(f"metadata/{uncensored.id}")
        assert detail.json()["metadata"]["file_phase"]["uncensored"] is True
        assert detail.json()["files"] == []

        uncensored_filtered = await client.get("metadata?uncensored=true")
        assert {item["number"] for item in uncensored_filtered.json()["items"]} == {"HEYZO-1234"}
        by_type = await client.get("metadata?content_type=uncensored")
        assert [item["number"] for item in by_type.json()["items"]] == ["HEYZO-1234"]
        by_mosaic = await client.get("metadata?mosaic=cracked")
        assert [item["number"] for item in by_mosaic.json()["items"]] == ["MIDV-002"]
        assert (await client.get("metadata?mosaic=censored")).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_detail_update_delete(self, client: AsyncClient, repo: Repository):
        empty = await client.get("metadata")
        assert empty.status_code == 200
        assert empty.json()["items"] == []
        assert empty.json()["total"] == 0
        assert (await client.get("metadata?definition=bogus")).status_code == 422

        meta = await repo.upsert_metadata(
            number="ABC-001",
            title="Test",
            actors=["Mei", "MaleA"],
            actor_genders={"Mei": ActorGender.FEMALE},
        )
        assert meta.id is not None
        media = await repo.create_media_file(
            library_id=1, path="/video/MIDV-001-C.mp4", number="ABC-001", has_external_subtitle=True
        )
        assert media.id is not None
        await repo.update_media_file(media.id, status=MediaFileStatus.SCRAPED, metadata_id=meta.id)

        listed = await client.get("metadata?search=ABC")
        assert listed.status_code == 200
        item = listed.json()["items"][0]
        assert item["file_count"] == 1
        assert item["file_phase"]["has_subtitle"] is True

        detail = await client.get(f"metadata/{meta.id}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["metadata"]["title"] == "Test"
        assert len(body["files"]) == 1
        assert body["actor_genders"] == {"Mei": "female", "MaleA": "unknown"}
        assert set(body["actor_ids"]) == {"Mei", "MaleA"}
        assert (await client.get("metadata/9999")).status_code == 404

        ok = await client.patch(f"metadata/{meta.id}", json={"release": "2020-01-15T00:00:00Z"})
        assert ok.status_code == 200
        assert ok.json()["release"] == "2020-01-15"
        assert (await client.patch(f"metadata/{meta.id}", json={"release": "not-a-date"})).status_code == 422

        urls = await client.patch(
            f"metadata/{meta.id}",
            json={
                "poster_urls": ["https://a/p.jpg", "https://b/p.jpg"],
                "scores": {"javdb": 4.5},
                "external_ids": {"javdb": "abc"},
            },
        )
        assert urls.status_code == 200
        data = urls.json()
        assert data["poster_urls"] == ["https://a/p.jpg", "https://b/p.jpg"]
        assert data["poster_url"] == "https://a/p.jpg"
        assert data["score"] == 4.5
        assert (await client.patch("metadata/9999", json={"title": "X"})).status_code == 404
        assert (await client.patch(f"metadata/{meta.id}", json={})).status_code == 422
        extra = await client.patch(f"metadata/{meta.id}", json={"title": "New", "unknown_field": "ignored"})
        assert extra.status_code == 200
        assert extra.json()["title"] == "New"
        for bad_payload in ({"runtime": "not_an_int"}, {"actors": "not_a_list"}):
            assert (await client.patch(f"metadata/{meta.id}", json=bad_payload)).status_code == 422

        deleted = await client.delete(f"metadata/{meta.id}")
        assert deleted.status_code == 204
        assert (await client.delete("metadata/9999")).status_code == 404

    @pytest.mark.asyncio(loop_scope="function")
    async def test_detail_file_rows_carry_derived_phase(self, client: AsyncClient, repo: Repository):
        """详情里的文件行与条目相位同源: 有码条目的文件行带 censored, 带无码标记的按破解."""
        meta = await repo.upsert_metadata(number="MIDV-123")
        assert meta.id is not None
        plain = await repo.create_media_file(library_id=1, path="/video/MIDV-123.mp4", metadata_id=meta.id)
        marked = await repo.create_media_file(library_id=1, path="/video/MIDV-124-无码.mp4", metadata_id=meta.id)
        assert plain.id is not None and marked.id is not None

        detail = await client.get(f"metadata/{meta.id}")
        rows = {row["id"]: row for row in detail.json()["files"]}
        assert (rows[plain.id]["censored"], rows[plain.id]["uncensored"]) == (True, False)
        assert (rows[marked.id]["censored"], rows[marked.id]["uncensored"]) == (False, False)
        assert rows[marked.id]["mosaic"] == "cracked"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_sort_by_score(self, client: AsyncClient, repo: Repository):
        """HTTP 接线: 接受 score 排序, 响应 score 是综合评分 (缺人数按默认 20 计: (40 × 2.75 + 10 × 5) / 50 = 3.2, 先验均分取默认 5); 未知排序字段 422."""
        await repo.upsert_metadata(number="S-1", title="One", scores={"a": 1.0, "b": 4.5})

        listed = await client.get("metadata?sort_by=score&order=desc")
        assert listed.status_code == 200
        assert [i["score"] for i in listed.json()["items"]] == [3.2]
        assert (await client.get("metadata?sort_by=bogus")).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_user_rating_patch_and_effective_score(self, client: AsyncClient, repo: Repository):
        """个人评分经 PATCH 写入与清空; 列表项与详情带 user_rating 与综合评分 rating, score 是生效分; rating 仍不可写."""
        meta = await repo.upsert_metadata(number="UR-1", scores={"a": 6.0, "b": 9.0})
        assert meta.id is not None
        composite = (await client.get(f"metadata/{meta.id}")).json()["metadata"]["rating"]
        assert composite is not None

        patched = await client.patch(f"metadata/{meta.id}", json={"user_rating": 9.5})
        assert patched.status_code == 200
        body = patched.json()
        assert (body["user_rating"], body["rating"], body["score"]) == (9.5, composite, 9.5)
        assert body["locked_fields"] == []  # 个人评分不纳入字段锁
        listed = (await client.get("metadata")).json()["items"][0]
        detail = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
        assert [(i["user_rating"], i["rating"], i["score"]) for i in (listed, detail)] == [(9.5, composite, 9.5)] * 2

        ignored = await client.patch(f"metadata/{meta.id}", json={"rating": 1.0, "title": "T"})
        assert ignored.status_code == 200
        assert ignored.json()["rating"] == composite

        cleared = await client.patch(f"metadata/{meta.id}", json={"user_rating": None})
        assert cleared.status_code == 200
        assert (cleared.json()["user_rating"], cleared.json()["score"]) == (None, composite)

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize(
        ("payload", "message"),
        [
            ({"user_rating": 10.01}, "个人评分必须在 0 到 10 之间"),
            ({"user_rating": -0.5}, "个人评分必须在 0 到 10 之间"),
            ({"user_rating": "high"}, None),
            ({"user_rating": [8]}, None),
        ],
    )
    async def test_user_rating_patch_rejects_invalid(
        self, client: AsyncClient, repo: Repository, payload: dict[str, object], message: str | None
    ):
        meta = await repo.upsert_metadata(number="UR-2")
        assert meta.id is not None

        resp = await client.patch(f"metadata/{meta.id}", json=payload)

        assert resp.status_code == 422
        if message is not None:
            assert message in resp.json()["detail"]
        kept = await repo.get_metadata(meta.id)
        assert kept is not None and kept.user_rating is None

    @pytest.mark.asyncio(loop_scope="function")
    @pytest.mark.parametrize("value", [0, 10, 7.25])
    async def test_user_rating_patch_accepts_boundaries(self, client: AsyncClient, repo: Repository, value: float):
        meta = await repo.upsert_metadata(number="UR-3")
        assert meta.id is not None
        resp = await client.patch(f"metadata/{meta.id}", json={"user_rating": value})
        assert resp.status_code == 200
        assert resp.json()["user_rating"] == value

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_random_sort_stable_per_seed(self, client: AsyncClient, repo: Repository):
        """随机排序按种子固定顺序: 同种子分页可拼接, 换种子换顺序, 缺种子 422."""
        for index in range(1, 25):
            await repo.upsert_metadata(number=f"RND-{index:03d}")

        full = await client.get("metadata?sort_by=random&seed=123&limit=24")
        assert full.status_code == 200
        order = [item["number"] for item in full.json()["items"]]
        assert len(order) == 24
        assert order != sorted(order)

        again = await client.get("metadata?sort_by=random&seed=123&limit=24")
        assert [item["number"] for item in again.json()["items"]] == order

        page1 = await client.get("metadata?sort_by=random&seed=123&limit=10")
        page2 = await client.get("metadata?sort_by=random&seed=123&limit=10&offset=10")
        assert [i["number"] for i in page1.json()["items"]] + [i["number"] for i in page2.json()["items"]] == order[:20]

        other = await client.get("metadata?sort_by=random&seed=124&limit=24")
        assert [item["number"] for item in other.json()["items"]] != order
        assert (await client.get("metadata?sort_by=random")).status_code == 422
        assert full.json()["total"] == 24

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_random_sort_contract(self, client: AsyncClient, repo: Repository):
        """随机排序的契约: 忽略升降序, 种子是 32 位无符号, 语义检索接管时不要求种子."""
        await repo.upsert_metadata(number="RND-C-001")
        await repo.upsert_metadata(number="RND-C-002")

        ascending = await client.get("metadata?sort_by=random&seed=123&order=asc")
        descending = await client.get("metadata?sort_by=random&seed=123&order=desc")
        assert [i["number"] for i in ascending.json()["items"]] == [i["number"] for i in descending.json()["items"]]

        assert (await client.get("metadata?sort_by=random&seed=-1")).status_code == 422
        assert (await client.get("metadata?sort_by=random&seed=4294967296")).status_code == 422
        for boundary in (0, 4294967295):
            assert (await client.get(f"metadata?sort_by=random&seed={boundary}")).status_code == 200

        # 语义参数出现时排序被接管, 种子即使缺失也不构成错误.
        assert (await client.get("metadata?sort_by=random&semantic_query=test")).status_code != 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_random_sort_empty_library(self, client: AsyncClient):
        """空库随机排序返回空集而不是错误."""
        empty = await client.get("metadata?sort_by=random&seed=7")
        assert empty.status_code == 200
        assert empty.json()["items"] == []
        assert empty.json()["total"] == 0

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_vr_filter_and_field(self, client: AsyncClient, repo: Repository):
        """HTTP 接线: vr 三态筛选与响应字段同源; 非法取值 422, 且不成为可写字段."""
        await repo.upsert_metadata(number="VR-001", tags=["VR"])
        await repo.upsert_metadata(number="MIDV-123", tags=["単体作品"])

        listed = await client.get("metadata?vr=true&sort_by=number&order=asc")
        assert listed.status_code == 200
        assert [(i["number"], i["vr"]) for i in listed.json()["items"]] == [("VR-001", True)]
        only_2d = await client.get("metadata?vr=false&sort_by=number&order=asc")
        assert [(i["number"], i["vr"]) for i in only_2d.json()["items"]] == [("MIDV-123", False)]
        both = await client.get("metadata?sort_by=number&order=asc")
        assert [i["vr"] for i in both.json()["items"]] == [False, True]

        assert (await client.get("metadata?vr=bogus")).status_code == 422
        assert "vr" not in (await client.get("metadata/schema")).json()["properties"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_library_filter(self, client: AsyncClient, repo: Repository):
        """HTTP 接线: library_id 可重复, 多库取并集; 非法 id 422."""
        second = await repo.create_library(name="second", path="/second")
        assert second.id is not None
        in_first = await repo.upsert_metadata(number="LIB-FIRST")
        in_second = await repo.upsert_metadata(number="LIB-SECOND")
        assert in_first.id is not None and in_second.id is not None
        await repo.create_media_file(library_id=1, path="/lib/first.mp4", metadata_id=in_first.id)
        await repo.create_media_file(library_id=second.id, path="/lib/second.mp4", metadata_id=in_second.id)

        first = await client.get("metadata", params={"library_id": 1, "sort_by": "number", "order": "asc"})
        assert first.status_code == 200
        assert [i["number"] for i in first.json()["items"]] == ["LIB-FIRST"]

        both = await client.get(
            "metadata",
            params=[("library_id", 1), ("library_id", second.id), ("sort_by", "number"), ("order", "asc")],
        )
        assert both.status_code == 200
        assert [i["number"] for i in both.json()["items"]] == ["LIB-FIRST", "LIB-SECOND"]

        assert (await client.get("metadata?library_id=abc")).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_schema_includes_editable_fields(self, client: AsyncClient):
        resp = await client.get("metadata/schema")
        assert resp.status_code == 200
        props = resp.json()["properties"]
        for key in ("title", "actors", "poster_urls", "scores", "external_ids", "source_urls"):
            assert key in props
        # 锁列由 PUT /locks 管理, 不经 PATCH 写入.
        assert "locked_fields" not in props

    @pytest.mark.asyncio(loop_scope="function")
    async def test_merge_http(self, client: AsyncClient, repo: Repository):
        meta = await repo.upsert_metadata(
            number="ABC-001",
            title="javdb title",
            field_sources={"title": "javdb"},
            raw={"javdb": {"title": "javdb title"}, "dmm": {"title": "dmm title"}},
        )
        assert meta.id is not None
        resp = await client.post(f"metadata/{meta.id}/merge", json={"selections": {"title": "dmm"}})
        assert resp.status_code == 200
        assert resp.json()["title"] == "dmm title"
        assert resp.json()["field_sources"]["title"] == "manual"
        assert resp.json()["locked_fields"] == ["title"]

        none_meta = await repo.upsert_metadata(
            number="ABC-004", field_sources={"title": "javdb"}, raw={"javdb": {"title": None}}
        )
        assert none_meta.id is not None
        assert (
            await client.post(f"metadata/{none_meta.id}/merge", json={"selections": {"title": "javdb"}})
        ).status_code == 400
        assert (await client.post(f"metadata/{meta.id}/merge", json={"selections": {}})).status_code == 400
        assert (await client.post("metadata/9999/merge", json={"selections": {"title": "javdb"}})).status_code == 404
        bad = await client.post(f"metadata/{meta.id}/merge", json={"selections": {"title": "nonexistent"}})
        assert bad.status_code == 422
        assert "nonexistent" in bad.json()["detail"]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_merge_entries_http(self, client: AsyncClient, repo: Repository):
        target = await repo.upsert_metadata(number="MRG-100", title="target", raw={"javdb": {"title": "target"}})
        source = await repo.upsert_metadata(number="MRG-0100", title="source", raw={"dmm": {"title": "source"}})
        assert target.id is not None and source.id is not None

        resp = await client.post(
            "metadata/merge-entries",
            json={"target_id": target.id, "source_ids": [source.id, source.id]},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == target.id
        assert body["title"] == "target"
        assert body["raw"] == {"javdb": {"title": "target"}, "dmm": {"title": "source"}}
        assert (await client.get(f"metadata/{source.id}")).status_code == 404

        extra = await repo.upsert_metadata(number="MRG-200")
        assert extra.id is not None
        empty = await client.post("metadata/merge-entries", json={"target_id": target.id, "source_ids": []})
        assert empty.status_code == 422
        assert (
            await client.post("metadata/merge-entries", json={"target_id": 9999, "source_ids": [extra.id]})
        ).status_code == 404
        assert (
            await client.post("metadata/merge-entries", json={"target_id": target.id, "source_ids": [target.id]})
        ).status_code == 400
        missing = await client.post("metadata/merge-entries", json={"target_id": target.id, "source_ids": [9999]})
        assert missing.status_code == 400
        assert "9999" in missing.json()["detail"]
        assert (await client.get(f"metadata/{extra.id}")).status_code == 200

    @pytest.mark.asyncio(loop_scope="function")
    async def test_merge_entries_rescrape_http(self, client: AsyncClient, repo: Repository):
        alone = await repo.upsert_metadata(number="MRG-300", raw={"javdb": {"title": "target"}})
        gone = await repo.upsert_metadata(number="MRG-0300", raw={"dmm": {"title": "source"}})
        assert alone.id is not None and gone.id is not None

        defaults = await client.post("metadata/merge-entries", json={"target_id": alone.id, "source_ids": [gone.id]})
        assert defaults.status_code == 200
        assert await repo.list_tasks(task_types=[TaskType.SCRAPE]) == []

        target = await repo.upsert_metadata(number="MRG-301", raw={"javdb": {"title": "target"}})
        source = await repo.upsert_metadata(number="MRG-0301", raw={"dmm": {"title": "source"}})
        assert target.id is not None and source.id is not None

        resp = await client.post(
            "metadata/merge-entries",
            json={"target_id": target.id, "source_ids": [source.id], "rescrape": True},
        )
        assert resp.status_code == 200
        tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE])
        assert len(tasks) == 1
        assert tasks[0].payload["number"] == target.number
        assert tasks[0].payload["content_type"] == target.content_type.value
        assert set(tasks[0].payload["use_cache"]) == {"metadata", "trans"}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_crop_poster_http(self, client: AsyncClient, repo: Repository, app: FastAPI):
        meta = await repo.upsert_metadata(
            number="CROP-001", thumb_urls=["https://example.com/t.jpg"], poster_urls=["https://example.com/old-p.jpg"]
        )
        assert meta.id is not None

        async def fake_download(url: str, dest: Path, **kwargs: object) -> bool:
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (800, 538), "blue").save(dest)
            return True

        app.state.runtime.web_client.download = fake_download  # type: ignore[method-assign]

        resp = await client.post(
            f"metadata/{meta.id}/crop-poster", json={"left": 421, "top": 0, "right": 800, "bottom": 538}
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["poster_urls"]) == 1
        assert data["poster_urls"][0].startswith("/api/resources/")
        assert data["thumb_urls"] == ["https://example.com/t.jpg"]
        # 裁切写入 poster_urls 并自动锁定.
        assert data["locked_fields"] == ["poster_urls"]

        # 顺时针 90° 后宽高互换: 同一份封面换角度得到另一份派生结果
        rotated = await client.post(
            f"metadata/{meta.id}/crop-poster",
            json={"left": 0, "top": 0, "right": 538, "bottom": 538, "rotation": 90},
        )
        assert rotated.status_code == 200
        assert rotated.json()["poster_urls"] != data["poster_urls"]
        # 按未旋转尺寸的框在旋转后越界
        assert (
            await client.post(
                f"metadata/{meta.id}/crop-poster",
                json={"left": 0, "top": 0, "right": 800, "bottom": 538, "rotation": 90},
            )
        ).status_code == 400
        assert (
            await client.post(
                f"metadata/{meta.id}/crop-poster",
                json={"left": 0, "top": 0, "right": 538, "bottom": 538, "rotation": 45},
            )
        ).status_code == 422

        no_thumb = await repo.upsert_metadata(number="CROP-003", poster_urls=["https://example.com/p.jpg"])
        assert no_thumb.id is not None
        missing_thumb = await client.post(
            f"metadata/{no_thumb.id}/crop-poster", json={"left": 0, "top": 0, "right": 10, "bottom": 10}
        )
        assert missing_thumb.status_code == 400
        assert "封面" in missing_thumb.json()["detail"]

        inverted = await client.post(
            f"metadata/{meta.id}/crop-poster", json={"left": 100, "top": 0, "right": 50, "bottom": 100}
        )
        assert inverted.status_code == 422
        assert (
            await client.post("metadata/99999/crop-poster", json={"left": 0, "top": 0, "right": 10, "bottom": 10})
        ).status_code == 404

    @pytest.mark.asyncio(loop_scope="function")
    async def test_crop_poster_uses_first_portrait_when_thumb_is_landscape(
        self, client: AsyncClient, repo: Repository, app: FastAPI
    ):
        """fanart 主选提前成横图之后, 手动裁海报仍从竖的正面图裁 (没有自动海报的裁切来源时取第一张竖图)."""
        meta = await repo.upsert_metadata(
            number="CROP-004", thumb_urls=["https://example.com/wide.jpg", "https://example.com/front.jpg"]
        )
        assert meta.id is not None

        async def fake_download(url: str, dest: Path, **kwargs: object) -> bool:
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (400, 600) if "front" in url else (800, 538), "blue").save(dest)
            return True

        runtime = app.state.runtime
        runtime.web_client.download = fake_download  # type: ignore[method-assign]
        for url in meta.thumb_urls:
            await runtime.resource_store.acquire(url, runtime.web_client)
        # 界面显示的图 = 后端裁的图: 详情接口返回的裁切来源就是 crop_source 取的竖图
        detail = await client.get(f"metadata/{meta.id}")
        assert detail.json()["poster_crop_source"] == "https://example.com/front.jpg"
        # 框高 600 只有竖图装得下; 从横图裁会越界 (400)
        resp = await client.post(
            f"metadata/{meta.id}/crop-poster", json={"left": 0, "top": 0, "right": 300, "bottom": 600}
        )
        assert resp.status_code == 200
        assert resp.json()["thumb_urls"] == ["https://example.com/wide.jpg", "https://example.com/front.jpg"]
        # 裁完后海报的裁切来源 (资源 meta 的 src) 与裁之前接口给界面的来源是同一张
        assert (await client.get(f"metadata/{meta.id}")).json()["poster_crop_source"] == "https://example.com/front.jpg"
        record = await runtime.resource_store.get_by_url_hash(resp.json()["poster_urls"][0].rsplit("/", 1)[-1])
        assert record is not None and record[0].meta["src"] == "https://example.com/front.jpg"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_locks_http(self, client: AsyncClient, repo: Repository):
        meta = await repo.upsert_metadata(number="LOCK-101", title="X")
        assert meta.id is not None

        locked = await client.put(f"metadata/{meta.id}/locks", json={"fields": ["title", "poster_urls"]})
        assert locked.status_code == 200
        assert set(locked.json()["locked_fields"]) == {"title", "poster_urls"}

        # 重复值按集合去重, 顺序稳定.
        dup = await client.put(f"metadata/{meta.id}/locks", json={"fields": ["poster_urls", "title", "title"]})
        assert dup.status_code == 200
        assert dup.json()["locked_fields"] == ["title", "poster_urls"]

        # 手动 PATCH 无视锁, 并把写入字段并入锁.
        patched = await client.patch(f"metadata/{meta.id}", json={"title": "Manual"})
        assert patched.status_code == 200
        assert patched.json()["title"] == "Manual"
        assert set(patched.json()["locked_fields"]) == {"title", "poster_urls"}

        # 自动刮削写入跳过锁定字段, 未锁定字段正常更新.
        updated = await repo.upsert_metadata(number="LOCK-101", title="Scraped", actors=["A"])
        assert updated.title == "Manual"
        body = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
        assert body["actors"] == ["A"]

        cleared = await client.put(f"metadata/{meta.id}/locks", json={"fields": []})
        assert cleared.status_code == 200
        assert cleared.json()["locked_fields"] == []

        bad = await client.put(f"metadata/{meta.id}/locks", json={"fields": ["bogus"]})
        assert bad.status_code == 422
        assert (await client.put("metadata/9999/locks", json={"fields": []})).status_code == 404

    @pytest.mark.asyncio(loop_scope="function")
    async def test_response_drops_unknown_locked_values(self, client: AsyncClient, repo: Repository):
        """库内非法存量锁值不使读路径 500, 并去重."""
        meta = await repo.upsert_metadata(number="LOCK-102")
        assert meta.id is not None
        async with repo._session() as session:
            row = await session.get(Metadata, meta.id)
            assert row is not None
            row.locked_fields = ["title", "title", "bogus"]
            session.add(row)
            await session.commit()

        detail = await client.get(f"metadata/{meta.id}")
        assert detail.status_code == 200
        assert detail.json()["metadata"]["locked_fields"] == ["title"]

        listed = await client.get("metadata?search=LOCK-102")
        assert listed.status_code == 200
        assert listed.json()["items"][0]["locked_fields"] == ["title"]


class TestMetadataPatch:
    """PATCH 只写显式提供的字段: 省略键不改, 可空列给 null 即清空."""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_writes_only_given_fields(self, client: AsyncClient, repo: Repository):
        cases = [
            ({"title": "新标题"}, {"title": "新标题", "studio": "原片商"}),
            ({"title": None}, {"title": None, "studio": "原片商"}),
            ({"studio": None}, {"studio": None, "title": "原标题"}),
            ({"release": None}, {"release": None}),
        ]
        for index, (payload, expected) in enumerate(cases):
            meta = await repo.upsert_metadata(
                number=f"PATCH-W-{index}", title="原标题", studio="原片商", release="2020-01-15"
            )
            assert meta.id is not None

            resp = await client.patch(f"metadata/{meta.id}", json=payload)
            assert resp.status_code == 200
            detail = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
            for field, value in expected.items():
                assert detail[field] == value, (payload, field)

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejects_empty_body_and_invalid_values(self, client: AsyncClient, repo: Repository):
        """number 不在可写字段集内, 其显式 null 落到「没有需要修改的字段」; actors 等非空列由派生模型拒绝."""
        meta = await repo.upsert_metadata(number="PATCH-R", title="原标题")
        assert meta.id is not None

        for payload in ({}, {"number": None}, {"actors": None}, {"release": 20200101}):
            resp = await client.patch(f"metadata/{meta.id}", json=payload)
            assert resp.status_code == 422, payload
        detail = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
        assert detail["title"] == "原标题"


class TestReleaseKindsHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_detail_and_list_expose_both_dates_read_only(self, client: AsyncClient, repo: Repository) -> None:
        meta = await repo.upsert_metadata(
            number="DATE-001", release="2025-07-24", release_physical="2025-07-24", release_digital="2025-06-17"
        )
        detail = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
        assert (detail["release"], detail["release_physical"], detail["release_digital"]) == (
            "2025-07-24",
            "2025-07-24",
            "2025-06-17",
        )
        listed = (await client.get("metadata")).json()["items"][0]
        assert (listed["release_physical"], listed["release_digital"]) == ("2025-07-24", "2025-06-17")

        # 只读展示: PATCH 不接受这两个字段, 存量值不变.
        assert (await client.patch(f"metadata/{meta.id}", json={"release_digital": "2000-01-01"})).status_code == 422
        again = (await client.get(f"metadata/{meta.id}")).json()["metadata"]
        assert again["release_digital"] == "2025-06-17"


_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 64
_TRAILERS = ["https://cdn.example/a.mp4", "https://cdn.example/b.mp4"]


@pytest.mark.parametrize(
    ("cached", "deleted", "expected"),
    [
        ((), (), None),
        ((0, 1), (), 0),
        ((1,), (), 1),
        # 本地文件被清理 (预告片落盘后删原件) 时退回线上地址
        ((0,), (0,), None),
        ((0, 1), (0,), 1),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_detail_trailer_local_url(
    client: AsyncClient,
    repo: Repository,
    app: FastAPI,
    public_dns: None,
    cached: tuple[int, ...],
    deleted: tuple[int, ...],
    expected: int | None,
) -> None:
    """详情给出第一个本地已缓存的预告片地址, 该地址能直接取回视频; 本地没有时为空."""
    store = app.state.runtime.resource_store
    web_client = AsyncMock()

    async def download(_url: str, dest: Path, **_kwargs: object) -> bool:
        dest.write_bytes(_MP4)
        return True

    web_client.download = AsyncMock(side_effect=download)
    for index in cached:
        path = await store.acquire(_TRAILERS[index], web_client)
        assert path is not None
        if index in deleted:
            path.unlink()
    meta = await repo.upsert_metadata(number="TRL-001", trailer_urls=_TRAILERS)

    body = (await client.get(f"metadata/{meta.id}")).json()

    if expected is None:
        assert body["trailer_local_url"] is None
        return
    local = body["trailer_local_url"]
    assert local == f"/api/resources/{store.url_hash(_TRAILERS[expected])}"
    served = await client.get(local.removeprefix("/api/"))
    assert served.status_code == 200
    assert served.headers["content-type"] == "video/mp4"
    assert served.content == _MP4


@pytest.mark.asyncio(loop_scope="function")
async def test_merge_reads_raw_under_the_write_lock(
    client: AsyncClient, repo: Repository, monkeypatch: pytest.MonkeyPatch
):
    """(fork) 合并按写入那一刻的 raw 取值; 那时影片没了回 404."""
    meta = await repo.upsert_metadata(number="ABC-001", title="old", raw={"dmm": {"title": "before"}})
    metadata_id = meta.id
    assert metadata_id is not None
    original = repo.update_metadata
    meanwhile = []

    async def racing(metadata_id: int, **kwargs):
        await meanwhile.pop()()
        return await original(metadata_id, **kwargs)

    monkeypatch.setattr(repo, "update_metadata", racing)
    meanwhile.append(lambda: original(metadata_id, raw={"dmm": {"title": "after"}}))
    resp = await client.post(f"metadata/{meta.id}/merge", json={"selections": {"title": "dmm"}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["title"] == "after"

    meanwhile.append(lambda: repo.delete_metadata(metadata_id))
    gone = await client.post(f"metadata/{meta.id}/merge", json={"selections": {"title": "dmm"}})
    assert gone.status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_discard_busy_check_has_no_cap(repo: Repository, stop_worker: None):
    """(fork) 排队的弃置任务超过 1000 条时, 最早那条也要看到."""
    await repo.create_task(task_type=TaskType.DISCARD, payload={"metadata_id": 1})
    others: list[dict[str, object]] = [{"metadata_id": 2} for _ in range(1000)]
    await repo.create_tasks(TaskType.DISCARD, others)
    with pytest.raises(HTTPException) as caught:
        await metadata_route._refuse_if_discard_busy(repo, {1})
    assert caught.value.status_code == 409
