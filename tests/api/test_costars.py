"""共演处置记录 (第二层): 刮削写入并整组替换, 接口列出, 撤回后重刮不再补 (台账 Q142)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


def _entry(name: str, status: str, reason: str | None = None) -> dict:
    return {
        "name": name,
        "status": status,
        "reason": reason,
        "sources": ["javdb", "avbase"],
        "groups": ["javdb", "avbase"],
        "written": {"javdb": name, "avbase": name},
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_records_replace_per_scrape_and_revoked_rows_stay(repo: Repository, client: AsyncClient) -> None:
    meta = await repo.upsert_metadata(number="ABC-123", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("甲", "adopted"), _entry("乙", "pending", "single_source")])
    listed = (await client.get(f"metadata/{meta.id}/costars")).json()["items"]
    assert [(i["name"], i["status"], i["reason"]) for i in listed] == [
        ("乙", "pending", "single_source"),
        ("甲", "adopted", None),
    ]

    revoked = await client.post(f"metadata/{meta.id}/costars/revoke", json={"name": "甲"})
    assert revoked.status_code == 200
    assert {i["name"]: i["status"] for i in revoked.json()["items"]} == {"甲": "revoked", "乙": "pending"}
    assert await repo.revoked_costar_names(meta.id) == ["甲"]

    # 重刮: 整组替换, 撤回过的行保留且同名新行不再写.
    await repo.replace_costar_records(meta.id, [_entry("甲", "adopted"), _entry("丙", "adopted")])
    after = {i["name"]: i["status"] for i in (await client.get(f"metadata/{meta.id}/costars")).json()["items"]}
    assert after == {"甲": "revoked", "乙": "withdrawn", "丙": "adopted"}  # 不再判出的行留作历史

    assert (await client.post(f"metadata/{meta.id}/costars/revoke", json={"name": "无此人"})).status_code == 404
    assert (await client.get("metadata/99999/costars")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_cross_film_pending_list_adopt_revoke_and_unrevoke(repo: Repository, client: AsyncClient) -> None:
    a = await repo.upsert_metadata(number="ABC-123", title="甲片")
    b = await repo.upsert_metadata(number="ABC-124", title="乙片")
    assert a.id is not None and b.id is not None
    await repo.replace_costar_records(a.id, [_entry("甲", "pending", "single_source"), _entry("乙", "adopted")])
    await repo.replace_costar_records(b.id, [_entry("丙", "pending", "identity_ambiguous")])

    page = (await client.get("costars", params={"status": "pending", "limit": 1})).json()
    assert page["total"] == 2 and [(i["number"], i["name"]) for i in page["items"]] == [("ABC-123", "甲")]
    rest = (await client.get("costars", params={"status": "pending", "offset": 1})).json()["items"]
    assert [(i["number"], i["reason"]) for i in rest] == [("ABC-124", "identity_ambiguous")]

    pid = page["items"][0]["id"]
    assert (await client.post(f"costars/{pid}/adopt")).json() == {"id": pid, "status": "adopted"}
    assert await repo.approved_costar_names(a.id) == ["甲"]
    assert (await client.post(f"costars/{rest[0]['id']}/revoke")).json()["status"] == "revoked"
    assert (await client.get("costars", params={"status": "pending"})).json()["total"] == 0

    rid = rest[0]["id"]
    assert (await client.post(f"costars/{pid}/unrevoke")).status_code == 409  # 不是撤回状态
    assert (await client.post(f"costars/{rid}/unrevoke")).json() == {"id": rid, "status": "removed"}
    assert (await client.post("costars/99999/adopt")).status_code == 404
    assert (await client.post("costars/99999/unrevoke")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_previously_listed_pending_rows_are_no_longer_kept_by_the_next_replace(
    repo: Repository, client: AsyncClient
) -> None:
    """(fork, 用户 12-19 「旧NFO / 库里旧值不是证据」) 存量里的 ``previously_listed`` 待审行不再受保护: 下次刮削整组替换, 名单只由网上来源决定."""
    meta = await repo.upsert_metadata(number="ABC-124", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(
        meta.id, [_entry("甲", "pending", "previously_listed"), _entry("乙", "pending", "single_source")]
    )
    await repo.replace_costar_records(meta.id, [])
    items = (await client.get(f"metadata/{meta.id}/costars")).json()["items"]
    assert [(i["status"], i["reason"]) for i in items] == [("withdrawn", "no_longer_conflict")] * 2


@pytest.mark.asyncio(loop_scope="function")
async def test_replace_keeps_user_decisions_and_skips_the_same_person_by_actor_entity(
    repo: Repository, client: AsyncClient
) -> None:
    """用户采纳过的行保留; 新行与它是演员库里同一个实体 (写法不同) 就不再写第二行."""
    meta = await repo.upsert_metadata(number="ABC-125", title="t")
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("甲", "pending", "single_source")])
    rows = (await client.get(f"metadata/{meta.id}/costars")).json()["items"]
    assert (await client.post(f"costars/{rows[0]['id']}/adopt")).status_code == 200
    await repo.replace_costar_records(meta.id, [_entry("甲别名", "pending", "single_source")], {"甲": 7, "甲别名": 7})
    after = {
        i["name"]: (i["status"], i["reason"]) for i in (await client.get(f"metadata/{meta.id}/costars")).json()["items"]
    }
    assert list(after) == ["甲"]


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_group_by_actor_and_decide_the_whole_group(repo: Repository, client: AsyncClient) -> None:
    """同一个名字在几部片里待审: 按演员归组, 一次采纳 / 驳回整组."""
    a = await repo.upsert_metadata(number="ABC-123", title="甲片")
    b = await repo.upsert_metadata(number="ABC-124", title="乙片")
    assert a.id is not None and b.id is not None
    await repo.replace_costar_records(
        a.id, [_entry("甲", "pending", "single_source"), _entry("乙", "pending", "single_source")]
    )
    await repo.replace_costar_records(b.id, [_entry("甲", "pending", "single_source")])

    groups = (await client.get("costars/groups")).json()
    assert groups["total"] == 2 and groups["items"][0]["name"] == "甲" and groups["items"][0]["count"] == 2
    assert {f["number"] for f in groups["items"][0]["films"]} == {"ABC-123", "ABC-124"}

    ids = [f["record_id"] for f in groups["items"][0]["films"]]
    body = {"name": "甲", "action": "adopt", "record_ids": ids}
    done = (await client.post("costars/groups/decide", json=body)).json()
    assert done == {"action": "adopt", "records": 2, "skipped": []}
    after = (await client.get("costars", params={"status": "adopted"})).json()
    assert {(i["number"], i["name"]) for i in after["items"]} == {("ABC-123", "甲"), ("ABC-124", "甲")}
    assert (await client.get("costars/groups")).json()["total"] == 1
    missing = await client.post("costars/groups/decide", json={**body, "action": "revoke"})
    assert missing.status_code == 404
    assert (await client.get("costars", params={"status": "adopted"})).json()["total"] == 2  # 已处理的没被盖掉


@pytest.mark.asyncio(loop_scope="function")
async def test_pending_group_lists_every_film(repo: Repository, client: AsyncClient) -> None:
    """(fork) 一个名字涉及的影片全部列出, 界面才能展开列全."""
    for i in range(12):
        meta = await repo.upsert_metadata(number=f"ABC-{i:03d}")
        assert meta.id is not None
        await repo.replace_costar_records(meta.id, [_entry("甲", "pending", "single_source")])
    [group] = (await client.get("costars/groups")).json()["items"]
    assert group["count"] == len(group["films"]) == 12


@pytest.mark.asyncio
async def test_adopt_queues_an_offline_recompute_of_that_film(repo: Repository, client: AsyncClient) -> None:
    """(fork) 采纳后名单马上更新: 排一次这部片的缓存重算 (不联网、不整理)."""
    meta = await repo.upsert_metadata(number="ZZZ-009", actors=["甲"])
    assert meta.id is not None
    await repo.replace_costar_records(meta.id, [_entry("乙", "pending", "single_source")])
    record = (await client.get("costars", params={"status": "pending"})).json()["items"][0]
    assert (await client.post(f"costars/{record['id']}/adopt")).status_code == 200
    tasks = await repo.list_tasks(task_types=[TaskType.SCRAPE], limit=10)
    assert [(t.payload["number"], t.payload["offline"], t.payload["no_organize"]) for t in tasks] == [
        ("ZZZ-009", True, True)
    ]


@pytest.mark.asyncio(loop_scope="function")
async def test_group_decision_only_touches_the_records_the_user_saw(repo: Repository, client: AsyncClient) -> None:
    """(fork, Q403) 列表打开后新进的待审不被整组处理; 期间单条处理过的、别的名字的记录不动, 记进 ``skipped``."""
    films = []
    for number in ("ABC-201", "ABC-202", "ABC-203"):
        meta = await repo.upsert_metadata(number=number)
        assert meta.id is not None
        films.append(meta.id)
    await repo.replace_costar_records(films[0], [_entry("甲", "pending", "single_source")])
    await repo.replace_costar_records(
        films[1], [_entry("甲", "pending", "single_source"), _entry("乙", "pending", "single_source")]
    )
    groups = {g["name"]: g for g in (await client.get("costars/groups")).json()["items"]}
    seen = [f["record_id"] for f in groups["甲"]["films"]]
    other = groups["乙"]["films"][0]["record_id"]

    # 列表打开之后: 新进一条待审, 另一条被单条驳回.
    await repo.replace_costar_records(films[2], [_entry("甲", "pending", "single_source")])
    assert (await client.post(f"costars/{seen[0]}/revoke")).status_code == 200

    body = {"name": "甲", "action": "adopt", "record_ids": [*seen, other]}
    done = (await client.post("costars/groups/decide", json=body)).json()
    assert done == {"action": "adopt", "records": 1, "skipped": [seen[0], other]}
    pending = (await client.get("costars", params={"status": "pending"})).json()["items"]
    assert sorted((i["number"], i["name"]) for i in pending) == [("ABC-202", "乙"), ("ABC-203", "甲")]
    assert (await client.get("costars", params={"status": "revoked"})).json()["total"] == 1


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "body",
    [
        {"name": "甲", "action": "adopt"},
        {"name": "甲", "action": "adopt", "record_ids": []},
        {"name": "甲", "action": "adopt", "record_ids": [1], "ids": [2]},
    ],
)
async def test_group_decision_requires_record_ids(client: AsyncClient, body: dict) -> None:
    assert (await client.post("costars/groups/decide", json=body)).status_code == 422
