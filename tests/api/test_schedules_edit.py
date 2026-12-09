"""/schedules 编辑: cron 口径、重新启用、任务参数."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from amane.db.models import RoutineType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


@pytest.mark.asyncio(loop_scope="function")
async def test_created_schedule_is_local_time(client: AsyncClient) -> None:
    created = await client.post("schedules", json={"cron": "0 2 * * *", "submission": {"type": "cleanup"}})
    assert created.status_code == 201
    assert created.json()["cron_local"] is True


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_cron_switches_legacy_row_to_local(client: AsyncClient, repo: Repository) -> None:
    legacy = await repo.create_schedule(
        cron="0 3 * * *", cron_local=False, task_type=RoutineType.CLEANUP, payload={}, next_run=None
    )
    assert (await client.get(f"schedules/{legacy.id}")).json()["cron_local"] is False
    patched = await client.patch(f"schedules/{legacy.id}", json={"cron": "0 5 * * *"})
    assert patched.status_code == 200
    assert patched.json()["cron_local"] is True
    assert patched.json()["next_run"] is not None
    # 仅改名称不改口径.
    other = await repo.create_schedule(cron="0 3 * * *", cron_local=False, task_type=RoutineType.CLEANUP, payload={})
    renamed = await client.patch(f"schedules/{other.id}", json={"name": "n"})
    assert renamed.json()["cron_local"] is False


@pytest.mark.asyncio(loop_scope="function")
async def test_reenable_recomputes_stale_next_run(client: AsyncClient, repo: Repository) -> None:
    stale = datetime.now(UTC) - timedelta(days=5)
    schedule = await repo.create_schedule(
        cron="0 3 * * *", task_type=RoutineType.CLEANUP, payload={}, enabled=False, next_run=stale
    )
    resp = await client.patch(f"schedules/{schedule.id}", json={"enabled": True})
    assert resp.status_code == 200
    next_run = datetime.fromisoformat(resp.json()["next_run"])
    assert next_run > datetime.now(UTC)


@pytest.mark.asyncio(loop_scope="function")
async def test_patch_submission_same_type_updates_payload(client: AsyncClient, repo: Repository) -> None:
    # next_run 给定未来时刻: 为 None 时后台 cron tick 会先补算, 与本用例要断言的「只改名称/参数不动 next_run」竞争.
    future = datetime(2099, 1, 1, 3, 0, tzinfo=UTC)
    schedule = await repo.create_schedule(cron="0 3 * * *", task_type=RoutineType.UPSCALE, payload={}, next_run=future)
    before = (await client.get(f"schedules/{schedule.id}")).json()["next_run"]
    assert before is not None
    resp = await client.patch(
        f"schedules/{schedule.id}", json={"submission": {"type": "upscale", "limit": 7}, "name": "u"}
    )
    assert resp.status_code == 200
    assert resp.json()["payload"]["limit"] == 7
    assert resp.json()["name"] == "u"
    assert resp.json()["next_run"] == before
    stored = await repo.get_schedule(schedule.id or 0)
    assert stored is not None and stored.payload["limit"] == 7 and stored.payload["type"] == "upscale"


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize(
    "body",
    [
        {"submission": {"type": "cleanup"}},
        {"submission": {"type": "rescrape", "targets": []}},
        {"submission": {"type": "upscale", "limit": "many"}},
        {"submission": {"type": "nope"}},
        {"submission": None},
    ],
)
async def test_patch_submission_rejects_invalid(client: AsyncClient, repo: Repository, body: dict) -> None:
    schedule = await repo.create_schedule(cron="0 3 * * *", task_type=RoutineType.UPSCALE, payload={"limit": 3})
    resp = await client.patch(f"schedules/{schedule.id}", json=body)
    assert resp.status_code == 422
    stored = await repo.get_schedule(schedule.id or 0)
    assert stored is not None and stored.payload == {"limit": 3}
