"""/metadata/batch HTTP 接线. 收藏标签语义见 tests/db; 删除级联 / 挂载语义见 tests/db."""

from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.db.models import TaskType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest_asyncio.fixture(autouse=True)
async def _seed_library(repo: Repository) -> None:
    if await repo.get_library(1) is None:
        await repo.create_library(name="default", path="/")


class TestMetadataBatchHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_delete(self, client: AsyncClient, repo: Repository):
        m1 = await repo.upsert_metadata(number="BD-001")
        m2 = await repo.upsert_metadata(number="BD-002")
        other = await repo.upsert_metadata(number="BD-003")
        assert m1.id is not None and m2.id is not None and other.id is not None
        resp = await client.post("metadata/batch", json={"ids": [m1.id, m2.id, 9999], "action": "delete"})
        assert resp.status_code == 200
        assert resp.json() == {
            "changed": 0,
            "unchanged": 0,
            "deleted": 2,
            "missing": 1,
            "skipped": 0,
        }
        assert (await client.post("metadata/batch", json={"ids": [8888], "action": "delete"})).json() == {
            "changed": 0,
            "unchanged": 0,
            "deleted": 0,
            "missing": 1,
            "skipped": 0,
        }
        assert (await client.post("metadata/batch", json={"ids": [], "action": "delete"})).status_code == 422
        assert await repo.get_metadata(other.id) is not None  # 名单外的不动

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_scrape(self, client: AsyncClient, repo: Repository, stop_worker: None):
        m1 = await repo.upsert_metadata(number="BS-001")
        m2 = await repo.upsert_metadata(number="BS-002")
        assert m1.id is not None and m2.id is not None
        resp = await client.post("metadata/batch/scrape", json={"ids": [m1.id, m2.id, 9999]})
        assert resp.status_code == 202
        data = resp.json()
        assert data["submitted"] == 2
        assert data["missing"] == 1
        assert len(data["task_ids"]) == 2
        numbers = set()
        for task_id in data["task_ids"]:
            task = await repo.get_task(task_id)
            assert task is not None
            assert task.type == TaskType.SCRAPE
            numbers.add(task.payload["number"])
        assert numbers == {"BS-001", "BS-002"}
        task = await repo.get_task(data["task_ids"][0])
        assert task is not None
        assert task.payload["content_type"] == "censored"
        assert set(task.payload["use_cache"]) == {"metadata", "trans"}

        custom_meta = await repo.upsert_metadata(number="BS-004")
        assert custom_meta.id is not None
        custom = await client.post(
            "metadata/batch/scrape", json={"ids": [custom_meta.id], "content_type": "uncensored", "use_cache": []}
        )
        custom_task = await repo.get_task(custom.json()["task_ids"][0])
        assert custom_task is not None
        assert custom_task.payload["content_type"] == "uncensored"
        assert custom_task.payload["use_cache"] == []

        missing = await client.post("metadata/batch/scrape", json={"ids": [9999]})
        assert missing.status_code == 202
        assert missing.json() == {"submitted": 0, "missing": 1, "skipped": 0, "task_ids": []}
        assert (await client.post("metadata/batch/scrape", json={"ids": []})).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_scrape_rejects_unknown_fields(self, client: AsyncClient, repo: Repository, stop_worker: None):
        """Q190: dry_run 等不认识的参数 422, 不提交任务 (不能让调用方误以为只是预演)."""
        meta = await repo.upsert_metadata(number="BD-001")
        assert meta.id is not None
        for extra in ({"dry_run": True}, {"dry_run": False}, {"bogus": 1}):
            resp = await client.post("metadata/batch/scrape", json={"ids": [meta.id], **extra})
            assert resp.status_code == 422, extra
        assert await repo.list_tasks(task_types=(TaskType.SCRAPE,), limit=10) == []
        assert (await client.post("metadata/batch/scrape", json={"ids": [meta.id]})).status_code == 202

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_scrape_no_organize(self, client: AsyncClient, repo: Repository, stop_worker: None):
        meta = await repo.upsert_metadata(number="BN-001")
        assert meta.id is not None
        on = await client.post("metadata/batch/scrape", json={"ids": [meta.id], "no_organize": True})
        assert on.status_code == 202
        task = await repo.get_task(on.json()["task_ids"][0])
        assert task is not None and task.payload["no_organize"] is True
        assert "reimport_reset" not in task.payload  # 只要不整理, 不连带重导
        off = await client.post("metadata/batch/scrape", json={"ids": [meta.id], "no_organize": False})
        task = await repo.get_task(off.json()["task_ids"][0])
        assert task is not None and "no_organize" not in task.payload
        both = await client.post(
            "metadata/batch/scrape", json={"ids": [meta.id], "no_organize": False, "reimport_reset": True}
        )
        task = await repo.get_task(both.json()["task_ids"][0])
        assert task is not None and task.payload["no_organize"] is True  # 重导仍强制不整理

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_scrape_passes_reimport(self, client: AsyncClient, repo: Repository, stop_worker: None):
        bound = await repo.upsert_metadata(number="BR-001")
        unbound = await repo.upsert_metadata(number="BR-002")
        assert bound.id is not None and unbound.id is not None
        await repo.create_media_file(library_id=1, path="/a/BR-001.mp4", metadata_id=bound.id)
        with_duration = await repo.create_media_file(
            library_id=1, path="/b/BR-001.mp4", metadata_id=bound.id, duration=3600.0
        )
        resp = await client.post(
            "metadata/batch/scrape",
            json={"ids": [bound.id, unbound.id], "reimport_reset": True, "reimport_fields": ["plot", "tags", "title"]},
        )
        assert resp.status_code == 202
        payloads = {}
        for task_id in resp.json()["task_ids"]:
            task = await repo.get_task(task_id)
            assert task is not None
            payloads[task.payload["number"]] = task.payload
        assert payloads["BR-001"]["reimport_reset"] is True
        assert payloads["BR-001"]["reimport_fields"] == ["plot", "tags", "title"]
        # 同按条目重刮的选法: 优先能读出时长的文件 (不是最小 id); 强制读旧 NFO, 不排整理
        assert payloads["BR-001"]["media_file_id"] == with_duration.id
        assert payloads["BR-001"]["legacy_nfo"] is True and payloads["BR-001"]["no_organize"] is True
        assert payloads["BR-002"]["reimport_reset"] is True and payloads["BR-002"]["media_file_id"] is None
        assert payloads["BR-002"]["no_organize"] is True and "legacy_nfo" not in payloads["BR-002"]

        plain = await client.post("metadata/batch/scrape", json={"ids": [bound.id]})
        task = await repo.get_task(plain.json()["task_ids"][0])
        assert task is not None
        assert not {"reimport_reset", "reimport_fields", "legacy_nfo", "no_organize"} & set(task.payload)
        assert task.payload["media_file_id"] is None
        # 只带范围、没开重导: 范围没有意义, 拒绝
        bad = await client.post("metadata/batch/scrape", json={"ids": [bound.id], "reimport_fields": ["plot"]})
        assert bad.status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_user_tags(self, client: AsyncClient, repo: Repository):
        tags, _created = await repo.ensure_user_tags(["watched"])
        tag = tags[0]
        assert tag.id is not None
        m1 = await repo.upsert_metadata(number="BT-001")
        m2 = await repo.upsert_metadata(number="BT-002")
        assert m1.id is not None and m2.id is not None
        resp = await client.post(
            "metadata/batch/user-tags",
            json={"ids": [m1.id, m2.id, 9999], "user_tag_ids": [tag.id], "action": "attach"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"changed": 2, "unchanged": 0, "missing": 1, "skipped": 0}
        detail = await client.get(f"metadata/{m1.id}")
        assert any(t["name"] == "watched" for t in detail.json()["user_tags"])

        detach = await client.post(
            "metadata/batch/user-tags",
            json={"ids": [m1.id, m2.id], "user_tag_ids": [tag.id], "action": "detach"},
        )
        assert detach.json() == {"changed": 2, "unchanged": 0, "missing": 0, "skipped": 0}
        # 未挂载的条目在 detach 时计入 unchanged, 不是错误
        assert (
            await client.post(
                "metadata/batch/user-tags", json={"ids": [m1.id], "user_tag_ids": [tag.id], "action": "detach"}
            )
        ).json() == {"changed": 0, "unchanged": 1, "missing": 0, "skipped": 0}
        # 未知标签是请求级错误, 整请求不生效
        unknown = await client.post(
            "metadata/batch/user-tags", json={"ids": [m1.id], "user_tag_ids": [9999], "action": "attach"}
        )
        assert unknown.status_code == 404
        assert (
            await client.post("metadata/batch/user-tags", json={"ids": [m1.id], "user_tag_ids": [], "action": "attach"})
        ).status_code == 422
        assert (
            await client.post(
                "metadata/batch/user-tags", json={"ids": [m1.id], "user_tag_ids": [tag.id], "action": "bogus"}
            )
        ).status_code == 422
        assert (
            await client.post(
                "metadata/batch/user-tags", json={"ids": [], "user_tag_ids": [tag.id], "action": "attach"}
            )
        ).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_favorite_resolves_configured_tag(self, client: AsyncClient, repo: Repository):
        """收藏由服务端按配置解析标签: 标签不存在则新建, 已有则复用, 重复收藏计入 unchanged."""
        m1 = await repo.upsert_metadata(number="FAV-001")
        m2 = await repo.upsert_metadata(number="FAV-002")
        assert m1.id is not None and m2.id is not None

        first = await client.post("metadata/batch", json={"ids": [m1.id], "action": "favorite"})
        assert first.status_code == 200
        assert first.json() == {"changed": 1, "unchanged": 0, "deleted": 0, "missing": 0, "skipped": 0}
        detail = await client.get(f"metadata/{m1.id}")
        assert detail.json()["metadata"]["is_favorite"] is True
        assert [tag["name"] for tag in detail.json()["user_tags"]] == ["收藏"]

        # 再标一次: 已处于目标态, 计入 unchanged 而不是重复挂载
        again = await client.post("metadata/batch", json={"ids": [m1.id], "action": "favorite"})
        assert again.json()["changed"] == 0
        assert again.json()["unchanged"] == 1
        assert len((await client.get(f"metadata/{m1.id}")).json()["user_tags"]) == 1

        # 另一部影片复用同一个标签行
        second = await client.post("metadata/batch", json={"ids": [m2.id], "action": "favorite"})
        assert second.json()["changed"] == 1
        tag = await repo.find_user_tag("收藏")
        assert tag is not None and tag.id is not None
        listings = await repo.list_metadata(user_tag_ids=[tag.id], limit=10)
        assert {item.number for item in listings[0]} == {"FAV-001", "FAV-002"}

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unfavorite_detaches_and_reports_missing(self, client: AsyncClient, repo: Repository):
        """取消收藏只卸载挂载行, 标签实体保留; 不存在的 id 与请求内重复 id 各自计数."""
        m1 = await repo.upsert_metadata(number="FAV-DEL-001")
        assert m1.id is not None
        await client.post("metadata/batch", json={"ids": [m1.id], "action": "favorite"})

        resp = await client.post("metadata/batch", json={"ids": [m1.id, m1.id, 9999], "action": "unfavorite"})
        assert resp.status_code == 200
        assert resp.json() == {"changed": 1, "unchanged": 0, "deleted": 0, "missing": 1, "skipped": 1}
        detail = await client.get(f"metadata/{m1.id}")
        assert detail.json()["metadata"]["is_favorite"] is False
        assert detail.json()["user_tags"] == []
        assert await repo.find_user_tag("收藏") is not None

        assert (await client.post("metadata/batch", json={"ids": [m1.id], "action": "unfavorite"})).json()[
            "unchanged"
        ] == 1

    @pytest.mark.asyncio(loop_scope="function")
    async def test_unfavorite_does_not_create_tag(self, client: AsyncClient, repo: Repository):
        """从未收藏时卸载不凭空建出标签行, 只计入 unchanged."""
        m1 = await repo.upsert_metadata(number="FAV-NEW-001")
        assert m1.id is not None
        resp = await client.post("metadata/batch", json={"ids": [m1.id], "action": "unfavorite"})
        assert resp.json() == {"changed": 0, "unchanged": 1, "deleted": 0, "missing": 0, "skipped": 0}
        assert await repo.find_user_tag("收藏") is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_favorite_follows_configured_name(self, client: AsyncClient, repo: Repository):
        """改名不迁移既有标记: 旧标记留在旧标签, 收藏态按当前配置的名称判定."""
        m1 = await repo.upsert_metadata(number="FAV-REN-001")
        m2 = await repo.upsert_metadata(number="FAV-REN-002")
        assert m1.id is not None and m2.id is not None

        await client.post("metadata/batch", json={"ids": [m1.id], "action": "favorite"})
        patched = await client.patch("config", json={"feature_tags": {"favorite": "  红心  "}})
        assert patched.status_code == 200
        assert patched.json()["feature_tags"]["favorite"] == "红心"

        await client.post("metadata/batch", json={"ids": [m2.id], "action": "favorite"})
        assert [t["name"] for t in (await client.get(f"metadata/{m1.id}")).json()["user_tags"]] == ["收藏"]
        assert [t["name"] for t in (await client.get(f"metadata/{m2.id}")).json()["user_tags"]] == ["红心"]
        assert (await client.get(f"metadata/{m1.id}")).json()["metadata"]["is_favorite"] is False
        assert (await client.get(f"metadata/{m2.id}")).json()["metadata"]["is_favorite"] is True

    @pytest.mark.asyncio(loop_scope="function")
    async def test_favorite_all_missing_creates_no_tag(self, client: AsyncClient, repo: Repository):
        """全部 id 都不存在时不留下标签行: 与 unfavorite 分支一致, 不凭空建标签."""
        resp = await client.post("metadata/batch", json={"ids": [999_998, 999_999], "action": "favorite"})
        assert resp.json() == {
            "changed": 0,
            "unchanged": 0,
            "deleted": 0,
            "missing": 2,
            "skipped": 0,
        }
        assert await repo.find_user_tag("收藏") is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_favorite_is_tri_state(self, client: AsyncClient, repo: Repository):
        """只有列表与详情填收藏态; 写接口留空, 表示本次响应不为该字段背书, 而不是「未收藏」."""
        m1 = await repo.upsert_metadata(number="FAV-ALL-001")
        assert m1.id is not None
        await client.post("metadata/batch", json={"ids": [m1.id], "action": "favorite"})

        listing = await client.get("metadata", params={"limit": 100})
        by_number = {item["number"]: item["is_favorite"] for item in listing.json()["items"]}
        assert by_number["FAV-ALL-001"] is True

        detail = await client.get(f"metadata/{m1.id}")
        assert detail.json()["metadata"]["is_favorite"] is True

        # 写接口不查标签, 因此回空而不是回 false — false 会被客户端当成「已取消收藏」.
        patched = await client.patch(f"metadata/{m1.id}", json={"title": "t"})
        assert patched.status_code == 200
        assert patched.json()["is_favorite"] is None

        locked = await client.put(f"metadata/{m1.id}/locks", json={"fields": []})
        assert locked.status_code == 200
        assert locked.json()["is_favorite"] is None

    @pytest.mark.asyncio(loop_scope="function")
    async def test_batch_rejects_unknown_action_and_extra_fields(self, client: AsyncClient, repo: Repository):
        """动作名缺失或非法、空 id 列表、超上限都是 422."""
        m1 = await repo.upsert_metadata(number="FAV-BAD-001")
        assert m1.id is not None
        cases = (
            {"ids": [m1.id], "action": "bogus"},
            {"ids": [m1.id]},
            {"ids": [], "action": "favorite"},
            {"ids": list(range(1001)), "action": "favorite"},
        )
        for body in cases:
            assert (await client.post("metadata/batch", json=body)).status_code == 422, body
