"""/genres: 类别表、改显示名 (库里的标签跟着改, NFO 按设置同步)、待审与改判."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.db.repo_types import GenreReviewDraft
from amane.enums import GenreMappingAction, GenreMappingOrigin
from amane.parsing.genre_canon import genre_key, load_genres, load_seed

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NTR = next(g.code for g in load_genres() if g.ja == "寝取り、寝取られ")
ATTR = next(g.code for g in load_genres() if g.zh == "单体作品")


@pytest.mark.asyncio(loop_scope="function")
async def test_catalog_lists_effective_names(client: AsyncClient) -> None:
    body = (await client.get("genres")).json()
    assert len(body["items"]) == 313
    ntr = next(i for i in body["items"] if i["code"] == NTR)
    assert (ntr["zh_cn"], ntr["jl_zh"], ntr["overridden"]) == ("NTR", "白天出轨", False)


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_then_reset_follows_library_tags_and_nfo(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("GNA-1", tags=["NTR", "剧情"])
    await repo.upsert_metadata("GNA-2", tags=["NTR"])

    renamed = await client.put(f"genres/{NTR}/name", json={"zh_cn": " 绿帽 "})

    assert renamed.status_code == 200
    body = renamed.json()
    assert (body["item"]["zh_cn"], body["item"]["overridden"]) == ("绿帽", True)
    assert (body["renamed_tag"], body["changed_metadata"]) == ("NTR", 2)
    for number, expected in [("GNA-1", ["绿帽", "剧情"]), ("GNA-2", ["绿帽"])]:
        meta = await repo.get_metadata_by_number(number)
        assert meta is not None and meta.tags == expected
    [task] = await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
    assert [(r["old"], r["new"]) for r in task.payload["renames"]] == [("NTR", "绿帽")]
    assert len(task.payload["metadata_ids"]) == 2

    reset = await client.delete(f"genres/{NTR}/name")

    assert reset.status_code == 200 and reset.json()["item"]["zh_cn"] == "NTR"
    meta = await repo.get_metadata_by_number("GNA-2")
    assert meta is not None and meta.tags == ["NTR"]


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_rejects_names_that_would_not_decide_back_to_the_genre(
    client: AsyncClient, repo: Repository
) -> None:
    await repo.upsert_metadata("GNB-1", tags=["NTR", "痴女"])
    await repo.upsert_metadata("GNB-2", tags=["绿帽"])  # 库里已有这个写法, 还没有映射
    await repo.upsert_metadata("GNB-3", tags=["寝取"])
    await repo.set_genre_mapping("绿帽客", GenreMappingAction.KEEP, GenreMappingOrigin.MANUAL, keep_name="绿帽客")
    await repo.upsert_metadata("GNB-4", tags=["绿帽客"])
    cases = [
        ("痴女", 409),  # 已是别的类别的显示名
        ("偷拍", 409),
        ("绿帽", 409),  # 库里已有同比对键、不属于本类别的标签
        ("绿帽客", 409),  # 已被手动判成表外分类
        ("寝取、绿帽", 422),  # 不许含分隔符 (会被拆成别名)
        ("寝取·绿帽", 422),
        ("x" * 41, 422),
    ]
    for name, status in cases:
        assert (await client.put(f"genres/{NTR}/name", json={"zh_cn": name})).status_code == status, name
    assert (await repo.list_genre_name_overrides()) == {}
    meta = await repo.get_metadata_by_number("GNB-1")
    assert meta is not None and meta.tags == ["NTR", "痴女"]
    # 只改属于本类别的影片, 其它影片的标签原样.
    ok = await client.put(f"genres/{NTR}/name", json={"zh_cn": "戴绿帽"})
    assert ok.status_code == 200 and ok.json()["changed_metadata"] == 2
    for number, expected in [
        ("GNB-1", ["戴绿帽", "痴女"]),
        ("GNB-3", ["戴绿帽"]),
        ("GNB-2", ["绿帽"]),
        ("GNB-4", ["绿帽客"]),
    ]:
        meta = await repo.get_metadata_by_number(number)
        assert meta is not None and meta.tags == expected


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(("code", "status"), [("不存在", 404), (ATTR, 400)], ids=["unknown-code", "attribute-category"])
async def test_rename_rejects_bad_code(client: AsyncClient, code: str, status: int) -> None:
    assert (await client.put(f"genres/{code}/name", json={"zh_cn": "x"})).status_code == status


@pytest.mark.asyncio(loop_scope="function")
async def test_review_list_and_manual_decision(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("GNB-1", tags=["羞辱"])
    await repo.upsert_metadata("GNB-2", tags=["羞辱"])
    await repo.set_genre_mapping(
        "羞辱", GenreMappingAction.REVIEW, GenreMappingOrigin.LLM, code=NTR, confidence=0.65, reason="拿不准"
    )

    listed = (await client.get("genres/reviews")).json()
    assert listed["total"] == 1
    item = listed["items"][0]
    assert (item["source_name"], item["film_count"], item["suggested_name"], item["reason"]) == (
        "羞辱",
        2,
        "NTR",
        "拿不准",
    )

    done = await client.put("genres/mappings", json={"source_name": "羞辱", "action": "map", "code": NTR})
    assert done.status_code == 204
    row = (await repo.get_genre_mappings([genre_key("羞辱")]))[genre_key("羞辱")]
    assert (row.action, row.origin, row.code) == (GenreMappingAction.MAP, GenreMappingOrigin.MANUAL, NTR)
    assert (await client.get("genres/reviews")).json()["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "body",
    [
        {"source_name": "羞辱", "action": "review"},
        {"source_name": "羞辱", "action": "map"},
        {"source_name": "羞辱", "action": "map", "code": ATTR},
        {"source_name": "羞辱", "action": "map", "code": "不存在"},
        {"source_name": "", "action": "keep"},
    ],
)
async def test_decision_rejects_invalid_requests(client: AsyncClient, body: dict[str, str]) -> None:
    assert (await client.put("genres/mappings", json=body)).status_code in (400, 404, 422)


@pytest.mark.asyncio(loop_scope="function")
async def test_review_rows_of_the_same_tag_merge_and_judgement_reaches_raw_names(
    client: AsyncClient, repo: Repository
) -> None:
    await repo.upsert_metadata("GNC-1", tags=["秘密写法"])
    await repo.upsert_metadata("GNC-2", tags=["ひみつの写法"])  # 影片上还留着原文
    await repo.add_genre_reviews([GenreReviewDraft("秘密写法", "ひみつの写法")])
    await repo.add_genre_reviews([GenreReviewDraft("ひみつの写法")])  # 另一条路径按原文记过一行

    listed = (await client.get("genres/reviews")).json()

    assert listed["total"] == 1  # 同一个标签只出一行
    item = listed["items"][0]
    assert (item["source_name"], item["raw_names"], item["film_count"]) == ("秘密写法", ["ひみつの写法"], 2)

    done = await client.put("genres/mappings", json={"source_name": "秘密写法", "action": "map", "code": NTR})
    assert done.status_code == 204
    rows = await repo.get_genre_mappings([genre_key("秘密写法"), genre_key("ひみつの写法")])
    assert {r.source_name: (r.action, r.origin) for r in rows.values()} == {
        "秘密写法": (GenreMappingAction.MAP, GenreMappingOrigin.MANUAL),
        "ひみつの写法": (GenreMappingAction.MAP, GenreMappingOrigin.MANUAL),
    }
    assert (await client.get("genres/reviews")).json()["total"] == 0


@pytest.mark.asyncio(loop_scope="function")
async def test_keep_can_join_an_existing_group_only(client: AsyncClient, repo: Repository) -> None:
    ok = await client.put("genres/mappings", json={"source_name": "某种后宫", "action": "keep", "keep_as": "后宫"})
    assert ok.status_code == 204
    row = (await repo.get_genre_mappings([genre_key("某种后宫")]))[genre_key("某种后宫")]
    assert (row.action, row.keep_name) == (GenreMappingAction.KEEP, "后宫")
    bad = await client.put("genres/mappings", json={"source_name": "某种后宫", "action": "keep", "keep_as": "没有的组"})
    assert bad.status_code == 400


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_leaves_review_suggestions_and_compound_parts_alone(client: AsyncClient, repo: Repository) -> None:
    await repo.set_genre_mapping(
        "羞辱", GenreMappingAction.REVIEW, GenreMappingOrigin.LLM, code=NTR, confidence=0.6, reason="拿不准"
    )
    await repo.upsert_metadata("GND-1", tags=["NTR", "羞辱", "寝取られ"])  # 寝取られ: 复合名拆出的部分, 只是建议

    renamed = await client.put(f"genres/{NTR}/name", json={"zh_cn": "戴绿帽"})

    assert renamed.status_code == 200 and renamed.json()["changed_metadata"] == 1
    meta = await repo.get_metadata_by_number("GND-1")
    assert meta is not None and meta.tags == ["戴绿帽", "羞辱", "寝取られ"]


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_remembers_the_previous_custom_name(client: AsyncClient, repo: Repository) -> None:
    await client.put(f"genres/{NTR}/name", json={"zh_cn": "戴绿帽"})
    await client.put(f"genres/{NTR}/name", json={"zh_cn": "绿帽子"})
    row = (await repo.get_genre_mappings([genre_key("戴绿帽")])).get(genre_key("戴绿帽"))
    assert row is not None and (row.action, row.origin, row.code) == (
        GenreMappingAction.MAP,
        GenreMappingOrigin.MANUAL,
        NTR,
    )


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_to_another_genres_old_name_explains_it(client: AsyncClient) -> None:
    other = next(g.code for g in load_genres() if g.ja == "痴女")
    await client.put(f"genres/{other}/name", json={"zh_cn": "荡妇型"})
    await client.put(f"genres/{other}/name", json={"zh_cn": "痴女型"})  # 「荡妇型」成了它的旧名

    clash = await client.put(f"genres/{NTR}/name", json={"zh_cn": "荡妇型"})

    assert clash.status_code == 409 and "旧名" in clash.json()["detail"] and "痴女" in clash.json()["detail"]


@pytest.mark.asyncio(loop_scope="function")
async def test_learned_genres_list_and_usable_as_target(client: AsyncClient, repo: Repository) -> None:
    await repo.add_learned_genres([("zzqq", "测试隐藏类别", "content")], "T-1")
    listed = (await client.get("genres/learned")).json()
    assert listed["total"] == 1
    item = listed["items"][0]
    assert {k: item[k] for k in ("code", "name", "kind", "source", "first_number")} == {
        "code": "zzqq",
        "name": "测试隐藏类别",
        "kind": "content",
        "source": "javlibrary",
        "first_number": "T-1",
    }
    mapped = await client.put("genres/mappings", json={"source_name": "某写法", "action": "map", "code": "zzqq"})
    assert mapped.status_code == 204
    renamed = await client.put("genres/zzqq/name", json={"zh_cn": "新名字"})
    assert renamed.status_code == 200 and renamed.json()["item"]["zh_cn"] == "新名字"
    assert (await client.put("genres/nope/name", json={"zh_cn": "x"})).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_manual_mapping_restores_seed(client: AsyncClient, repo: Repository) -> None:
    """撤销人工判定: 手动行删掉, 种子重新生效 (偶像艺人 种子是 mq; 手动写成别的代码后删除, 回到种子)."""
    seed_code = next(row.code for row in load_seed() if row.alias == "偶像艺人")
    assert (
        await client.put("genres/mappings", json={"source_name": "偶像艺人", "action": "map", "code": NTR})
    ).status_code == 204

    resp = await client.delete("genres/mappings", params={"source_name": "偶像艺人"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["removed"] == [{"source_name": "偶像艺人", "action": "map", "code": NTR, "keep_name": None}]
    assert (body["current_action"], body["current_code"], body["current_origin"]) == ("map", seed_code, "seed")
    row = (await repo.get_genre_mappings([genre_key("偶像艺人")]))[genre_key("偶像艺人")]
    assert (row.origin, row.code) == (GenreMappingOrigin.SEED, seed_code)


@pytest.mark.asyncio(loop_scope="function")
async def test_delete_only_touches_manual_rows(client: AsyncClient, repo: Repository) -> None:
    await repo.set_genre_mapping("羞辱", GenreMappingAction.REVIEW, GenreMappingOrigin.LLM, code=NTR, confidence=0.5)

    assert (await client.delete("genres/mappings", params={"source_name": "羞辱"})).status_code == 404
    assert (await client.delete("genres/mappings", params={"source_name": "从没见过"})).status_code == 404
    assert (await client.delete("genres/mappings", params={"source_name": ""})).status_code == 422
    row = (await repo.get_genre_mappings([genre_key("羞辱")]))[genre_key("羞辱")]
    assert row.origin is GenreMappingOrigin.LLM


@pytest.mark.asyncio(loop_scope="function")
async def test_rename_leaves_nfo_alone_when_sync_is_off(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("GNF-1", tags=["NTR"])
    assert (await client.patch("config", json={"facet_dedup": {"sync_nfo": False}})).status_code == 200

    assert (await client.put(f"genres/{NTR}/name", json={"zh_cn": "绿帽"})).status_code == 200

    meta = await repo.get_metadata_by_number("GNF-1")
    assert meta is not None and meta.tags == ["绿帽"]
    assert not await repo.list_tasks(task_types=[TaskType.NFO_FIELD_SYNC])
