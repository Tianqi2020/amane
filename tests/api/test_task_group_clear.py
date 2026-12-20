"""已结束的请求组能从「按请求」列表清掉: 只剩有意保留的任务 (刮削类记录 / 翻译失败) 时归档, 不再删任务与组行."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import RETAINED_TASK_NOTE, TaskGroupKind, TaskType
from amane.db.repos import RescueOutcome
from tests.helpers import finish_task

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")

_TR_FAILED = {"type": "scrape", "field_sources": {}, "failed_sites": [], "translation_failed": ["plot"]}


async def _done_scrape(repo: Repository, gid: int, number: str, result: dict | None = None) -> int:
    task = await repo.create_task(task_type=TaskType.SCRAPE, payload={"number": number}, group_id=gid)
    assert task.id is not None
    await finish_task(repo, task.id, result)
    return task.id


async def _screenshot_group(repo: Repository) -> tuple[int, dict[str, int]]:
    """批量重刮全部完成: 等审核 / 翻译失败 / 兜底站失败都有的组."""
    group = await repo.create_task_group(TaskGroupKind.RETRY, "批量重刮")
    gid = group.id or 0
    ids = {
        "plain": await _done_scrape(repo, gid, "SC-001"),
        "tr": await _done_scrape(repo, gid, "SC-002", _TR_FAILED),
        "rescue": await _done_scrape(repo, gid, "SC-003"),
    }
    movie = await repo.upsert_metadata(number="SC-003")
    out = RescueOutcome(site="surugaya", status="failed", reason="cloudflare_challenge", wanted=("actors",))
    await repo.record_rescue_outcomes(movie.id or 0, ids["rescue"], [out], fault_threshold=3)
    return gid, ids


def _group_ids(listed: dict) -> list[int]:
    return [g["id"] for g in listed["items"]]


async def test_finished_scrape_group_is_archived_and_hidden(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    gid, ids = await _screenshot_group(repo)
    assert gid in _group_ids((await client.get("task-groups")).json())

    res = (await client.post("task-groups/clear", json={"group_ids": [gid], "include_failed": True})).json()

    assert res["archived"] == 1 and res["skipped"] == 0 and res["cleared"] == 0
    assert res["deleted_tasks"] == 0
    assert res["skipped_retained"] == 3 and res["note"] == RETAINED_TASK_NOTE
    assert res["groups"][0]["archived"] is True and res["groups"][0]["removed"] is False
    # 默认列表不再显示, 带 include_archived 仍能看到 (标记为已归档).
    assert gid not in _group_ids((await client.get("task-groups")).json())
    shown = (await client.get("task-groups", params={"include_archived": True})).json()
    assert [g["archived"] for g in shown["items"] if g["id"] == gid] == [True]
    # 任务记录、组行、徽标依据都还在.
    for task_id in ids.values():
        assert await repo.get_task(task_id) is not None
    assert await repo.get_task_group(gid) is not None
    detail = (await client.get(f"task-groups/{gid}")).json()
    assert detail["translation_failed"] == 1 and detail["rescue_failed"] == 1
    rows = (await client.get(f"task-groups/{gid}/tasks", params={"translation_failed": True})).json()
    assert [i["id"] for i in rows["items"]] == [ids["tr"]]
    rows = (await client.get(f"task-groups/{gid}/tasks", params={"rescue_failed": True})).json()
    assert [i["id"] for i in rows["items"]] == [ids["rescue"]]
    assert (await client.get("tasks", params={"translation_failed": True})).json()["total"] == 1
    # 再清一次不重复计归档.
    again = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
    assert again["archived"] == 0


@pytest.mark.usefixtures("retain_nothing")
async def test_translation_failed_alone_also_archives(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    """刮削记录保留已结束 (补全来源库做过) 时, 翻译失败的任务仍留着, 组同样归档."""
    group = await repo.create_task_group(TaskGroupKind.RETRY, "批量重刮")
    gid = group.id or 0
    ok = await _done_scrape(repo, gid, "TF-001")
    bad = await _done_scrape(repo, gid, "TF-002", _TR_FAILED)
    res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
    assert (res["deleted_tasks"], res["archived"], res["skipped"]) == (1, 1, 0)
    assert res["skipped_translation_failed"] == 1
    assert await repo.get_task(ok) is None and await repo.get_task(bad) is not None
    assert gid not in _group_ids((await client.get("task-groups")).json())


async def test_active_or_failed_groups_are_not_archived(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    running = await repo.create_task_group(TaskGroupKind.RETRY, "进行中")
    await _done_scrape(repo, running.id or 0, "AC-001")
    queued = await repo.create_task(TaskType.SCRAPE, {"number": "AC-002"}, group_id=running.id)
    failed = await repo.create_task_group(TaskGroupKind.RETRY, "有失败")
    await _done_scrape(repo, failed.id or 0, "AC-003")
    bad = await repo.create_task(TaskType.SCRAPE, {"number": "AC-004"}, group_id=failed.id)
    await repo.fail_task(bad.id or 0, error="boom")

    res = (await client.post("task-groups/clear", json={"group_ids": [running.id, failed.id]})).json()
    assert res["archived"] == 0 and res["skipped"] == 2
    listed = _group_ids((await client.get("task-groups")).json())
    assert running.id in listed and failed.id in listed
    assert (await repo.get_task(queued.id or 0)) is not None  # 排队的绝不动
    assert (await repo.get_task(bad.id or 0)) is not None


async def test_archived_group_comes_back_with_new_activity(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    gid, _ = await _screenshot_group(repo)
    await client.post("task-groups/clear", json={"group_ids": [gid]})
    assert gid not in _group_ids((await client.get("task-groups")).json())
    await repo.create_task(TaskType.SCRAPE, {"number": "NEW-001"}, group_id=gid)
    assert gid in _group_ids((await client.get("task-groups")).json())


async def test_single_group_clear_follows_the_same_rules(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    gid, ids = await _screenshot_group(repo)
    res = await client.post(f"task-groups/{gid}/clear")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["archived"] == 1 and body["skipped_retained"] == 3 and body["deleted_tasks"] == 0
    assert gid not in _group_ids((await client.get("task-groups")).json())
    for task_id in ids.values():
        assert await repo.get_task(task_id) is not None


async def test_single_group_clear_deletes_a_fully_clearable_group(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SUBMIT, "清理")
    task = await repo.create_task(TaskType.CLEANUP, {}, group_id=group.id)
    await finish_task(repo, task.id or 0)
    body = (await client.post(f"task-groups/{group.id}/clear")).json()
    assert body["cleared"] == 1 and body["archived"] == 0 and body["deleted_tasks"] == 1
    assert await repo.get_task_group(group.id or 0) is None


async def test_single_group_clear_refuses_active_and_unknown_groups(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SUBMIT, "进行中")
    done = await repo.create_task(TaskType.CLEANUP, {}, group_id=group.id)
    await finish_task(repo, done.id or 0)
    queued = await repo.create_task(TaskType.CLEANUP, {}, group_id=group.id)
    res = await client.post(f"task-groups/{group.id}/clear")
    assert res.status_code == 409
    assert await repo.get_task(done.id or 0) is not None and await repo.get_task(queued.id or 0) is not None
    assert (await client.post("task-groups/987654/clear")).status_code == 404


async def test_single_group_clear_keeps_failed_unless_asked(
    client: AsyncClient, repo: Repository, stop_worker: None
) -> None:
    group = await repo.create_task_group(TaskGroupKind.SUBMIT, "失败")
    bad = await repo.create_task(TaskType.CLEANUP, {}, group_id=group.id)
    await repo.fail_task(bad.id or 0, error="boom")
    body = (await client.post(f"task-groups/{group.id}/clear", params={"include_failed": False})).json()
    assert body["deleted_tasks"] == 0 and body["skipped"] == 1 and body["archived"] == 0
    body = (await client.post(f"task-groups/{group.id}/clear")).json()
    assert body["deleted_tasks"] == 1 and body["cleared"] == 1


async def test_loose_group_is_archived_once_finished(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    """零散任务组按天分、不再常驻: 当天组里的任务都结束后可以清 (归档), 之后再有任务会新开当天组."""
    task = await repo.create_task(TaskType.SCRAPE, {"number": "LO-001"})
    await finish_task(repo, task.id or 0)
    gid = (await repo.get_task(task.id or 0)).group_id  # type: ignore[union-attr]
    res = (await client.post("task-groups/clear", json={"group_ids": [gid]})).json()
    assert res["archived"] == 1
    group = await repo.get_task_group(gid or 0)
    assert group is not None and group.archived_at is not None
