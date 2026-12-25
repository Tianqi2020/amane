"""POST /sources/pages-check/rescrape 的限量、跳过排队中的番号、账号停用 / 熔断 409; GET /sources/pages-check/{id}/items 翻页不重跑."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio

from amane.aggregate.models import SiteObservation
from amane.db.models import TaskStatus, TaskType
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import runtime as sources_runtime
from amane.sources.pages_check import SNAPSHOT_NO_PAGE_OBSERVED, cached_report, remember_report

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from httpx2 import AsyncClient

    from amane.db.repository import Repository

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest_asyncio.fixture
async def store(tmp_path: Path) -> AsyncIterator[SourcesStore]:
    """带原文库的来源库 (核对要原文库才算得出「没有页面」), 装成进程里的当前来源库."""
    pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
    created = SourcesStore(tmp_path / SOURCES_DB_NAME, pages)
    sources_runtime.set_store(created)
    yield created
    sources_runtime.set_store(None)
    await created.close()
    await pages.close()


async def _movies(store: SourcesStore, repo: Repository, count: int) -> list[str]:
    """``count`` 部片, 各有一份没有页面的实时快照 (sougouwiki_film)."""
    numbers = []
    for i in range(count):
        number = f"AAA-{i + 1:03d}"
        meta = await repo.upsert_metadata(number, title=f"t{i}")
        obs = SiteObservation(
            key="sougouwiki_film",
            payload={"number": number, "title": f"t{i}"},
            detail_url=f"https://sougouwiki.test/{number}",
            fetched_at=NOW,
            pages=[],
            duration_ms=1,
        )
        await store.record_observations(
            subject_kind="movie", subject_key=number, observations=[obs], metadata_id=meta.id, task_id=1
        )
        numbers.append(number)
    return numbers


async def test_rescrape_defaults_to_50_caps_at_500_and_skips_numbers_already_queued(
    client: AsyncClient, repo: Repository, stop_worker: None, store: SourcesStore
) -> None:
    numbers = await _movies(store, repo, 4)
    queued = await repo.create_task(TaskType.SCRAPE, {"number": numbers[0]})
    assert queued.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)

    body = {"category": SNAPSHOT_NO_PAGE_OBSERVED, "site": "sougouwiki_film"}
    res = await client.post("sources/pages-check/rescrape", json={**body, "limit": 2})
    assert res.status_code == 202 and res.json()["submitted"] == 2  # 已排队的 AAA-001 不再排, 且受 limit 约束
    tasks = [t for t in await repo.find_tasks(task_types=[TaskType.SCRAPE]) if t.id in res.json()["task_ids"]]
    assert numbers[0] not in {t.payload["number"] for t in tasks}
    assert all(t.payload["only_sites"] == ["sougouwiki_film"] and t.payload["no_organize"] for t in tasks)

    assert (await client.post("sources/pages-check/rescrape", json={**body, "limit": 501})).status_code == 422
    assert (await client.post("sources/pages-check/rescrape", json={**body, "limit": 0})).status_code == 422
    default = await client.post("sources/pages-check/rescrape", json=body)
    assert default.status_code == 202 and default.json()["submitted"] <= 50


async def test_rescrape_refuses_unrescrapable_category_and_suspended_or_open_circuit_sites(
    client: AsyncClient, repo: Repository, stop_worker: None, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _movies(store, repo, 1)
    body = {"category": SNAPSHOT_NO_PAGE_OBSERVED, "site": "javdb"}
    assert (
        await client.post("sources/pages-check/rescrape", json={**body, "category": "hash_only_unchanged"})
    ).status_code == 422

    class _Session:
        def circuit_open(self) -> bool:
            return True

    class _Sessions:
        def flush(self) -> None:
            pass

        def open_accounts(self, _site: str) -> list[object]:
            return []

        def suspension(self, site: str) -> float | None:
            return 123.0 if site == "javdb" else None

        def get(self, site: str) -> object | None:
            return _Session() if site == "javlibrary" else None

    monkeypatch.setattr(client._transport.app.state.runtime, "sessions", _Sessions())  # pyright: ignore[reportAttributeAccessIssue]
    suspended = await client.post("sources/pages-check/rescrape", json=body)
    assert suspended.status_code == 409 and "停用" in suspended.json()["detail"]
    broken = await client.post("sources/pages-check/rescrape", json={**body, "site": "javlibrary"})
    assert broken.status_code == 409 and "熔断" in broken.json()["detail"]
    assert await repo.find_tasks(task_types=[TaskType.SCRAPE], statuses=[TaskStatus.QUEUED]) == []


async def test_items_paging_uses_the_cached_report_and_does_not_rerun_the_check(
    client: AsyncClient, repo: Repository, stop_worker: None, store: SourcesStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _movies(store, repo, 3)
    task = await repo.create_task(TaskType.SOURCES_PAGES_CHECK, {})
    assert task.id is not None

    first = await client.get(f"sources/pages-check/{task.id}/items", params={"page_size": 2})
    assert first.status_code == 200 and first.json()["total"] == 3 and len(first.json()["items"]) == 2
    assert cached_report(task.id) is not None

    calls: list[int] = []

    async def boom(*_a: object, **_k: object) -> None:
        calls.append(1)
        raise AssertionError("翻页不该重跑核对")

    monkeypatch.setattr("amane.api.routes.sources.check_pages", boom)
    second = await client.get(f"sources/pages-check/{task.id}/items", params={"page_size": 2, "page": 2})
    assert second.status_code == 200 and len(second.json()["items"]) == 1 and calls == []
    other = await repo.create_task(TaskType.SCRAPE, {"number": "ZZZ-1"})
    assert other.id is not None
    assert (await client.get(f"sources/pages-check/{other.id}/items")).status_code == 404
    assert (await client.get(f"sources/pages-check/{task.id}/items", params={"category": "nope"})).status_code == 422
    remember_report(task.id, cached_report(task.id))  # type: ignore[arg-type]


async def test_rescrape_dry_run_counts_without_queuing(
    client: AsyncClient, repo: Repository, stop_worker: None, store: SourcesStore
) -> None:
    """(fork) 界面提交前先问会补抓几部."""
    await _movies(store, repo, 3)
    body = {"category": SNAPSHOT_NO_PAGE_OBSERVED, "site": "sougouwiki_film", "limit": 2, "dry_run": True}
    res = await client.post("sources/pages-check/rescrape", json=body)
    assert res.status_code == 202 and res.json() == {"submitted": 2, "task_ids": []}
    assert not await repo.find_tasks(task_types=[TaskType.SCRAPE])
