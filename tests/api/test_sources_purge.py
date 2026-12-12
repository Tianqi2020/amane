"""POST /sources/purge、GET /sources/purges、POST /sources/purges/{id}/restore、POST /sources/backfill."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.models import SiteObservation
from amane.db.models import TaskType
from amane.lineage import append_only as ao
from amane.lineage.store import VALUES

if TYPE_CHECKING:
    from httpx2 import AsyncClient

    from amane.app.runtime import AppRuntime
    from amane.db.repository import Repository

NOW = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)


def _obs(title: str) -> SiteObservation:
    return SiteObservation(
        key="dmm",
        payload={"number": "AAA-001", "title": title},
        detail_url="https://x.test/d/1",
        fetched_at=NOW,
        pages=[],
        duration_ms=1,
    )


async def _seed(runtime: AppRuntime, *, with_lineage: bool = True) -> None:
    store = runtime.sources_store
    assert store is not None and runtime.lineage_store is not None
    if with_lineage:
        await runtime.lineage_store.connection()  # 第二层文件存在 (没有任何引用)
    await store.record_observations(subject_kind="movie", subject_key="AAA-001", observations=[_obs("v1")])
    await store.record_observations(subject_kind="movie", subject_key="AAA-001", observations=[_obs("v2")])
    conn = await store.connection()
    await conn.execute(
        "UPDATE snapshots SET superseded_at = '2025-01-01T00:00:00+00:00' WHERE superseded_at IS NOT NULL"
    )
    await conn.commit()


@pytest.mark.asyncio(loop_scope="function")
async def test_dry_run_is_default_and_purge_then_restore_roundtrip(client: AsyncClient) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)

    preview = await client.post("sources/purge", json={})
    assert preview.status_code == 200
    body = preview.json()
    assert body["dry_run"] is True and body["snapshots"] == 1 and body["purge_id"] is None and body["blocked"] is None
    assert body["retention_months"] == 6 and body["scope"] == "superseded_only"
    assert (await client.get("sources/purges")).json()["purges"] == []

    done = await client.post("sources/purge", json={"dry_run": False})
    assert (
        done.status_code == 200 and done.json()["snapshots"] == 1 and done.json()["archive_path"].startswith("purged-")
    )

    listed = (await client.get("sources/purges")).json()
    assert listed["trash_retention_days"] == 30
    (entry,) = listed["purges"]
    assert (
        entry["status"] == "available" and entry["archive_exists"] and entry["expires_at"] and entry["snapshots"] == 1
    )

    restored = await client.post(f"sources/purges/{entry['id']}/restore")
    assert restored.status_code == 200 and restored.json()["snapshots"] == 1 and restored.json()["skipped"] == 0
    assert (await client.get("sources/purges")).json()["purges"][0]["status"] == "restored"
    assert (await client.post(f"sources/purges/{entry['id']}/restore")).status_code == 409
    assert (await client.post("sources/purges/9999/restore")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_unreadable_lineage_is_503_and_nothing_is_deleted(client: AsyncClient) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime, with_lineage=False)  # lineage.db 从没建过
    for dry_run in (True, False):
        resp = await client.post("sources/purge", json={"dry_run": dry_run})
        assert resp.status_code == 503
    conn = await runtime.sources_store.connection()  # pyright: ignore[reportOptionalMemberAccess]
    assert len(await ao.history_rows(conn, "snapshots")) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_test_mode_refuses_purge_but_preview_reports_it(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    purger = runtime.sources_purger
    assert purger is not None

    async def on() -> bool:
        return True

    monkeypatch.setattr(purger, "_test_mode_active", on)
    assert (await client.post("sources/purge", json={"dry_run": False})).status_code == 409
    preview = (await client.post("sources/purge", json={"dry_run": True})).json()
    assert preview["blocked"] == "test_mode" and preview["snapshots"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_lineage_reference_is_reported_as_kept(client: AsyncClient) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    assert runtime.sources_store is not None and runtime.lineage_store is not None
    conn = await runtime.sources_store.connection()
    sha = (await ao.history_rows(conn, "snapshots"))[0]["payload_sha256"]
    lconn = await runtime.lineage_store.connection()
    values: dict[str, Any] = {
        "judgment_id": 1,
        "number": "AAA-001",
        "field": "title",
        "value_hash": "h",
        "origin": "scrape",
        "payload_sha256": sha,
    }
    await ao.append_row(lconn, VALUES, values, source="test")
    body = (await client.post("sources/purge", json={"dry_run": True})).json()
    assert body["snapshots"] == 0 and body["kept_in_use"] == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_backfill_submits_one_task_at_a_time(client: AsyncClient, stop_worker: None, repo: Repository) -> None:
    first = await client.post("sources/backfill")
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type is TaskType.SOURCES_BACKFILL
    assert (await client.post("sources/backfill")).status_code == 409
