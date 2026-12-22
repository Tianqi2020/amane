"""JavLibrary 同步接口: 状态、手动触发 (开关 / 去重)、「删掉的片」设置、想要清单分页."""

import json
from typing import TYPE_CHECKING

import pytest

from amane.db.models import TaskType
from amane.db.repos import LedgerEntry

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient

    from amane.db.repository import Repository

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def _enable(client: AsyncClient) -> None:
    assert (await client.patch("config", json={"javlibrary_sync": {"enabled": True}})).status_code == 200


async def test_status_defaults_to_disabled_and_undecided(client: AsyncClient) -> None:
    body = (await client.get("javlibrary-sync/status")).json()

    assert body["enabled"] is False
    assert body["include_deleted"] is None
    assert body["running"] is False and body["last_run"] is None
    assert (body["pending_add"], body["pending_remove"], body["wanted_count"]) == (0, 0, 0)


async def test_status_counts_pending_work_and_deleted_films_awaiting_decision(
    client: AsyncClient, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.javlibrary_sync.evidence.get_archive_dir", lambda: tmp_path)
    await repo.upsert_metadata("NEW-001")
    await repo.javlibrary_ledger_save(
        LedgerEntry(number="GONE-001", ajax_id="1", page_number="GONE-001", owned=True, watched=True)
    )
    (tmp_path / "raw-snapshots-202612.jsonl").write_text(
        json.dumps({"reason": "film_deleted", "subject": "GONE-001"}) + "\n", encoding="utf-8"
    )
    body = (await client.get("javlibrary-sync/status")).json()

    assert body["pending_add"] == 1  # NEW-001: 已拥有 (看过了只按播放状态加, 没有播放记录就不加)
    assert (body["deleted_total"], body["deleted_pending"]) == (1, 1)
    assert body["ledger_total"] == 1

    await client.put("javlibrary-sync/include-deleted", json={"value": True})
    decided = (await client.get("javlibrary-sync/status")).json()
    assert (decided["pending_remove"], decided["deleted_pending"]) == (1, 0)  # 删除的片只撤已拥有, 不撤看过了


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


@pytest.mark.parametrize("value", [True, False])
async def test_include_deleted_is_saved_and_reflected(client: AsyncClient, value: bool) -> None:
    response = await client.put("javlibrary-sync/include-deleted", json={"value": value})

    assert response.status_code == 200 and response.json()["include_deleted"] is value
    assert (await client.get("javlibrary-sync/status")).json()["include_deleted"] is value


@pytest.mark.parametrize("payload", [{"value": None}, {"value": "maybe"}, {}])
async def test_include_deleted_rejects_non_boolean(client: AsyncClient, payload: dict[str, object]) -> None:
    assert (await client.put("javlibrary-sync/include-deleted", json=payload)).status_code == 422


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


async def test_status_reports_write_lock_test_mode_and_delete_spike(
    client: AsyncClient, repo: Repository, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("amane.javlibrary_sync.evidence.get_archive_dir", lambda: tmp_path)
    # 硬闸 12-15 已打开; 这里验证闸门关着时状态接口报 write_locked.
    monkeypatch.setattr("amane.javlibrary_sync.gateway.FAVORITE_TYPE_VERIFIED", False)
    body = (await client.get("javlibrary-sync/status")).json()
    assert body["write_locked"] is True and body["test_mode"] is False and body["delete_spike"] == 0

    lines = []
    for index in range(25):
        number = f"GONE-{index:03d}"
        await repo.javlibrary_ledger_save(
            LedgerEntry(number=number, ajax_id=str(index), page_number=number, owned=True, watched=True)
        )
        lines.append(json.dumps({"reason": "film_deleted", "subject": number}))
    (tmp_path / "raw-snapshots-202612.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    await client.put("javlibrary-sync/include-deleted", json={"value": True})

    assert (await client.get("javlibrary-sync/status")).json()["delete_spike"] == 25
    confirmed = await client.post("javlibrary-sync/confirm-deletes")
    assert confirmed.status_code == 200 and confirmed.json()["delete_spike"] == 0
    assert all(row.delete_confirmed for row in (await repo.javlibrary_ledger()).values())


async def test_confirm_deletes_requires_include_deleted(client: AsyncClient) -> None:
    assert (await client.post("javlibrary-sync/confirm-deletes")).status_code == 409
