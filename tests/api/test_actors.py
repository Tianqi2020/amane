"""演员浏览 API 测试. 字段筛选 SQL 见 tests/db/test_actor_browse.py."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from PIL import Image
from sqlmodel import delete

from amane.db.models import Actor, ActorFieldReviewKind, FacetKind, Task, TaskType
from amane.db.repo_types import WriteMode
from amane.db.repos import ActorFieldReviewDraft, ActorIdentityDraft
from amane.enums import ActorGender
from amane.handlers.models import ActorScrapePayload

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


class TestActorsApi:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_hides_filmless_only_when_asked(self, client: AsyncClient, repo: Repository) -> None:
        await repo.upsert_metadata(number="ACT-NF-API", actors=["ApiHasFilm"])
        # (fork) 名单改掉的空条目写入时就清掉; 零作品演员直接建行
        async with repo._write_session() as session:
            session.add(Actor(name="ApiNoFilm"))
            await session.commit()

        # 后端默认与上游一致: 列出全部; 前端列表页传 include_filmless=false 才隐藏零作品演员.
        default = (await client.get("actors", params={"search": "Api"})).json()
        assert default["total"] == 2
        shown = (await client.get("actors", params={"search": "Api", "include_filmless": "false"})).json()
        assert [i["name"] for i in shown["items"]] == ["ApiHasFilm"]
        assert shown["total"] == 1

        everyone = (await client.get("actors", params={"search": "Api", "include_filmless": "true"})).json()
        assert {i["name"] for i in everyone["items"]} == {"ApiHasFilm", "ApiNoFilm"}
        assert everyone["total"] == 2
        filmless = next(i for i in everyone["items"] if i["name"] == "ApiNoFilm")
        assert filmless["count"] == 0

        # 三态参数 filmless: only 只看没作品的, 并盖过旧参数.
        only = (await client.get("actors", params={"search": "Api", "filmless": "only"})).json()
        assert [i["name"] for i in only["items"]] == ["ApiNoFilm"] and only["total"] == 1
        hidden = (
            await client.get("actors", params={"search": "Api", "filmless": "hide", "include_filmless": "true"})
        ).json()
        assert hidden["total"] == 1
        assert (await client.get("actors", params={"filmless": "nope"})).status_code == 422
        # (fork) 无信息 / 无头像 / 未知性别三态参数: 非法值 422, 合法值能叠加 (这两位演员都是无头像、性别未知)
        for key in ("no_info", "no_image", "unknown_gender"):
            assert (await client.get("actors", params={key: "nope"})).status_code == 422
        tri = (
            await client.get(
                "actors",
                params={"search": "Api", "no_image": "only", "unknown_gender": "only", "filmless": "include"},
            )
        ).json()
        assert tri["total"] == 2
        none_left = (
            await client.get("actors", params={"search": "Api", "unknown_gender": "hide", "filmless": "include"})
        ).json()
        assert none_left["total"] == 0

        # 与别的筛选叠加: 性别 unknown 两者都满足, 无头像也都满足, 总数跟着开关走.
        combo = (
            await client.get(
                "actors",
                params={"search": "Api", "gender": "unknown", "has_image": "false", "include_filmless": "false"},
            )
        ).json()
        assert combo["total"] == 1
        combo = (
            await client.get(
                "actors",
                params={"search": "Api", "gender": "unknown", "has_image": "false", "include_filmless": "true"},
            )
        ).json()
        assert combo["total"] == 2

    @pytest.mark.asyncio(loop_scope="function")
    async def test_list_detail_scrape_and_patch(self, client: AsyncClient, repo: Repository, stop_worker: None) -> None:
        await repo.upsert_metadata(number="ACT-BR-1", actors=["EmptyOne", "FilledOne"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        filled_id = next(a.id for a in actors if a.name == "FilledOne")
        assert filled_id is not None

        filled = await repo.get_actor(filled_id)
        assert filled is not None
        filled.birthday = "1991-01-01"
        filled.height = 160
        filled.image_urls = ["https://img.example/a.jpg"]
        filled.overview = "bio-not-for-list"
        await repo.save_actor(filled, aliases=["HiddenFromList"])

        resp = await client.get("actors")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] >= 2
        names = {i["name"] for i in body["items"]}
        assert "EmptyOne" in names and "FilledOne" in names
        listed = next(i for i in body["items"] if i["id"] == filled_id)
        assert listed["overview"] is None
        assert listed["aliases"] == []
        assert listed["image_urls"] == ["https://img.example/a.jpg"]

        detail = await client.get(f"actors/{filled_id}")
        assert detail.status_code == 200
        assert detail.json()["birthday"] == "1991-01-01"
        assert detail.json()["gender"] == "unknown"
        assert detail.json()["count"] >= 1
        assert detail.json()["overview"] == "bio-not-for-list"
        assert detail.json()["aliases"] == ["HiddenFromList"]
        assert "raw" in detail.json()

        patched = await client.patch(
            f"actors/{filled_id}",
            json={
                "overview": "edited bio",
                "gender": "female",
                "image_urls": ["https://img.example/b.jpg", "https://img.example/a.jpg"],
                "birthday": None,
            },
        )
        assert patched.status_code == 200
        body = patched.json()
        assert body["overview"] == "edited bio"
        assert body["gender"] == "female"
        assert body["image_urls"][0] == "https://img.example/b.jpg"
        assert body["birthday"] is None

        empty_patch = await client.patch(f"actors/{filled_id}", json={})
        assert empty_patch.status_code == 422

        scrape = await client.post(f"actors/{filled_id}/scrape")
        assert scrape.status_code == 202
        assert scrape.json()["type"] == "actor_scrape"
        assert scrape.json()["payload"]["actor_id"] == filled_id
        assert set(scrape.json()["payload"]["use_cache"]) == {"metadata", "trans"}

        force = await client.post(f"actors/{filled_id}/scrape", json={"use_cache": []})
        assert force.status_code == 202
        assert force.json()["id"] == scrape.json()["id"]

        missing = await client.get("actors/99999")
        assert missing.status_code == 404

        missing_patch = await client.patch("actors/99999", json={"overview": "x"})
        assert missing_patch.status_code == 404

        bad_bday = await client.patch(f"actors/{filled_id}", json={"birthday": "not-a-date"})
        assert bad_bday.status_code == 422

        norm_bday = await client.patch(f"actors/{filled_id}", json={"birthday": "1991年1月1日"})
        assert norm_bday.status_code == 200
        assert norm_bday.json()["birthday"] == "1991-01-01"

        inverted = await client.get("actors", params={"height_min": 200, "height_max": 150})
        assert inverted.status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_actor_locks(self, client: AsyncClient, repo: Repository) -> None:
        """锁端点 / PATCH 自动上锁 / 锁列不可经 PATCH 写 / clear-person 整体重置."""
        await repo.upsert_metadata(number="ACT-LOCK-1", actors=["Locky"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        actor_id = next(a.id for a in actors if a.name == "Locky")
        assert actor_id is not None

        # 手动 PATCH 自动把写入字段并入锁; 请求携带 locked_fields 被忽略.
        patched = await client.patch(f"actors/{actor_id}", json={"overview": "bio", "locked_fields": []})
        assert patched.status_code == 200
        assert patched.json()["overview"] == "bio"
        assert patched.json()["locked_fields"] == ["overview"]

        # PUT /locks 整体替换: 重复值去重且按枚举声明序; 别名同属可锁集合.
        locked = await client.put(
            f"actors/{actor_id}/locks", json={"fields": ["aliases", "image_urls", "gender", "gender"]}
        )
        assert locked.status_code == 200
        assert locked.json()["locked_fields"] == ["gender", "image_urls", "aliases"]

        # 自动刮削写入跳过锁定字段 (gender 被锁保留, 未锁定 birthday 正常写入).
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.gender = ActorGender.FEMALE
        actor.birthday = "2000-01-01"
        actor.field_sources = {"gender": "minnano"}
        saved = await repo.save_actor(actor)
        assert saved is not None
        assert saved.gender == "unknown"
        assert saved.birthday == "2000-01-01"

        bad = await client.put(f"actors/{actor_id}/locks", json={"fields": ["bogus"]})
        assert bad.status_code == 422
        assert (await client.put("actors/99999/locks", json={"fields": []})).status_code == 404

        # 清空信息: 字段 / 别名 / 刮削缓存清空并解除全部锁, name 与 gender 保留.
        aliased = await client.patch(
            f"actors/{actor_id}", json={"aliases": ["Nick"], "birthday": "1991-01-01", "gender": "female"}
        )
        assert aliased.status_code == 200
        seeded = await repo.get_actor(actor_id)
        assert seeded is not None
        seeded.raw = {"minnano": {"birthday": "1991-01-01"}}
        await repo.save_actor(seeded)

        cleared = await client.post(f"actors/{actor_id}/clear-person")
        assert cleared.status_code == 200
        body = cleared.json()
        assert body["name"] == "Locky"
        assert body["gender"] == "female"
        assert body["birthday"] is None
        assert body["aliases"] == []
        assert body["locked_fields"] == []
        assert body["raw"] == {}
        assert (await client.post("actors/99999/clear-person")).status_code == 404

    @pytest.mark.asyncio(loop_scope="function")
    async def test_actor_response_drops_unknown_locked_values(self, client: AsyncClient, repo: Repository) -> None:
        """库内非法存量锁值不使读路径 500, 并去重."""
        await repo.upsert_metadata(number="ACT-LOCK-2", actors=["Dirty"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        actor_id = next(a.id for a in actors if a.name == "Dirty")
        assert actor_id is not None
        async with repo._session() as session:
            row = await session.get(Actor, actor_id)
            assert row is not None
            row.locked_fields = ["birthday", "birthday", "bogus"]
            session.add(row)
            await session.commit()

        detail = await client.get(f"actors/{actor_id}")
        assert detail.status_code == 200
        assert detail.json()["locked_fields"] == ["birthday"]

        listed = await client.get("actors", params={"search": "Dirty"})
        assert listed.status_code == 200
        assert listed.json()["items"][0]["locked_fields"] == []

    @pytest.mark.asyncio(loop_scope="function")
    async def test_user_tags(self, client: AsyncClient, repo: Repository) -> None:
        """演员标签的挂载 / 卸载 / 筛选与详情响应; 未知标签是请求级 404."""
        await repo.upsert_metadata(number="ACT-UT-1", actors=["TagMe", "Other"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        tag_me = next(a.id for a in actors if a.name == "TagMe")
        other = next(a.id for a in actors if a.name == "Other")
        assert tag_me is not None and other is not None
        created = await client.post("facets/user_tag", json={"names": ["收藏", "稍后看"]})
        assert created.status_code == 200
        tag_id, later_id = [tag["id"] for tag in created.json()["items"]]

        attached = await client.post(
            "actors/batch/user-tags",
            json={"ids": [tag_me, other, 9999], "user_tag_ids": [tag_id, later_id], "action": "attach"},
        )
        assert attached.status_code == 200
        assert attached.json() == {"changed": 2, "unchanged": 0, "missing": 1}

        # 详情携带标签; 列表不携带
        detail = await client.get(f"actors/{tag_me}")
        assert detail.status_code == 200
        assert [t["name"] for t in detail.json()["user_tags"]] == ["收藏", "稍后看"]
        listed = await client.get("actors", params={"user_tag_ids": [tag_id]})
        assert listed.status_code == 200
        assert {i["name"] for i in listed.json()["items"]} == {"TagMe", "Other"}
        # 列表行不带标签 (与简介 / 别名同为一律留空, 标签只在详情填充)
        assert listed.json()["items"][0]["user_tags"] == []

        matches = await client.get(
            "actors", params={"user_tag_ids": [tag_id, *range(10000, 10100)], "user_tag_match": "any"}
        )
        assert matches.status_code == 200
        assert {item["name"] for item in matches.json()["items"]} == {"TagMe", "Other"}
        invalid = await client.get("actors", params={"user_tag_ids": [tag_id], "user_tag_match": "some"})
        assert invalid.status_code == 422
        error = invalid.json()["detail"][0]
        assert error["loc"] == ["query", "user_tag_match"]
        assert error["input"] == "some"

        # PATCH 之后响应仍带标签
        patched = await client.patch(f"actors/{tag_me}", json={"overview": "bio"})
        assert [t["name"] for t in patched.json()["user_tags"]] == ["收藏", "稍后看"]

        # 已处于目标态计入 unchanged; 未挂载的卸载同样是 unchanged
        again = await client.post(
            "actors/batch/user-tags", json={"ids": [tag_me], "user_tag_ids": [tag_id], "action": "attach"}
        )
        assert again.json() == {"changed": 0, "unchanged": 1, "missing": 0}
        removed = await client.post(
            "actors/batch/user-tags",
            json={"ids": [tag_me, other], "user_tag_ids": [tag_id, later_id], "action": "detach"},
        )
        assert removed.json() == {"changed": 2, "unchanged": 0, "missing": 0}
        assert (await client.get(f"actors/{tag_me}")).json()["user_tags"] == []

        unknown = await client.post(
            "actors/batch/user-tags", json={"ids": [tag_me], "user_tag_ids": [9999], "action": "attach"}
        )
        assert unknown.status_code == 404
        # 空入参两条都显式带 action, 否则 422 可能来自缺失字段而非长度约束
        assert (
            await client.post("actors/batch/user-tags", json={"ids": [], "user_tag_ids": [tag_id], "action": "attach"})
        ).status_code == 422
        assert (
            await client.post("actors/batch/user-tags", json={"ids": [tag_me], "user_tag_ids": [], "action": "attach"})
        ).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_crop_avatar(self, client: AsyncClient, repo: Repository, app: FastAPI) -> None:
        """外部源裁切 → 内部 URL 前插并保留原图; 再以内部源裁切; 边界与非法输入."""
        await repo.upsert_metadata(number="ACT-CROP-1", actors=["CropMe"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        actor_id = next(a.id for a in actors if a.name == "CropMe")
        actor = await repo.get_actor(actor_id)
        assert actor is not None
        actor.image_urls = ["https://img.example/orig.jpg"]
        await repo.save_actor(actor)

        async def fake_download(url: str, dest: Path, **kwargs: object) -> bool:
            dest.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (800, 538), "blue").save(dest)
            return True

        app.state.runtime.web_client.download = fake_download  # type: ignore[method-assign]

        first = await client.post(
            f"actors/{actor_id}/crop-avatar", json={"left": 0, "top": 0, "right": 400, "bottom": 538}
        )
        assert first.status_code == 200
        urls = first.json()["image_urls"]
        assert len(urls) == 2
        assert urls[0].startswith("/api/resources/")
        assert urls[1] == "https://img.example/orig.jpg"
        # 裁切写入 image_urls 并自动锁定.
        assert first.json()["locked_fields"] == ["image_urls"]

        # 主图已变: 再次裁切以上一层裁切结果为源, 追加新派生项并保留全部历史
        second = await client.post(
            f"actors/{actor_id}/crop-avatar", json={"left": 0, "top": 0, "right": 200, "bottom": 269}
        )
        assert second.status_code == 200
        second_urls = second.json()["image_urls"]
        assert second_urls[0].startswith("/api/resources/") and second_urls[0] != urls[0]
        assert second_urls[1:] == urls

        # 非法框 (left >= right) 在模型层拒绝
        inverted = await client.post(
            f"actors/{actor_id}/crop-avatar", json={"left": 100, "top": 0, "right": 50, "bottom": 100}
        )
        assert inverted.status_code == 422

        # 无图演员与不存在的演员
        await repo.upsert_metadata(number="ACT-CROP-2", actors=["NoImage"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        no_image_id = next(a.id for a in actors if a.name == "NoImage")
        no_image = await client.post(
            f"actors/{no_image_id}/crop-avatar", json={"left": 0, "top": 0, "right": 10, "bottom": 10}
        )
        assert no_image.status_code == 400
        assert "头像" in no_image.json()["detail"]
        missing = await client.post("actors/99999/crop-avatar", json={"left": 0, "top": 0, "right": 10, "bottom": 10})
        assert missing.status_code == 404

        # 顺时针 90°: 源为当前主图 (200x269), 旋转后宽高互换
        rotated = await client.post(
            f"actors/{actor_id}/crop-avatar",
            json={"left": 0, "top": 0, "right": 200, "bottom": 200, "rotation": 90},
        )
        assert rotated.status_code == 200
        assert rotated.json()["image_urls"][0] != second_urls[0]
        # 按未旋转尺寸的框在旋转后越界
        assert (
            await client.post(
                f"actors/{actor_id}/crop-avatar",
                json={"left": 0, "top": 0, "right": 269, "bottom": 200, "rotation": 90},
            )
        ).status_code == 400
        assert (
            await client.post(
                f"actors/{actor_id}/crop-avatar",
                json={"left": 0, "top": 0, "right": 200, "bottom": 200, "rotation": 180.5},
            )
        ).status_code == 422


class TestActorIdentityApi:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_identity_lists_records_and_reviews(
        self, client: AsyncClient, repo: Repository, stop_worker: None
    ) -> None:
        await repo.upsert_metadata(number="IDN-1", actors=["Someone"])
        actors, _ = await repo.list_facets(FacetKind.ACTOR)
        actor_id = next(a.id for a in actors if a.name == "Someone")
        assert actor_id is not None
        await repo.update_actor(actor_id, raw={"minnano": {"name": "別人", "source_url": "https://example.com/a/1"}})
        await repo.replace_actor_identity_records(
            actor_id,
            [
                ActorIdentityDraft(
                    site="minnano",
                    evidence="foreign",
                    status="foreign",
                    common_films=0,
                    listed_films=12,
                    reason="作品零重合",
                    detail={"films_in_window": 5},
                    snapshot_fetched_at=None,
                )
            ],
        )
        await repo.replace_actor_field_reviews(
            actor_id,
            [
                ActorFieldReviewDraft(
                    field="birthday",
                    kind=ActorFieldReviewKind.CONFLICT,
                    candidates={"1990-01-01": ["minnano"], "1991-01-01": ["javdb"]},
                    kept_value="1990-01-01",
                    reason="各执一词",
                )
            ],
        )

        resp = await client.get(f"actors/{actor_id}/identity")

        assert resp.status_code == 200
        body = resp.json()
        assert body["records"][0]["site"] == "minnano" and body["records"][0]["detail"] == {"films_in_window": 5}
        assert body["records"][0]["source_url"] == "https://example.com/a/1"
        assert body["reviews"][0]["field"] == "birthday" and body["reviews"][0]["status"] == "pending"
        assert (await client.get("actors/99999/identity")).status_code == 404


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param({}, {"ApiRecHasFilm", "ApiRecNoFilm"}, id="default-includes-filmless"),
        pytest.param({"only_with_works": True}, {"ApiRecHasFilm"}, id="only-with-works"),
    ],
)
@pytest.mark.asyncio(loop_scope="function")
async def test_recompute_queues_offline_scrapes(
    client: AsyncClient, repo: Repository, body: dict[str, bool], expected: set[str]
) -> None:
    """(fork) POST /actors/recompute: 按当前规则离线重算, 每位排一条离线演员刮削 (不联网、不补排整理)."""
    await repo.upsert_metadata(number="ACT-REC-API", actors=["ApiRecHasFilm"])
    async with repo._write_session() as session:
        session.add(Actor(name="ApiRecNoFilm"))
        await session.commit()
    async with repo._write_session() as session:
        await session.exec(delete(Task))  # 建档时自动排的刮削 (排队中的同一演员任务会被复用) 不算
        await session.commit()
    actors, _ = await repo.list_facets(FacetKind.ACTOR)
    names = {a.id: a.name for a in actors}

    resp = await client.post("actors/recompute", json=body)

    assert resp.status_code == 202, resp.text
    payloads = [
        ActorScrapePayload.model_validate(t.payload) for t in await repo.list_tasks(task_types=[TaskType.ACTOR_SCRAPE])
    ]
    assert resp.json() == {"queued": len(payloads)}
    assert {names[p.actor_id] for p in payloads} == expected
    assert all(p.offline and p.no_organize and not p.only_changed for p in payloads)


@pytest.mark.asyncio(loop_scope="function")
async def test_recompute_rejects_a_malformed_body(client: AsyncClient) -> None:
    resp = await client.post("actors/recompute", json={"only_with_works": "maybe"})
    assert resp.status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_null_provider_ids_never_crash(client: AsyncClient, repo: Repository) -> None:
    """(fork, 审查第 5 轮) 编号传空值: 接口回 422 (该列不许空), 助手工具走的仓库层当作清空, 都不抛 TypeError."""
    async with repo._write_session() as session:
        actor = Actor(name="虚构演员", provider_ids={"tmdb": "1"})
        session.add(actor)
        await session.commit()
        await session.refresh(actor)
    assert actor.id is not None
    assert (await client.patch(f"actors/{actor.id}", json={"provider_ids": None})).status_code == 422
    empty = await client.patch(f"actors/{actor.id}", json={"provider_ids": {}})
    assert empty.status_code == 200 and empty.json()["provider_ids"] == {}
    updates: dict[str, Any] = {"provider_ids": None}
    updated = await repo.update_actor(actor.id, mode=WriteMode.MANUAL, **updates)
    assert updated is not None and updated.provider_ids == {}
