"""POST /sources/purge、GET /sources/purges、POST /sources/purges/{id}/restore、POST /sources/backfill."""

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from amane.aggregate.models import SiteObservation
from amane.app.data_usage import shared_data_usage
from amane.config.manager import SourcesPurgeScope
from amane.db.models import TaskType
from amane.lineage import append_only as ao
from amane.lineage.store import LINEAGE_DB_NAME, VALUES
from amane.sources.safeopen import DatabaseUnavailable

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


def _confirm(preview: dict[str, Any]) -> dict[str, Any]:
    """确认请求: 带上预览得到的 cutoff / scope / snapshots."""
    return {
        "dry_run": False,
        "cutoff": preview["cutoff"],
        "scope": preview["scope"],
        "snapshots": preview["snapshots"],
        "resource_fetches": preview["resource_fetches"],
        "ids_digest": preview["ids_digest"],
        "retention_days": preview["retention_days"],
    }


@pytest.mark.asyncio(loop_scope="function")
async def test_dry_run_is_default_and_purge_then_restore_roundtrip(client: AsyncClient) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)

    preview = await client.post("sources/purge", json={})
    assert preview.status_code == 200
    body = preview.json()
    assert body["dry_run"] is True and body["snapshots"] == 1 and body["purge_id"] is None and body["blocked"] is None
    assert body["retention_days"] == 183 and body["scope"] == "superseded_only"
    assert (await client.get("sources/purges")).json()["purges"] == []

    done = await client.post("sources/purge", json=_confirm(body))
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
    for payload in (
        {"dry_run": True},
        _confirm(
            {
                "cutoff": "2026-06-01T00:00:00+00:00",
                "scope": "superseded_only",
                "snapshots": 1,
                "resource_fetches": 0,
                "ids_digest": "0" * 64,
                "retention_days": 183,
            }
        ),
    ):
        resp = await client.post("sources/purge", json=payload)
        assert resp.status_code == 503
    conn = await runtime.sources_store.connection()  # pyright: ignore[reportOptionalMemberAccess]
    assert len(await ao.history_rows(conn, "snapshots")) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_unavailable_sources_db_is_503_on_every_purge_route(client: AsyncClient, monkeypatch) -> None:
    """清理审核第 3 轮建议 2: 来源库 / 原文库打不开 (``DatabaseUnavailable``) 映射成 503, 不是 500."""
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)

    async def unavailable(*_a: Any, **_k: Any) -> None:
        raise DatabaseUnavailable("sources.db 打开失败 (冷却 10 分钟内不再重试)")

    monkeypatch.setattr(runtime.sources_store, "connection", unavailable)
    assert (await client.post("sources/purge", json={})).status_code == 503
    assert (await client.get("sources/purges")).status_code == 503
    resp = await client.post("sources/purges/1/restore")
    assert resp.status_code == 503 and "冷却" in resp.json()["detail"]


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
    preview = (await client.post("sources/purge", json={"dry_run": True})).json()
    assert preview["blocked"] == "test_mode" and preview["snapshots"] == 1
    assert (await client.post("sources/purge", json=_confirm(preview))).status_code == 409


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
    assert (await client.post("sources/backfill")).status_code == 422  # 不限站点必须显式 all_sites
    assert (await client.post("sources/backfill", json={"all_sites": False})).status_code == 422
    first = await client.post("sources/backfill", json={"all_sites": True})
    assert first.status_code == 202
    task = await repo.get_task(first.json()["task_id"])
    assert task is not None and task.type is TaskType.SOURCES_BACKFILL
    assert (await client.post("sources/backfill", json={"all_sites": True})).status_code == 409
    assert (
        await client.post("sources/backfill", json={"site_keys": ["local_nfo"]})
    ).status_code == 409  # 限定站点不要求 all_sites


@pytest.mark.asyncio(loop_scope="function")
async def test_real_purge_needs_the_preview_numbers_and_stale_ones_are_409(client: AsyncClient) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    preview = (await client.post("sources/purge", json={})).json()

    missing = await client.post("sources/purge", json={"dry_run": False})
    assert missing.status_code == 422
    assert (await client.post("sources/purge", json={"dry_run": False, "cutoff": preview["cutoff"]})).status_code == 422
    only_snapshots = {k: v for k, v in _confirm(preview).items() if k != "resource_fetches"}
    assert (
        await client.post("sources/purge", json=only_snapshots)
    ).status_code == 422  # 缺 resource_fetches, 与缺 snapshots 同样处理
    no_digest = {k: v for k, v in _confirm(preview).items() if k != "ids_digest"}
    assert (await client.post("sources/purge", json=no_digest)).status_code == 422  # 缺摘要 / 保留期同样 422
    for stale in (
        {**_confirm(preview), "snapshots": preview["snapshots"] + 1},
        {**_confirm(preview), "resource_fetches": preview["resource_fetches"] + 1},
        {**_confirm(preview), "scope": "all"},
        {**_confirm(preview), "cutoff": "2999-01-01T00:00:00+00:00"},
        {**_confirm(preview), "ids_digest": "0" * 64},  # 条数对、待删行的 id 集合摘要对不上
    ):
        resp = await client.post("sources/purge", json=stale)
        assert resp.status_code == 409, stale
    assert len((await client.get("sources/purges")).json()["purges"]) == 0
    conn = await runtime.sources_store.connection()  # pyright: ignore[reportOptionalMemberAccess]
    assert len(await ao.history_rows(conn, "snapshots")) == 2
    assert (await client.post("sources/purge", json=_confirm(preview))).status_code == 200


@pytest.mark.asyncio(loop_scope="function")
async def test_scope_all_is_previewed_and_purged_not_refused(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``all`` 放出来了: 预览不再标 blocked, 真清也不再 409; 被取代的旧版本照清, 当前行 (刚抓取) 不到保留期照留."""
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    monkeypatch.setattr(runtime.config.hot.sources, "purge_scope", SourcesPurgeScope.ALL)
    preview = (await client.post("sources/purge", json={})).json()
    assert preview["scope"] == "all" and preview["blocked"] is None and preview["retention_days"] == 183
    resp = await client.post("sources/purge", json=_confirm(preview))
    assert resp.status_code == 200 and resp.json()["scope"] == "all"
    conn = await runtime.sources_store.connection()  # pyright: ignore[reportOptionalMemberAccess]
    assert len(await ao.history_rows(conn, "purge_log")) == 1


@pytest.mark.asyncio(loop_scope="function")
async def test_confirm_after_the_scope_setting_changed_is_409(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先按 ``superseded_only`` 预览, 再把设置改成 ``all``, 然后确认 (带预览的范围): 409, 什么都没删."""
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    preview = (await client.post("sources/purge", json={})).json()
    assert preview["scope"] == "superseded_only"
    monkeypatch.setattr(runtime.config.hot.sources, "purge_scope", SourcesPurgeScope.ALL)
    assert (await client.post("sources/purge", json=_confirm(preview))).status_code == 409
    conn = await runtime.sources_store.connection()  # pyright: ignore[reportOptionalMemberAccess]
    assert len(await ao.history_rows(conn, "purge_log")) == 0 and len(await ao.history_rows(conn, "snapshots")) == 2


@pytest.mark.asyncio(loop_scope="function")
async def test_retention_days_setting_drives_preview_and_confirm_needs_it(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    monkeypatch.setattr(runtime.config.hot.sources, "retention_days", 30)
    preview = (await client.post("sources/purge", json={})).json()
    assert preview["retention_days"] == 30
    incomplete = _confirm(preview)
    del incomplete["retention_days"]
    assert (await client.post("sources/purge", json=incomplete)).status_code == 422
    resp = await client.post("sources/purge", json=_confirm(preview))
    assert resp.status_code == 200
    conn = await runtime.sources_store.connection()  # pyright: ignore[reportOptionalMemberAccess]
    (log,) = await ao.history_rows(conn, "purge_log")
    assert log["retention_days"] == 30 and log["retention_months"] is None


@pytest.mark.asyncio(loop_scope="function")
async def test_restore_error_codes(client: AsyncClient) -> None:
    """包不在了 410; 路径不合法 400; 包校验失败 409; 没有这条记录 404; 第二层读不到仍是 503 (见另一个测试)."""
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    preview = (await client.post("sources/purge", json={})).json()
    done = (await client.post("sources/purge", json=_confirm(preview))).json()
    purger = runtime.sources_purger
    assert purger is not None
    package = purger._archive() / done["archive_path"]
    data = package.read_bytes()

    package.write_bytes(data + b"x")
    assert (await client.post(f"sources/purges/{done['purge_id']}/restore")).status_code == 409
    package.unlink()
    assert (await client.post(f"sources/purges/{done['purge_id']}/restore")).status_code == 410
    conn = await runtime.sources_store.connection()  # pyright: ignore[reportOptionalMemberAccess]
    await conn.execute("UPDATE purge_log SET archive_path = '../evil.tar.zst' WHERE id = ?", [done["purge_id"]])
    await conn.commit()
    assert (await client.post(f"sources/purges/{done['purge_id']}/restore")).status_code == 400
    assert (await client.post("sources/purges/9999/restore")).status_code == 404


@pytest.mark.asyncio(loop_scope="function")
async def test_list_shows_unrecorded_packages_and_lineage_uses_the_shared_file_name(client: AsyncClient) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    purger = runtime.sources_purger
    assert purger is not None and purger._lineage().name == LINEAGE_DB_NAME == "lineage.db"
    assert (await client.get("sources/purges")).json()["unrecorded_packages"] == []
    archive = purger._archive()
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "purged-20990101T000000Z.tar.zst").write_bytes(b"left over")
    body = (await client.get("sources/purges")).json()
    assert body["unrecorded_packages"] == ["purged-20990101T000000Z.tar.zst"]
    assert (archive / "purged-20990101T000000Z.tar.zst").is_file()  # 只列出, 不删


@pytest.mark.asyncio(loop_scope="function")
async def test_concurrent_backfill_submissions_create_only_one_task(
    client: AsyncClient, stop_worker: None, repo: Repository
) -> None:
    results = await asyncio.gather(*(client.post("sources/backfill", json={"all_sites": True}) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [202, 409, 409, 409]
    tasks = await repo.list_tasks(task_types=(TaskType.SOURCES_BACKFILL,), limit=10)
    assert len(tasks) == 1
    assert await repo.create_task_if_none_active(TaskType.SOURCES_BACKFILL, {}) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_duplicate_pages_preview_and_remove(client: AsyncClient) -> None:
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    assert runtime.sources_store is not None
    await _seed(runtime)  # 页面记录要挂在存在的快照上, 否则还原时不插回
    conn = await runtime.sources_store.connection()
    row = {
        "snapshot_id": 1,
        "url": "r18dev://movie/abc00001",
        "page_sha256": "a" * 64,
        "origin_kind": "db",
        "body_stored": 0,
        "fetched_at": "2026-12-02T00:00:00+00:00",
    }
    for _ in range(3):
        await ao.append_row(conn, "page_fetches", row)

    preview = await client.post("sources/duplicate-pages/preview")
    assert preview.status_code == 200
    body = preview.json()
    assert body["dry_run"] is True and body["page_fetches"] == 2 and body["snapshots"] == 1

    stale = {"page_fetches": 1, "ids_digest": body["ids_digest"]}
    assert (await client.post("sources/duplicate-pages/remove", json=stale)).status_code == 409
    assert (await client.post("sources/duplicate-pages/remove", json={})).status_code == 422
    assert len(await ao.history_rows(conn, "page_fetches")) == 3

    confirm = {"page_fetches": 2, "ids_digest": body["ids_digest"]}
    done = await client.post("sources/duplicate-pages/remove", json=confirm)
    assert done.status_code == 200 and done.json()["page_fetches"] == 2
    assert len(await ao.history_rows(conn, "page_fetches")) == 1
    (entry,) = (await client.get("sources/purges")).json()["purges"]
    assert entry["action"] == "dedupe" and entry["status"] == "available"
    restored = await client.post(f"sources/purges/{entry['id']}/restore")
    assert restored.status_code == 200 and restored.json()["page_fetches"] == 2
    assert len(await ao.history_rows(conn, "page_fetches")) == 3


@pytest.mark.asyncio(loop_scope="function")
async def test_data_usage_request_after_purge_or_restore_does_not_join_earlier_scan(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(fork) 清理 / 还原之前开始的占用扫描是旧大小: 之后的请求另起一次."""
    runtime: AppRuntime = client._transport.app.state.runtime  # pyright: ignore[reportAttributeAccessIssue]
    await _seed(runtime)
    gate = asyncio.Event()
    calls = 0

    async def scan(_runtime: Any, *, include_libraries: bool, part: object = None) -> int:
        nonlocal calls
        calls += 1
        number = calls
        await gate.wait()
        return number

    monkeypatch.setattr("amane.app.data_usage.scan.scan_data_usage", scan)

    async def request() -> asyncio.Task[Any]:
        task = asyncio.create_task(shared_data_usage(runtime, include_libraries=False))
        for _ in range(5):
            await asyncio.sleep(0)
        return task

    preview = (await client.post("sources/purge", json={})).json()
    before = await request()
    # 只预览不动数据: 仍接同一次扫描
    await client.post("sources/purge", json={})
    shared = await request()
    done = await client.post("sources/purge", json=_confirm(preview))
    assert done.status_code == 200
    after_purge = await request()
    restored = await client.post(f"sources/purges/{done.json()['purge_id']}/restore")
    assert restored.status_code == 200
    after_restore = await request()
    gate.set()
    assert await asyncio.gather(before, shared, after_purge, after_restore) == [1, 1, 2, 3]
