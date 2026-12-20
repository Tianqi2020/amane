"""任务页「兜底站失败」筛选: 任务列表与任务分组都能只看记过未解决的兜底站失败的任务 (徽标同一判据)."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.db.repos import RescueOutcome

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _scrape(repo: Repository, number: str) -> int:
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": number})
    assert task.id is not None
    return task.id


async def _fail(repo: Repository, number: str, task_id: int) -> int:
    movie = await repo.upsert_metadata(number=number)
    assert movie.id is not None
    out = RescueOutcome(site="surugaya", status="failed", reason="cloudflare_challenge", wanted=("actors",))
    await repo.record_rescue_outcomes(movie.id, task_id, [out], fault_threshold=3)
    return movie.id


async def test_list_filters_tasks_with_unresolved_rescue_failures(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    bad = await _scrape(repo, "RES-001")
    good = await _scrape(repo, "RES-002")
    movie_id = await _fail(repo, "RES-001", bad)

    everything = {i["id"]: i["rescue_failed"] for i in (await client.get("tasks")).json()["items"]}
    assert everything[bad] is True and everything[good] is False

    filtered = (await client.get("tasks", params={"rescue_failed": True})).json()
    assert [i["id"] for i in filtered["items"]] == [bad]
    assert filtered["total"] == 1

    # 之后这个站对这部片有了答复: 失败行解决, 徽标与筛选一起消失
    await repo.record_rescue_outcomes(
        movie_id, 99, [RescueOutcome(site="surugaya", status="accepted")], fault_threshold=3
    )
    again = (await client.get("tasks", params={"rescue_failed": True})).json()
    assert again["items"] == [] and again["total"] == 0


async def test_group_counts_and_filters_rescue_failed(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    bad = await _scrape(repo, "RES-003")
    await _scrape(repo, "RES-004")
    await _fail(repo, "RES-003", bad)
    task = await repo.get_task(bad)
    assert task is not None and task.group_id is not None

    assert (await client.get(f"task-groups/{task.group_id}")).json()["rescue_failed"] == 1
    listed = (await client.get("task-groups")).json()["items"]
    assert [g["rescue_failed"] for g in listed if g["id"] == task.group_id] == [1]

    rows = (await client.get(f"task-groups/{task.group_id}/tasks", params={"rescue_failed": True})).json()
    assert [i["id"] for i in rows["items"]] == [bad]
    assert rows["total"] == 1
    # 不带参数时不受影响
    rows = (await client.get(f"task-groups/{task.group_id}/tasks")).json()
    assert rows["total"] == 2


async def test_filter_returns_chain_root_when_a_child_has_the_failure(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    parent = await repo.create_task(task_type=TaskType.REFRESH, payload={"library_id": 1})
    claimed = await repo.claim_next_task()
    assert claimed is not None and parent.id is not None
    kids = await repo.complete_task_with_followups(
        parent.id, result={}, followups=[("scrape:0", TaskType.SCRAPE, {"number": "RES-005"}, 0)]
    )
    assert kids[0].id is not None
    await _fail(repo, "RES-005", kids[0].id)

    roots = (await client.get("tasks", params={"rescue_failed": True})).json()
    assert [i["id"] for i in roots["items"]] == [parent.id]
    assert await repo.count_tasks(roots_only=True, rescue_failed=True) == 1


async def test_task_detail_lists_permanent_and_temporary_rescue_failures(
    client: AsyncClient, repo: Repository, stop_worker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 详情把固定失败 (不自动重试) 与暂时失败 (带下次自动重试时间) 分开标."""
    from amane import rescue_permanent

    # 请求失败类的固定失败目前真实配置里没有登记, 机制本身仍在: 临时登记一个
    monkeypatch.setattr(rescue_permanent, "_PERMANENT_REASONS", frozenset({("hmv", "age_verification")}))
    task_id = await _scrape(repo, "RES-010")
    movie = await repo.upsert_metadata(number="RES-010")
    assert movie.id is not None
    outcomes = [
        RescueOutcome(site="hmv", status="failed", reason="age_verification", wanted=("plot",)),
        RescueOutcome(site="wayback_dmm", status="failed", reason="rate_limited", wanted=("plot",)),
    ]
    await repo.record_rescue_outcomes(movie.id, task_id, outcomes, fault_threshold=99)
    body = (await client.get(f"tasks/{task_id}")).json()
    by_site = {f["site"]: f for f in body["rescue_failures"]}
    assert by_site["hmv"]["permanent"] is True and by_site["hmv"]["next_retry_at"] is None
    assert by_site["hmv"]["reason"] == "age_verification"
    assert by_site["wayback_dmm"]["permanent"] is False and by_site["wayback_dmm"]["next_retry_at"] is not None
