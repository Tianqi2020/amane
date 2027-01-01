"""/schedules 端点测试"""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import RoutineType, TaskType

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.db.repository import Repository


class TestSchedules:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_crud_and_trigger(self, client: AsyncClient, repo: Repository):
        empty = await client.get("schedules")
        assert empty.status_code == 200
        assert empty.json()["items"] == []
        assert empty.json()["total"] == 0

        created = await client.post(
            "schedules",
            json={
                "cron": "0 */6 * * *",
                "submission": {"type": "cleanup", "remove_missing_files": False},
            },
        )
        assert created.status_code == 201
        data = created.json()
        assert data["cron"] == "0 */6 * * *"
        assert data["task_type"] == "cleanup"
        assert data["enabled"] is True
        assert data["payload"]["remove_missing_files"] is False
        assert data["payload"]["type"] == "cleanup"
        assert data["payload"]["remove_unreferenced_resources"] is True
        fetched = await client.get(f"schedules/{data['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["id"] == data["id"]
        assert (await client.get("schedules/9999")).status_code == 404

        named = await client.post(
            "schedules",
            json={
                "cron": "0 8 * * *",
                "name": "daily",
                "enabled": False,
                "submission": {"type": "cleanup"},
            },
        )
        assert named.json()["name"] == "daily"
        assert named.json()["enabled"] is False

        upscale = await client.post(
            "schedules", json={"cron": "0 3 * * *", "submission": {"type": "upscale", "limit": 50}}
        )
        assert upscale.status_code == 201
        assert upscale.json()["task_type"] == "upscale"
        assert upscale.json()["payload"]["limit"] == 50

        rescrape = await client.post(
            "schedules",
            json={
                "cron": "0 4 * * *",
                "submission": {"type": "rescrape", "limit": 10, "targets": ["metadata", "actor"]},
            },
        )
        assert rescrape.status_code == 201
        assert rescrape.json()["task_type"] == "rescrape"
        assert set(rescrape.json()["payload"]["targets"]) == {"metadata", "actor"}
        assert isinstance(rescrape.json()["payload"]["targets"], list)

        semantic = await client.post(
            "schedules", json={"cron": "0 3 * * *", "submission": {"type": "semantic_index", "limit": 20}}
        )
        assert semantic.status_code == 201
        assert semantic.json()["task_type"] == "semantic_index"
        assert semantic.json()["payload"] == {
            "type": "semantic_index",
            "limit": 20,
            "force": False,
            "kinds": ["cover", "still"],
        }

        series = await client.post("schedules", json={"cron": "0 4 * * 1", "submission": {"type": "series_refresh"}})
        assert series.status_code == 201
        assert series.json()["task_type"] == "series_refresh"
        assert series.json()["payload"] == {
            "type": "series_refresh",
            "series_id": None,
            "catalog_id": None,
            "catalog_ids": [],
            "subscribed_only": False,
            "subscribe": False,
            "reclassify": False,
            "prune_links": False,
            "dry_run": False,
        }

        refresh = await client.post(
            "schedules",
            json={"cron": "0 3 1 * *", "submission": {"type": "actor_refresh"}},
        )
        assert refresh.status_code == 201
        assert refresh.json()["task_type"] == "actor_refresh"
        assert refresh.json()["enabled"] is False
        assert refresh.json()["payload"] == {"type": "actor_refresh", "only_with_works": True}
        # 显式启用生效; 其它类型缺省仍为启用 (上面的 cleanup 等).
        explicit = await client.post(
            "schedules",
            json={"cron": "0 3 1 * *", "enabled": True, "submission": {"type": "actor_refresh"}},
        )
        assert explicit.json()["enabled"] is True

        poster = await client.post(
            "schedules",
            json={
                "cron": "0 5 * * *",
                "enabled": False,
                "submission": {"type": "poster_upscale", "library_id": 2, "limit": 30},
            },
        )
        assert poster.status_code == 201
        assert poster.json()["task_type"] == "poster_upscale"
        assert poster.json()["enabled"] is False
        assert poster.json()["payload"] == {
            "type": "poster_upscale",
            "library_id": 2,
            "media_file_ids": None,
            "limit": 30,
            "window_start": "02:00",
            "window_end": "08:00",
            "deadline": None,
            "force": False,
        }
        # 手动立即补做: 直接提交同类型任务
        manual = await client.post("tasks", json={"type": "poster_upscale", "limit": 5, "force": True})
        assert manual.status_code in (200, 201, 202)
        queued = await repo.list_tasks(task_types=[TaskType.POSTER_UPSCALE])
        assert len(queued) == 1
        assert queued[0].payload["limit"] == 5 and queued[0].payload["force"] is True

        # 手动提交也带窗口 (曾经丢了 window_start); 窗口须成对给出, 只给一个 422
        windowed = await client.post(
            "tasks",
            json={"type": "poster_upscale", "window_start": "02:00", "window_end": "08:00", "deadline": None},
        )
        assert windowed.status_code in (200, 201, 202)
        latest = (await repo.list_tasks(task_types=[TaskType.POSTER_UPSCALE]))[0]
        assert (latest.payload["window_start"], latest.payload["window_end"]) == ("02:00", "08:00")
        for half in ({"window_start": "02:00"}, {"window_end": "08:00"}):
            assert (await client.post("tasks", json={"type": "poster_upscale", **half})).status_code == 422

        listed = await client.get("schedules")
        assert listed.json()["total"] == 9

        sched = await repo.create_schedule(cron="0 0 * * *", task_type=RoutineType.CLEANUP, payload={}, name="old")
        sparse = await client.get(f"schedules/{sched.id}")
        assert sparse.json()["payload"] == {
            "type": "cleanup",
            "remove_missing_files": True,
            "remove_unreferenced_resources": True,
        }
        patched = await client.patch(f"schedules/{sched.id}", json={"name": "updated", "enabled": False})
        assert patched.json()["name"] == "updated"
        assert patched.json()["enabled"] is False
        meta = await client.patch(f"schedules/{sched.id}", json={"name": "renamed", "cron": "0 6 * * *"})
        assert meta.json()["cron"] == "0 6 * * *"
        assert meta.json()["task_type"] == "cleanup"
        assert (await client.patch("schedules/9999", json={"name": "x"})).status_code == 404
        assert (await client.patch(f"schedules/{sched.id}", json={"cron": "bad"})).status_code == 422

        triggered = await client.post(f"schedules/{sched.id}/trigger")
        assert triggered.status_code == 200
        assert triggered.json()["next_run"] is not None
        assert (await client.post("schedules/9999/trigger")).status_code == 404

        deleted = await client.delete(f"schedules/{sched.id}")
        assert deleted.status_code == 204
        assert (await client.delete("schedules/9999")).status_code == 404

    def test_field_table_covers_every_routine_type(self):
        from amane.api.models.schedules import ROUTINE_SUBMISSION_FIELDS

        assert set(ROUTINE_SUBMISSION_FIELDS) == set(RoutineType)
        assert "remove_missing_files" in ROUTINE_SUBMISSION_FIELDS[RoutineType.CLEANUP]

    @pytest.mark.asyncio(loop_scope="function")
    async def test_stored_payload_with_retired_key_is_still_readable(self, client: AsyncClient, repo: Repository):
        """提交入口拒绝未知字段, 但库里存的旧计划载荷带已废弃的键时, 读出来不能失败."""
        sched = await repo.create_schedule(
            cron="0 0 * * *", task_type=RoutineType.CLEANUP, payload={"retired_option": 1}, name="old"
        )
        got = await client.get(f"schedules/{sched.id}")
        assert got.status_code == 200
        assert "retired_option" not in got.json()["payload"]
        assert (await client.get("schedules")).status_code == 200
        bad = await client.post(
            "schedules", json={"cron": "0 0 * * *", "submission": {"type": "cleanup", "retired_option": 1}}
        )
        assert bad.status_code == 422
        outer = await client.post("schedules", json={"cron": "0 0 * * *", "submission": {"type": "cleanup"}, "typo": 1})
        assert outer.status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_r18_import_schedule_only_carries_force(self, client: AsyncClient, repo: Repository):
        """(fork) 定时任务的 r18 导入没有「现在导入」「查不到也换库」; 库里旧载荷读出来也不带."""
        schema = (await client.get("schedules/schema")).json()
        fields = schema["$defs"]["R18ImportRoutineSubmission"]["properties"]
        assert set(fields) == {"type", "force"}
        assert "R18ImportSubmission" not in schema["$defs"]

        sched = await repo.create_schedule(
            cron="0 0 * * *",
            task_type=RoutineType.R18_IMPORT,
            payload={"force": True, "import_now": True, "allow_lost_hits": True},
            name="old",
        )
        got = await client.get(f"schedules/{sched.id}")
        assert got.status_code == 200
        assert got.json()["payload"] == {"type": "r18_import", "force": True}
        for key in ("import_now", "allow_lost_hits"):
            body = {"cron": "0 0 * * *", "submission": {"type": "r18_import", key: True}}
            assert (await client.post("schedules", json=body)).status_code == 422

    @pytest.mark.asyncio(loop_scope="function")
    async def test_rejects_invalid_payloads(self, client: AsyncClient):
        assert (
            await client.post("schedules", json={"cron": "invalid", "submission": {"type": "cleanup"}})
        ).status_code == 422
        assert (
            await client.post("schedules", json={"cron": "0 * * * *", "submission": {"type": "invalid_type"}})
        ).status_code == 422
        assert (
            await client.post(
                "schedules", json={"cron": "0 * * * *", "submission": {"type": "rescrape", "targets": []}}
            )
        ).status_code == 422


@pytest.mark.asyncio(loop_scope="function")
async def test_new_series_refresh_is_disabled_and_poster_upscale_has_night_window(client: AsyncClient) -> None:
    """(fork) 系列清单刷新的定时任务建好但不启用 (用户 12-09); 海报超分默认 02:00-08:00 (用户 12-10)."""

    async def create(**submission: object) -> dict:
        response = await client.post("schedules", json={"cron": "0 2 * * *", "submission": submission})
        assert response.status_code == 201
        return response.json()

    assert (await create(type="series_refresh"))["enabled"] is False
    poster = await create(type="poster_upscale")
    assert poster["enabled"] is True
    assert (poster["payload"]["window_start"], poster["payload"]["window_end"]) == ("02:00", "08:00")
    # 自己给的 (含清空) 照给的.
    cleared = await create(type="poster_upscale", window_start=None, window_end=None)
    assert cleared["payload"]["window_start"] is None
    own = await create(type="poster_upscale", window_start="01:00", window_end="05:00")
    assert own["payload"]["window_start"] == "01:00"
