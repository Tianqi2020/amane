"""JavLibrary 同步接口: 状态、手动触发 (开关 / 去重)、差异与决定、决定历史、想要筛选、想要清单分页."""

from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.db.repos import RemoteRow

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _enable(client: AsyncClient) -> None:
    assert (await client.patch("config", json={"javlibrary_sync": {"enabled": True}})).status_code == 200


async def test_status_defaults(client: AsyncClient) -> None:
    body = (await client.get("javlibrary-sync/status")).json()

    assert body["enabled"] is False and body["emby_configured"] is False
    assert body["running"] is False and body["last_run"] is None and body["last_emby"] is None
    assert (body["diff_total"], body["pending_total"], body["wanted_count"]) == (0, 0, 0)
    assert body["cloud_read_at"] is None


async def test_run_refused_while_disabled(client: AsyncClient, stop_worker: None) -> None:
    assert (await client.post("javlibrary-sync/run")).status_code == 409


async def test_run_enqueues_one_task_and_rejects_a_second(app: FastAPI, client: AsyncClient, repo: Repository) -> None:
    await _enable(client)
    # 改设置会重建并启动 worker, 所以改完再停: 否则任务可能在断言之前就执行完.
    await app.state.runtime.stop_workers(closing=False)

    first = await client.post("javlibrary-sync/run")

    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type == TaskType.JAVLIBRARY_SYNC
    assert (await client.post("javlibrary-sync/run")).status_code == 409
    assert (await client.get("javlibrary-sync/status")).json()["running"] is True


async def test_wanted_list_pages_and_validates_parameters(client: AsyncClient, repo: Repository) -> None:
    await repo.javlibrary_wanted_replace([(f"W-{i:02d}", f"javw{i:02d}") for i in range(5)])

    page = (await client.get("javlibrary-sync/wanted", params={"limit": 2, "offset": 1})).json()

    assert page["total"] == 5 and len(page["items"]) == 2
    item = page["items"][0]
    assert item["url"].endswith(f"/cn/?v={item['video_code']}")
    assert item["number"].startswith("W-") and item["first_seen_at"]
    assert (await client.get("javlibrary-sync/wanted", params={"limit": 0})).status_code == 422
    assert (await client.get("javlibrary-sync/wanted", params={"offset": -1})).status_code == 422
    assert (await client.get("javlibrary-sync/wanted", params={"offset": 99})).json()["items"] == []


async def test_status_reports_write_lock_and_test_mode(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    # 硬闸 12-15 已打开; 这里验证闸门关着时状态接口报 write_locked.
    monkeypatch.setattr("amane.javlibrary_sync.gateway.FAVORITE_TYPE_VERIFIED", False)
    body = (await client.get("javlibrary-sync/status")).json()
    assert body["write_locked"] is True and body["test_mode"] is False


async def test_emby_read_refused_without_a_media_server(client: AsyncClient) -> None:
    assert (await client.post("javlibrary-sync/emby-watched")).status_code == 409


async def test_diffs_say_the_account_was_never_read(client: AsyncClient, repo: Repository) -> None:
    await repo.upsert_metadata("NEW-001")
    body = (await client.get("javlibrary-sync/diffs")).json()
    assert body["cloud_read_at"] is None and body["items"] == [] and body["total"] == 0


async def _account(repo: Repository) -> None:
    """账号: CLD-001 标了拥有, =EV-002 标了看过."""
    await repo.javlibrary_remote_replace(
        [RemoteRow("CLD-001", "javcld001", owned=True), RemoteRow("CLD-002", "javcld002", watched=True)]
    )


async def test_diffs_decisions_history_and_clearing(client: AsyncClient, repo: Repository) -> None:
    await _account(repo)
    body = (await client.get("javlibrary-sync/diffs")).json()
    assert body["total"] == 2 and body["counts"]["owned_cloud_only"] == 1
    # 确认框的数字: 只撤看过; 账号拥有的不在「全部同步到账号」里
    assert body["sync_all"] == {
        "owned_add": 0,
        "watched_add": 0,
        "wanted_add": 0,
        "watched_remove": 1,
        "wanted_remove": 0,
    }
    assert body["actionable"] == body["counts"]
    assert (body["pending_total"], body["pending_writes"]) == (0, 0)
    paged = (await client.get("javlibrary-sync/diffs", params={"limit": 1, "offset": 1})).json()
    assert paged["total"] == 2 and [i["number"] for i in paged["items"]] == ["CLD-002"]
    first = body["items"][0]
    assert first["number"] == "CLD-001" and first["actions"] == ["to_cloud", "want", "ignore"]
    assert first["url"].endswith("/cn/?v=javcld001")
    only = (await client.get("javlibrary-sync/diffs", params={"category": "watched_cloud_only"})).json()
    assert [i["number"] for i in only["items"]] == ["CLD-002"]

    exported = await client.get("javlibrary-sync/diffs.csv")
    assert exported.content.startswith(b"\xef\xbb\xbf") and "CLD-001" in exported.text

    assert (await client.post("javlibrary-sync/decisions", json={"action": "ignore"})).status_code == 422
    everything = {"action": "to_cloud", "all": True}
    assert (await client.post("javlibrary-sync/decisions", json=everything)).status_code == 422
    result = (
        await client.post("javlibrary-sync/decisions", json=everything | {"seen": body["snapshots"]["all"]})
    ).json()
    # 「全部同步到账号」撤看过, 但不带上「账号拥有、本地没有」的那条
    assert (result["recorded"], result["pending"], result["not_applicable"]) == (1, 1, 1)
    seen = (await client.get("javlibrary-sync/diffs")).json()["snapshots"]["owned_cloud_only"]
    ignored = (
        await client.post(
            "javlibrary-sync/decisions", json={"action": "ignore", "category": "owned_cloud_only", "seen": seen}
        )
    ).json()
    assert ignored["recorded"] == 1
    after = (await client.get("javlibrary-sync/diffs")).json()
    assert after["total"] == 0 and after["pending_total"] == 1
    shown = (await client.get("javlibrary-sync/diffs", params={"include_skipped": True})).json()
    assert [i["skipped"] for i in shown["items"]] == [True]
    assert shown["counts"]["owned_cloud_only"] == 1 and shown["actionable"]["owned_cloud_only"] == 0

    for group in ("movie", "batch", "day"):
        history = (await client.get("javlibrary-sync/decisions/history", params={"group": group})).json()
        assert sum(len(g["items"]) for g in history["groups"]) == 2
        assert history["total"] == (1 if group == "day" else 2)

    removed = await client.request(
        "DELETE", "javlibrary-sync/decisions/history", json={"group": "movie", "keys": ["CLD-001"]}
    )
    assert removed.json() == {"removed": 1}
    assert (await client.get("javlibrary-sync/diffs")).json()["total"] == 1  # 清掉后再问
    assert (await client.request("DELETE", "javlibrary-sync/decisions/history", json={})).status_code == 422
    cleared = await client.request("DELETE", "javlibrary-sync/decisions/history", json={"all": True})
    assert cleared.json() == {"removed": 1}
    assert (await client.get("javlibrary-sync/diffs")).json()["total"] == 2  # 清掉待执行的 = 取消


async def test_bulk_decision_refused_when_the_list_changed(client: AsyncClient, repo: Repository) -> None:
    """(fork, Q431) 整类 / 全部只处理看过的那份: 之后账号里多了一条, 什么都不做."""
    await _account(repo)
    seen = (await client.get("javlibrary-sync/diffs")).json()["snapshots"]
    await repo.javlibrary_remote_replace(
        [
            RemoteRow("CLD-001", "javcld001", owned=True),
            RemoteRow("CLD-002", "javcld002", watched=True),
            RemoteRow("CLD-003", "javcld003", watched=True),
        ]
    )
    for scope, key in (({"all": True}, "all"), ({"category": "watched_cloud_only"}, "watched_cloud_only")):
        got = await client.post("javlibrary-sync/decisions", json={"action": "ignore", "seen": seen[key]} | scope)
        assert got.status_code == 409
    after = (await client.get("javlibrary-sync/diffs")).json()
    assert after["total"] == 3 and after["pending_total"] == 0


async def test_wanted_filter_and_flags_on_metadata(client: AsyncClient, repo: Repository, stop_worker: None) -> None:
    wanted = await repo.upsert_metadata("WNT-001")
    await repo.upsert_metadata("OTH-002")
    assert (await client.post("downloads", json={"numbers": ["WNT-001"], "source": "wanted"})).status_code == 202

    listed = (await client.get("metadata", params={"wanted": True})).json()

    assert [i["number"] for i in listed["items"]] == ["WNT-001"]
    assert listed["items"][0]["is_wanted"] is True and listed["items"][0]["is_owned"] is False
    detail = (await client.get(f"metadata/{wanted.id}")).json()
    assert detail["metadata"]["is_wanted"] is True


async def test_status_skips_the_comparison_while_the_sync_task_runs(
    client: AsyncClient, repo: Repository, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.patch("config", json={"javlibrary_sync": {"enabled": True}})
    await app.state.runtime.stop_workers(closing=False)
    assert (await client.post("javlibrary-sync/run")).status_code == 202

    def refuse(*_: object, **__: object) -> None:
        pytest.fail("任务在跑时不该做差异比对")

    monkeypatch.setattr("amane.api.routes.javlibrary_sync.review", refuse)
    body = (await client.get("javlibrary-sync/status")).json()

    assert (body["running"], body["diff_total"]) == (True, None)


async def test_clearable_watched_leaves_out_the_ones_from_emby(client: AsyncClient, repo: Repository) -> None:
    await repo.javlibrary_remote_replace([])
    await repo.watch_marks_set_javlibrary(["SEEN-001"])
    await repo.watch_marks_set_emby({"EMBY-002": None, "EMBY-003": None}, {"EMBY-002", "EMBY-003"})
    body = (await client.get("javlibrary-sync/diffs")).json()
    assert body["actionable"]["watched_local_only"] == 3
    assert body["clearable_watched"] == 1


async def test_csv_marks_the_ignored_rows_and_follows_the_category(client: AsyncClient, repo: Repository) -> None:
    """(Q301) 导出按所选类别; 忽略过的只在勾了时带出并写明."""
    await _account(repo)
    item = {"number": "CLD-001", "category": "owned_cloud_only"}
    await client.post("javlibrary-sync/decisions", json={"action": "ignore", "items": [item]})

    plain = (await client.get("javlibrary-sync/diffs.csv")).text
    assert "CLD-001" not in plain and "CLD-002" in plain
    params = {"include_skipped": True, "category": "owned_cloud_only"}
    shown = (await client.get("javlibrary-sync/diffs.csv", params=params)).text
    assert "CLD-002" not in shown
    [row] = [line for line in shown.splitlines() if line.startswith("CLD-001")]
    assert row.endswith(",忽略")
