"""清重复页面记录: 只删「与更早一行完全相同的本机库页面记录」, 进回收包、可还原, 核对不过整次中止."""

import asyncio
import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from amane.aggregate.models import SiteObservation
from amane.crawlers.http import CapturedPage
from amane.lineage import append_only as ao
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources import store as store_module
from amane.sources.purge import (
    PurgeAborted,
    PurgeMismatch,
    PurgeRefused,
    SourcesPurger,
)
from amane.sources.purge_dedupe import PageDedupeExpectation

NOW = datetime(2026, 12, 24, 1, 0, tzinfo=UTC)

BASE: dict[str, Any] = {
    "snapshot_id": 1,
    "method": "GET",
    "url": "r18dev://movie/abc00001",
    "final_url": None,
    "http_status": 200,
    "content_type": "application/json",
    "page_sha256": "a" * 64,
    "size": 10,
    "origin_kind": "db",
    "origin_time": "2026-12-01T00:00:00+00:00",
    "origin_version": "v1",
    "origin_detail": '{"content_id": "abc00001"}',
    "body_stored": 0,
    "fetched_at": "2026-12-02T00:00:00+00:00",
}


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.pages = RawPageStore(tmp_path / RAW_PAGES_DB_NAME)
        self.store = SourcesStore(tmp_path / SOURCES_DB_NAME, self.pages)
        self.archive = tmp_path / "archive"
        self.test_mode = False
        self.purger = SourcesPurger(
            self.store,
            self.pages,
            lineage_path=tmp_path / "no-lineage.db",  # 清重复页面记录用不到第二层
            archive_dir=self.archive,
            test_mode_active=self._test_mode,
            clock=lambda: NOW,
        )

    async def _test_mode(self) -> bool:
        return self.test_mode

    async def add(self, **changes: Any) -> int:
        conn = await self.store.connection()
        return await ao.append_row(conn, "page_fetches", {**BASE, **changes}, source="r18dev_recheck")

    async def rows(self) -> list[dict[str, Any]]:
        return await ao.history_rows(await self.store.connection(), "page_fetches")

    async def ids(self) -> list[int]:
        return [r["id"] for r in await self.rows()]

    def packages(self) -> list[str]:
        return sorted(p.name for p in self.archive.iterdir()) if self.archive.exists() else []

    async def run(self):
        preview = await self.purger.preview_page_duplicates()
        expect = PageDedupeExpectation(page_fetches=preview.page_fetches, ids_digest=preview.ids_digest)
        return await self.purger.dedupe_pages(expect=expect)


@pytest_asyncio.fixture
async def env(tmp_path: Path):
    e = Env(tmp_path)
    yield e
    await e.store.close()
    await e.pages.close()


async def add_snapshots(env: Env, *ids: int) -> None:
    conn = await env.store.connection()
    for sid in ids:
        await conn.execute(
            "INSERT INTO snapshots (id, subject_kind, subject_key, site_key, payload_sha256, payload, fetched_at, "
            "created_at, code_version) VALUES (?, 'movie', ?, 'r18dev:jp', ?, x'00', ?, ?, 'test')",
            [sid, f"AAA-{sid:03d}", f"{sid:064d}", BASE["fetched_at"], BASE["fetched_at"]],
        )
    await conn.commit()


async def seed(env: Env) -> tuple[list[int], list[int]]:
    """``(该留的行 id, 重复的行 id)``."""
    await add_snapshots(env, 1, 2)
    keep = [await env.add()]
    dups = [await env.add(fetched_at="2026-12-03T00:00:00+00:00"), await env.add(seen_id=7)]
    # NULL 与 NULL 相同
    keep.append(await env.add(snapshot_id=2, origin_version=None))
    dups.append(await env.add(snapshot_id=2, origin_version=None))
    # 只差一个字段
    variants: tuple[dict[str, Any], ...] = (
        {"method": "HEAD"},
        {"url": "r18dev://movie/other"},
        {"final_url": "r18dev://movie/final"},
        {"http_status": 404},
        {"content_type": "text/plain"},
        {"page_sha256": "b" * 64},
        {"size": 11},
        {"origin_time": None},
        {"origin_version": "v2"},
        {"origin_detail": None},
        {"snapshot_id": 3},
        {"truncated": 1},
        {"body_stored": 1},
    )
    for offset, change in enumerate(variants):
        # 每个变体一个快照: 先放基准行, 紧接着放只差一个字段的行, 两行都该留
        snapshot = change.get("snapshot_id", 100 + offset)
        if "snapshot_id" not in change:
            keep.append(await env.add(snapshot_id=snapshot))
        keep.append(await env.add(**{**change, "snapshot_id": snapshot}))
    # 完全相同但不在清理范围
    for offset, change in enumerate(
        (
            {"origin_kind": "file"},
            {"origin_kind": "reuse"},
            {"origin_kind": None},
            {"snapshot_id": None},
            {"page_sha256": None},
            {"truncated": 1},
            {"body_stored": 1},
        )
    ):
        row = {"snapshot_id": 200 + offset, **change}
        keep += [await env.add(**row), await env.add(**row)]
    return keep, dups


@pytest.mark.asyncio
async def test_preview_counts_and_changes_nothing(env: Env) -> None:
    _, dups = await seed(env)
    before = await env.rows()
    report = await env.purger.preview_page_duplicates()
    assert report.dry_run and report.blocked is None and report.purge_id is None
    assert (report.page_fetches, report.snapshots) == (len(dups), 2)
    assert [s.id for s in report.samples] == dups
    assert report.samples[0].url == BASE["url"]
    assert await env.rows() == before and env.packages() == []


@pytest.mark.asyncio
async def test_remove_logs_packages_and_restores_identical_rows(env: Env) -> None:
    keep, dups = await seed(env)
    before = await env.rows()
    report = await env.run()
    assert report.page_fetches == len(dups) and report.purge_id and report.archive_bytes
    assert await env.ids() == sorted(keep)
    (entry,) = await ao.history_rows(await env.store.connection(), "purge_log")
    assert (entry["action"], entry["page_fetches"], entry["snapshots"]) == ("dedupe", len(dups), 0)
    assert entry["archive_path"] == report.archive_path and env.packages() == [report.archive_path]
    with tarfile.open(env.archive / entry["archive_path"], "r:zst") as tar:
        member = tar.extractfile("rows/page_fetches-0001.jsonl")
        assert member is not None
        packed = [json.loads(line) for line in member]
    assert packed == [r for r in before if r["id"] in dups]

    (listed,) = await env.purger.list_purges(trash_retention_days=30)
    assert (listed.action, listed.status, listed.page_fetches) == ("dedupe", "available", len(dups))
    restored = await env.purger.restore(report.purge_id)
    assert (restored.page_fetches, restored.skipped) == (len(dups), 0)
    after = await env.rows()
    assert {r["id"] for r in after if r["restored_at"]} == set(dups)  # 还原的行记下还原时间, 免得下次又按旧时间清掉
    assert [{**r, "restored_at": None} for r in after] == before


@pytest.mark.asyncio
async def test_second_run_removes_nothing(env: Env) -> None:
    await seed(env)
    await env.run()
    after = await env.rows()
    again = await env.run()
    assert (again.page_fetches, again.purge_id) == (0, None)
    assert await env.rows() == after and len(env.packages()) == 1


@pytest.mark.asyncio
async def test_package_expires(env: Env) -> None:
    await seed(env)
    await env.run()
    env.purger._clock = lambda: datetime.now(UTC) + timedelta(days=31)
    report = await env.purger.expire(trash_retention_days=30)
    assert report.expired == 1 and env.packages() == []


@pytest.mark.asyncio
async def test_changed_data_since_preview_is_refused(env: Env) -> None:
    await seed(env)
    preview = await env.purger.preview_page_duplicates()
    await env.add()
    before = await env.rows()
    with pytest.raises(PurgeMismatch):
        await env.purger.dedupe_pages(
            expect=PageDedupeExpectation(page_fetches=preview.page_fetches, ids_digest=preview.ids_digest)
        )
    assert await env.rows() == before and env.packages() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "poison",
    [
        "UPDATE page_fetches SET superseded_by = {dup} WHERE id = {keep}",
        "UPDATE page_fetches SET superseded_by = {keep} WHERE id = {dup}",
        "UPDATE page_fetches SET attempt_id = 1 WHERE id = {dup}",
    ],
)
async def test_unsafe_row_aborts_everything(env: Env, poison: str) -> None:
    keep, dups = await seed(env)
    preview = await env.purger.preview_page_duplicates()
    conn = await env.store.connection()
    await conn.execute(poison.format(dup=dups[1], keep=keep[0]))
    await conn.commit()
    before = await env.rows()
    with pytest.raises(PurgeAborted):
        await env.purger.dedupe_pages(
            expect=PageDedupeExpectation(page_fetches=preview.page_fetches, ids_digest=preview.ids_digest)
        )
    assert await env.rows() == before and env.packages() == []
    assert await ao.history_rows(conn, "purge_log") == []


@pytest.mark.asyncio
async def test_inserted_row_pointing_at_a_duplicate_aborts(env: Env) -> None:
    _, dups = await seed(env)
    preview = await env.purger.preview_page_duplicates()
    conn = await env.store.connection()
    extra = await env.add(snapshot_id=9)
    await conn.execute("UPDATE page_fetches SET superseded_by = ? WHERE id = ?", [dups[0], extra])
    await conn.commit()
    before = await env.rows()
    with pytest.raises(PurgeAborted):
        await env.purger.dedupe_pages(
            expect=PageDedupeExpectation(page_fetches=preview.page_fetches, ids_digest=preview.ids_digest)
        )
    assert await env.rows() == before and env.packages() == []


@pytest.mark.asyncio
async def test_change_after_packaging_is_caught_inside_the_delete_transaction(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    keep, dups = await seed(env)
    real = SourcesPurger._delete_duplicates

    async def poisoned(self: SourcesPurger, conn: Any, *args: Any) -> int:
        await conn.execute("UPDATE page_fetches SET superseded_by = ? WHERE id = ?", [dups[0], keep[0]])
        await conn.commit()
        return await real(self, conn, *args)

    monkeypatch.setattr(SourcesPurger, "_delete_duplicates", poisoned)
    with pytest.raises(PurgeAborted):
        await env.run()
    assert set(dups) <= set(await env.ids())
    assert env.packages() == []
    assert await ao.history_rows(await env.store.connection(), "purge_log") == []


@pytest.mark.asyncio
async def test_bad_package_deletes_nothing(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    await seed(env)
    before = await env.rows()
    real = SourcesPurger._write_package

    async def corrupting(self: SourcesPurger, conn: Any, plan: Any, part: Path, **kw: Any) -> str:
        digest = await real(self, conn, plan, part, **kw)
        await asyncio.to_thread(part.write_bytes, b"broken")
        return digest

    monkeypatch.setattr(SourcesPurger, "_write_package", corrupting)
    with pytest.raises(PurgeAborted):
        await env.run()
    assert await env.rows() == before and env.packages() == []


@pytest.mark.asyncio
async def test_failure_after_commit_keeps_the_package(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    keep, _ = await seed(env)
    real = SourcesPurger._delete_duplicates

    async def commit_then_fail(self: SourcesPurger, *args: Any) -> int:
        await real(self, *args)
        raise RuntimeError("boom")

    monkeypatch.setattr(SourcesPurger, "_delete_duplicates", commit_then_fail)
    with pytest.raises(RuntimeError):
        await env.run()
    assert await env.ids() == sorted(keep) and len(env.packages()) == 1


@pytest.mark.asyncio
async def test_test_mode_refuses(env: Env) -> None:
    await seed(env)
    env.test_mode = True
    before = await env.rows()
    preview = await env.purger.preview_page_duplicates()
    assert preview.blocked == "test_mode" and preview.page_fetches > 0
    with pytest.raises(PurgeRefused):
        await env.run()
    assert await env.rows() == before and env.packages() == []


@pytest.mark.asyncio
async def test_same_count_but_different_rows_is_refused(env: Env) -> None:
    _, dups = await seed(env)
    preview = await env.purger.preview_page_duplicates()
    conn = await env.store.connection()
    await conn.execute("DELETE FROM page_fetches WHERE id = ?", [dups[0]])
    await conn.commit()
    await env.add(snapshot_id=50)
    await env.add(snapshot_id=50)
    assert (await env.purger.preview_page_duplicates()).page_fetches == preview.page_fetches
    before = await env.rows()
    with pytest.raises(PurgeMismatch):
        await env.purger.dedupe_pages(
            expect=PageDedupeExpectation(page_fetches=preview.page_fetches, ids_digest=preview.ids_digest)
        )
    assert await env.rows() == before and env.packages() == []


@pytest.mark.asyncio
async def test_duplicates_with_a_stored_body_are_not_offered(env: Env) -> None:
    await env.add(body_stored=1)
    await env.add(body_stored=1)
    assert (await env.purger.preview_page_duplicates()).page_fetches == 0
    assert (await env.run()).purge_id is None


@pytest.mark.asyncio
async def test_restore_skips_rows_whose_snapshot_is_gone(env: Env) -> None:
    keep, dups = await seed(env)
    report = await env.run()
    conn = await env.store.connection()
    await conn.execute("DELETE FROM snapshots WHERE id = 2")
    await conn.commit()
    assert report.purge_id
    restored = await env.purger.restore(report.purge_id)
    assert (restored.page_fetches, restored.skipped, restored.skipped_missing_snapshot) == (len(dups) - 1, 1, 1)
    assert restored.skipped_ids == {}
    assert await env.ids() == sorted(keep + dups[:-1])
    entry = (await ao.history_rows(conn, "purge_log"))[-1]
    assert entry["action"] == "restore" and entry["note"] == "快照已不在, 未插回页面记录 1 条"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["packaging", "deleting"])
async def test_cancellation_leaves_a_consistent_store(env: Env, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    """打包阶段被取消: 什么都不删、不留包; 删行阶段被取消: 事务照常提交完, 包和记录齐全."""
    keep, dups = await seed(env)
    name = "_verify_package" if stage == "packaging" else "_delete_duplicates"
    real = getattr(SourcesPurger, name)
    started = asyncio.Event()

    async def slow(self: SourcesPurger, *args: Any) -> Any:
        started.set()
        await asyncio.sleep(0.2)
        return await real(self, *args)

    monkeypatch.setattr(SourcesPurger, name, slow)
    task = asyncio.create_task(env.run())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not env.store.write_lock.locked()
    logged = await ao.history_rows(await env.store.connection(), "purge_log")
    if stage == "packaging":
        assert await env.ids() == sorted(keep + dups) and env.packages() == [] and logged == []
    else:
        assert await env.ids() == sorted(keep)
        assert [e["archive_path"] for e in logged] == env.packages() and len(logged) == 1


def _r18_page(version: str) -> CapturedPage:
    return CapturedPage(
        method="GET",
        url="r18dev://movie/abc00001",
        final_url=None,
        http_status=200,
        content_type="application/json",
        fetched_at=NOW,
        rendered=False,
        truncated=False,
        body=b'{"content_id":"abc00001"}',
        origin_kind="db",
        origin_version=version,
    )


async def _record(env: Env, version: str) -> None:
    observation = SiteObservation(
        key="r18dev:jp",
        payload={"number": "ABC-001", "title": "t"},
        detail_url="https://x.test/abc00001",
        fetched_at=NOW,
        pages=[_r18_page(version)],
        duration_ms=1,
    )
    await env.store.record_observations(subject_kind="movie", subject_key="ABC-001", observations=[observation])


@pytest.mark.asyncio
async def test_real_writes_what_the_old_writer_appended_is_removed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_module, "REPEATABLE_PAGE_ORIGINS", frozenset())  # 以前的写法: 每查一次都追加
    for _ in range(3):
        await _record(env, "v1")
    monkeypatch.undo()
    first, *again = await env.ids()
    report = await env.run()
    assert report.page_fetches == len(again) == 2
    assert await env.ids() == [first]
    assert report.samples[0].subject_key == "ABC-001" and report.samples[0].site_key == "r18dev:jp"


@pytest.mark.asyncio
async def test_real_writes_that_go_back_to_an_older_version_are_kept(env: Env) -> None:
    for version in ("v1", "v2", "v1", "v1"):
        await _record(env, version)
    assert [r["origin_version"] for r in await env.rows()] == ["v1", "v2", "v1"]
    assert (await env.purger.preview_page_duplicates()).page_fetches == 0
