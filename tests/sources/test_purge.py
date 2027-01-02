"""来源库保留期清理: 规则 (当前行 / 第二层在用 / 测试模式)、可撤回 (回收包、还原、到期)、dry_run.

监视线程单独复核的五条必测:
(a) ``test_lineage_unreadable_aborts_the_whole_purge`` (含文件缺失 / 损坏 / 预览);
(b) ``test_package_not_built_deletes_nothing`` (打包失败 / 校验失败);
(c) ``test_restore_brings_back_identical_rows_and_pages``;
(d) ``test_test_mode_blocks_purge`` (清理与回收包到期都不动);
(e) ``test_dry_run_changes_nothing``.
"""

import asyncio
import hashlib
import io
import json
import os
import sqlite3
import tarfile
from compression import zstd
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from amane import failures
from amane.aggregate.models import FetchAttempt, SiteObservation
from amane.app.alerts import AlertBoard
from amane.app.trash_janitor import TrashJanitor
from amane.config.manager import SourcesConfig, SourcesPurgeScope
from amane.crawlers.http import CapturedPage
from amane.lineage import append_only as ao
from amane.lineage.store import VALUES, VERDICTS, LineageStore
from amane.operator_context import as_operator
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore, decode_payload
from amane.sources import purge as purge_module
from amane.sources.pages_check import LOST, check_pages
from amane.sources.purge import (
    PurgeAborted,
    PurgeExpectation,
    PurgeMismatch,
    PurgeNotFound,
    PurgePackage,
    PurgePackageCorrupt,
    PurgePackageGone,
    PurgePathInvalid,
    PurgeRefused,
    SourcesPurger,
    cutoff_for,
)
from amane.sources.safeopen import DatabaseUnavailable
from amane.sources.store import SCHEMA_VERSION

NOW = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
OLD = "2026-01-01T00:00:00+00:00"
SUPERSEDED = ("snapshots", "snapshot_seen", "page_fetches")


def _page(body: bytes) -> CapturedPage:
    return CapturedPage(
        method="GET",
        url="https://x.test/d/1",
        final_url=None,
        http_status=200,
        content_type="text/html",
        fetched_at=NOW,
        rendered=False,
        truncated=False,
        body=body,
    )


def _obs(site: str, title: str, body: bytes, number: str = "AAA-001") -> SiteObservation:
    return SiteObservation(
        key=site,
        payload={"number": number, "title": title},
        detail_url=f"https://x.test/{site}/{number}",
        fetched_at=NOW,
        pages=[_page(body)],
        duration_ms=1,
    )


class Env:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.pages = RawPageStore(root / RAW_PAGES_DB_NAME)
        self.store = SourcesStore(root / SOURCES_DB_NAME, self.pages)
        self.lineage = LineageStore(root / "lineage.db")
        self.archive = root / "archive"
        self.test_mode = False
        self.clock = NOW
        self.purger = SourcesPurger(
            self.store,
            self.pages,
            lineage_path=root / "lineage.db",
            archive_dir=self.archive,
            test_mode_active=self._test_mode,
            clock=lambda: self.clock,
        )

    async def _test_mode(self) -> bool:
        return self.test_mode

    async def record(self, *observations: SiteObservation, number: str = "AAA-001") -> None:
        await self.store.record_observations(
            subject_kind="movie", subject_key=number, observations=list(observations), task_id=1
        )

    async def age_superseded(self, when: str = OLD) -> None:
        conn = await self.store.connection()
        await conn.execute("UPDATE snapshots SET superseded_at = ? WHERE superseded_at IS NOT NULL", [when])
        await conn.commit()

    async def reference(self, sha: str, *, table: str = VALUES, current: bool = True) -> None:
        conn = await self.lineage.connection()
        values: dict[str, Any] = (
            {
                "judgment_id": 1,
                "number": "AAA-001",
                "field": "title",
                "value_hash": "h",
                "origin": "scrape",
                "payload_sha256": sha,
            }
            if table == VALUES
            else {"judgment_id": 1, "number": "AAA-001", "site_key": "dmm", "verdict": "ok", "payload_sha256": sha}
        )
        row_id = await ao.append_row(conn, table, values, source="test")
        if not current:
            await conn.execute(f"UPDATE {table} SET superseded_by = 0, superseded_at = ? WHERE id = ?", [OLD, row_id])
            await conn.commit()

    async def dump(self) -> dict[str, Any]:
        """三张会被清的表的全部列 + 原文库全部行 (压缩态原样), 用来比对清理 / 还原前后."""
        conn = await self.store.connection()
        out: dict[str, Any] = {}
        for table in SUPERSEDED:
            async with conn.execute(f"SELECT * FROM {table} ORDER BY id") as cur:
                names = [d[0] for d in cur.description]
                keep = [i for i, n in enumerate(names) if n != "restored_at"]  # 还原时才写的标记, 不算内容
                out[table] = [tuple(r[i] for i in keep) for r in await cur.fetchall()]
        async with conn.execute("SELECT * FROM fetch_attempts ORDER BY id") as cur:
            out["fetch_attempts"] = [tuple(r) for r in await cur.fetchall()]
        pconn = await self.pages._ensure()
        async with pconn.execute(
            "SELECT sha256, body_zst, size, content_type, first_seen_at FROM pages ORDER BY sha256"
        ) as cur:
            out["pages"] = [tuple(r) for r in await cur.fetchall()]
        return out

    async def close(self) -> None:
        await self.store.close()
        await self.pages.close()
        await self.lineage.close()


@pytest_asyncio.fixture
async def env(tmp_path: Path):
    e = Env(tmp_path)
    await e.lineage.connection()  # lineage.db 存在 (第二层没有引用)
    yield e
    await e.close()


async def seed(env: Env) -> dict[str, str]:
    """dmm: v1 (被 v2 取代, 有自己的 seen 与一份独有原文) + v2 (当前, 与 v1 共用一份原文); javbus: 只有当前行."""
    first = _obs("dmm", "v1", b"page-shared")
    first.pages.append(_page(b"page-v1-only"))  # v1 自己独有的一份原文
    await env.record(first)
    await env.record(_obs("dmm", "v1", b"page-v1-again"))  # v1 的 seen 行: 内容没变, 只记页面元信息, 不存正文
    await env.record(_obs("dmm", "v2", b"page-shared"), _obs("javbus", "j", b"page-j"))
    await env.age_superseded()
    conn = await env.store.connection()
    async with conn.execute("SELECT payload_sha256 FROM snapshots ORDER BY id") as cur:
        shas = [r[0] for r in await cur.fetchall()]
    return {"v1": shas[0], "v2": shas[1], "j": shas[2]}


async def count(env: Env, table: str) -> int:
    conn = await env.store.connection()
    async with conn.execute(f"SELECT COUNT(*) FROM {table}") as cur:
        return int((await cur.fetchone() or (0,))[0])


async def purge(env: Env, **kw: Any):
    return await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY, **kw)


# ---------------------------------------------------------------- 规则


@pytest.mark.asyncio
async def test_purges_only_expired_superseded_and_never_current_rows(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    assert (report.snapshots, report.seen, report.page_fetches) == (1, 1, 3)
    conn = await env.store.connection()
    rows = await ao.history_rows(conn, "snapshots")
    assert sorted(r["site_key"] for r in rows) == ["dmm", "javbus"]  # v1 没了, 两个当前行都在
    assert all(r["superseded_by"] is None for r in rows)


@pytest.mark.asyncio(loop_scope="function")
async def test_recently_superseded_rows_are_kept(env: Env) -> None:
    await seed(env)
    recent = (NOW - timedelta(days=20)).isoformat(timespec="seconds")
    await env.age_superseded(recent)
    report = await purge(env)
    assert report.snapshots == 0 and report.purge_id is None
    assert await count(env, "snapshots") == 3 and not env.archive.exists()


@pytest.mark.asyncio
async def test_current_rows_survive_even_when_ancient(env: Env) -> None:
    await env.record(_obs("dmm", "only", b"p"))
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    report = await purge(env)
    assert report.snapshots == 0 and await count(env, "snapshots") == 1


@pytest.mark.asyncio
async def test_all_scope_can_purge_current_rows_but_layer_two_still_protects(env: Env) -> None:
    hashes = await seed(env)
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    await env.reference(hashes["j"])
    report = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert report.snapshots == 2  # v1 与 dmm 的当前 v2; javbus 的当前行被第二层引用, 保留
    assert report.kept_in_use == 1
    rows = await ao.history_rows(conn, "snapshots")
    assert [r["site_key"] for r in rows] == ["javbus"]


@pytest.mark.asyncio
async def test_all_scope_counts_seen_rows_as_recent_observation(env: Env) -> None:
    await env.record(_obs("dmm", "only", b"p"))
    await env.record(_obs("dmm", "only", b"p"))  # seen 行: 刚刚又看到
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    report = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert report.snapshots == 0


@pytest.mark.asyncio
async def test_snapshots_in_use_by_layer_two_are_kept(env: Env) -> None:
    hashes = await seed(env)
    await env.reference(hashes["v1"])
    preview = await purge(env, dry_run=True)
    assert preview.snapshots == 0 and preview.kept_in_use == 1 and preview.kept_in_use_hashes == 1
    report = await purge(env)
    assert report.snapshots == 0 and await count(env, "snapshots") == 3
    assert not env.archive.exists()  # 没有可清的, 不写包


@pytest.mark.asyncio
async def test_verdict_references_protect_too_but_superseded_layer_two_rows_do_not(env: Env) -> None:
    hashes = await seed(env)
    await env.reference(hashes["v1"], table=VERDICTS)
    assert (await purge(env, dry_run=True)).kept_in_use == 1
    conn = await env.lineage.connection()
    await conn.execute(f"UPDATE {VERDICTS} SET superseded_by = 0, superseded_at = ?", [OLD])  # 第二层已经改判: 不再引用
    await conn.commit()
    assert (await purge(env, dry_run=True)).kept_in_use == 0


@pytest.mark.asyncio
async def test_orphan_pages_are_purged_and_shared_pages_stay(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    assert report.pages == 1  # 只有 v1 的 seen 带的那份; 与 v2 共用的与 javbus 的都留着
    pconn = await env.pages._ensure()
    async with pconn.execute("SELECT COUNT(*) FROM pages") as cur:
        assert (await cur.fetchone() or (0,))[0] == 2
    assert await env.pages.get(hashlib.sha256(b"page-v1-again").hexdigest()) is None
    assert await env.pages.get(hashlib.sha256(b"page-shared").hexdigest()) == b"page-shared"


@pytest.mark.asyncio
async def test_pages_referenced_by_failed_attempts_are_not_purged(env: Env) -> None:
    await seed(env)
    await env.store.record_observations(
        subject_kind="movie",
        subject_key="AAA-001",
        observations=[],
        attempts=[FetchAttempt("heyzo", "miss", NOW, pages=[_page(b"page-v1-only")])],
    )
    report = await purge(env)
    assert report.pages == 0  # 原文还被失败尝试引用


@pytest.mark.asyncio
async def test_log_and_purged_snapshots_are_written(env: Env) -> None:
    hashes = await seed(env)
    report = await purge(env, decided_by="auto")
    conn = await env.store.connection()
    logs = await ao.history_rows(conn, "purge_log")
    assert len(logs) == 1
    log = logs[0]
    assert (log["action"], log["decided_by"], log["scope"], log["retention_days"]) == (
        "purge",
        "auto",
        "superseded_only",
        183,
    )
    assert (log["snapshots"], log["seen"], log["page_fetches"], log["pages"]) == (1, 1, 3, 1)
    assert log["bytes"] == report.bytes > 0
    assert log["archive_path"] == report.archive_path and log["archive_path"].startswith("purged-")
    assert log["archive_sha256"] and log["cutoff"] == cutoff_for(NOW, 183).isoformat(timespec="seconds")
    purged = await ao.history_rows(conn, "purged_snapshots")
    assert [
        (p["payload_sha256"], p["site_key"], p["subject_kind"], p["subject_key"], p["purge_id"]) for p in purged
    ] == [(hashes["v1"], "dmm", "movie", "AAA-001", log["id"])]
    assert purged[0]["purged_at"] == NOW.isoformat(timespec="seconds") and purged[0]["fetched_at"]
    assert report.purge_id == log["id"] and (env.archive / str(report.archive_path)).is_file()


@pytest.mark.asyncio
async def test_package_layout_is_zstd_tar_with_rows_and_pages(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    with tarfile.open(env.archive / str(report.archive_path), "r:zst") as tar:
        names = tar.getnames()
    assert "manifest.json" in names and "pages/index.jsonl" in names
    assert any(n.startswith("rows/snapshots-") for n in names) and any(
        n.startswith("pages/") and n.endswith(".zst") for n in names
    )


# ---------------------------------------------------------------- 五条必测


@pytest.mark.asyncio
async def test_lineage_unreadable_aborts_the_whole_purge(env: Env) -> None:
    """(a) lineage.db 读不到 (文件缺失 / 内容损坏 / 缺表) 时整次中止, 什么都没改, 没有回收包; 预览同样报错, 不降级成只看时间."""
    await seed(env)
    before = await env.dump()
    lineage = env.root / "lineage.db"
    await env.lineage.close()

    lineage.rename(env.root / "lineage.moved")  # 缺失
    with pytest.raises(PurgeAborted):
        await purge(env)
    with pytest.raises(PurgeAborted):
        await purge(env, dry_run=True)

    lineage.write_bytes(b"this is not a sqlite database" * 100)  # 损坏
    with pytest.raises(PurgeAborted):
        await purge(env)
    lineage.unlink()

    with sqlite3.connect(lineage) as conn:  # 能打开但缺表
        conn.execute("CREATE TABLE unrelated (x)")
    with pytest.raises(PurgeAborted):
        await purge(env)

    assert await env.dump() == before
    assert not env.archive.exists() or not list(env.archive.iterdir())
    assert await count(env, "purge_log") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["write", "verify"])
async def test_package_not_built_deletes_nothing(env: Env, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    """(b) 回收包没打成 (写失败) 或读回校验没过时, 不删任何数据, 也不留残包."""
    await seed(env)
    before = await env.dump()

    async def boom(*_a: Any, **_k: Any) -> None:
        raise PurgeAborted("校验没过") if stage == "verify" else OSError("disk full")

    monkeypatch.setattr(SourcesPurger, "_write_package" if stage == "write" else "_verify_package", boom)
    with pytest.raises((OSError, PurgeAborted)):
        await purge(env)
    monkeypatch.undo()
    assert await env.dump() == before
    assert not env.archive.exists() or not list(env.archive.iterdir())
    assert await count(env, "purge_log") == 0 and await count(env, "purged_snapshots") == 0
    assert (await purge(env)).snapshots == 1  # 之后可以正常清


@pytest.mark.asyncio
async def test_corrupt_package_fails_verification(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """包写出来后被破坏 (读回的内容与清单不一致): 校验拦住, 不删数据."""
    await seed(env)
    before = await env.dump()
    real = SourcesPurger._write_package

    async def corrupting(self, conn, plan, part, **kw):
        digest = await real(self, conn, plan, part, **kw)
        part.write_bytes(part.read_bytes()[:-40])  # 截断
        return digest

    monkeypatch.setattr(SourcesPurger, "_write_package", corrupting)
    with pytest.raises(PurgeAborted):
        await purge(env)
    assert await env.dump() == before
    assert not list(env.archive.iterdir())


@pytest.mark.asyncio
async def test_restore_brings_back_identical_rows_and_pages(env: Env) -> None:
    """(c) 一键还原后, 三张表的行 (含 id 与全部列) 与原文库的内容和清理前逐项一致."""
    await seed(env)
    before = await env.dump()
    report = await purge(env)
    assert report.snapshots == 1 and (await env.dump()) != before
    restored = await env.purger.restore(report.purge_id or 0)
    assert (restored.snapshots, restored.seen, restored.page_fetches, restored.pages, restored.skipped) == (
        1,
        1,
        3,
        1,
        0,
    )
    after = await env.dump()
    assert after == before
    assert len(after["snapshots"]) == 3 and len(after["pages"]) == 3
    conn = await env.store.connection()
    logs = await ao.history_rows(conn, "purge_log")
    assert [(r["action"], r["ref_id"]) for r in logs] == [("purge", None), ("restore", report.purge_id)]
    assert len(await ao.history_rows(conn, "purged_snapshots")) == 1  # 只追加: 清理记录不删, 还原由 restore 行表明
    listed = await env.purger.list_purges(trash_retention_days=30)
    assert [(p.id, p.status) for p in listed] == [(report.purge_id, "restored")]


@pytest.mark.asyncio
async def test_test_mode_blocks_purge(env: Env) -> None:
    """(d) 测试模式开着不清 (含回收包到期); 预览仍能看, 标 blocked."""
    await seed(env)
    before = await env.dump()
    env.test_mode = True
    with pytest.raises(PurgeRefused):
        await purge(env)
    preview = await purge(env, dry_run=True)
    assert preview.blocked == "test_mode" and preview.snapshots == 1
    assert await env.dump() == before and not env.archive.exists()
    env.test_mode = False
    report = await purge(env)
    env.test_mode = True
    env.clock = datetime.now(UTC) + timedelta(days=400)
    assert (await env.purger.expire(trash_retention_days=30)).expired == 0
    assert (env.archive / str(report.archive_path)).is_file()


@pytest.mark.asyncio
async def test_dry_run_changes_nothing(env: Env) -> None:
    """(e) dry_run 只给预览: 不改库、不改原文库、不写包、不写日志; 数字与随后真清的一致."""
    await seed(env)
    before = await env.dump()
    logs_before = await count(env, "purge_log")
    preview = await purge(env, dry_run=True)
    assert preview.dry_run and preview.purge_id is None and preview.archive_path is None
    assert (preview.snapshots, preview.seen, preview.page_fetches, preview.pages) == (1, 1, 3, 1)
    assert preview.bytes > 0 and preview.samples[0].site_key == "dmm"
    assert await env.dump() == before
    assert await count(env, "purge_log") == logs_before == 0 and await count(env, "purged_snapshots") == 0
    assert not env.archive.exists()
    report = await purge(env)
    assert (report.snapshots, report.seen, report.page_fetches, report.pages, report.bytes) == (
        preview.snapshots,
        preview.seen,
        preview.page_fetches,
        preview.pages,
        preview.bytes,
    )


# ---------------------------------------------------------------- 还原 / 到期 / 自动


@pytest.mark.asyncio
async def test_restore_skips_conflicting_rows_and_reports_them(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    conn = await env.store.connection()
    # 清理后同 id 的位置被别的行占了: 还原时该行跳过并报告, 其余照常放回
    await conn.execute(
        "INSERT INTO snapshot_seen (id, snapshot_id, seen_at, created_at, code_version, source) "
        "VALUES (1, 99, 'x', 'x', 'x', 'x')"
    )
    await conn.commit()
    restored = await env.purger.restore(report.purge_id or 0)
    assert restored.snapshots == 1 and restored.seen == 0 and restored.page_fetches == 3
    assert restored.skipped == 1 and restored.skipped_ids == {"snapshot_seen": [1]}
    async with conn.execute("SELECT snapshot_id FROM snapshot_seen WHERE id = 1") as cur:
        assert (await cur.fetchone() or (0,))[0] == 99  # 占位的行原样没动


@pytest.mark.asyncio
async def test_restore_twice_unknown_and_tampered_are_refused(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    with pytest.raises(PurgeNotFound):
        await env.purger.restore(999)
    package = env.archive / str(report.archive_path)
    data = package.read_bytes()
    package.write_bytes(data + b"x")  # 被改过
    before = await env.dump()
    with pytest.raises(PurgePackageCorrupt):
        await env.purger.restore(report.purge_id or 0)
    assert await env.dump() == before
    package.write_bytes(data)
    await env.purger.restore(report.purge_id or 0)
    with pytest.raises(PurgeRefused):
        await env.purger.restore(report.purge_id or 0)


@pytest.mark.asyncio
async def test_expired_package_is_deleted_and_logged(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    package = env.archive / str(report.archive_path)
    assert (await env.purger.expire(trash_retention_days=30)).expired == 0  # 还没到期
    assert (await env.purger.expire(trash_retention_days=0)).expired == 0  # 0 = 不按时间到期
    env.clock = datetime.now(UTC) + timedelta(days=31)
    done = await env.purger.expire(trash_retention_days=30)
    assert done.expired == 1 and not package.exists()
    assert (await env.purger.expire(trash_retention_days=30)).expired == 0  # 不重复记
    conn = await env.store.connection()
    logs = await ao.history_rows(conn, "purge_log")
    assert [(r["action"], r["ref_id"], r["decided_by"]) for r in logs] == [
        ("purge", None, "unknown"),
        ("expire", report.purge_id, "auto"),
    ]
    assert [(p.status, p.archive_exists) for p in await env.purger.list_purges(trash_retention_days=30)] == [
        ("expired", False)
    ]
    with pytest.raises(PurgeRefused):
        await env.purger.restore(report.purge_id or 0)


@pytest.mark.asyncio
async def test_missing_package_is_listed_as_missing(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    (env.archive / str(report.archive_path)).unlink()
    assert [p.status for p in await env.purger.list_purges(trash_retention_days=30)] == ["missing"]
    with pytest.raises(PurgePackageGone):
        await env.purger.restore(report.purge_id or 0)


@pytest.mark.asyncio
async def test_auto_purge_runs_at_most_once_a_day_and_only_when_enabled(env: Env) -> None:
    await seed(env)
    kw = {"retention_days": 183, "scope": SourcesPurgeScope.SUPERSEDED_ONLY}
    assert await env.purger.run_auto(enabled=False, **kw) is None
    first = await env.purger.run_auto(enabled=True, **kw)
    assert first is not None and first.snapshots == 1
    conn = await env.store.connection()
    assert [r["decided_by"] for r in await ao.history_rows(conn, "purge_log")] == ["auto"]
    assert await env.purger.run_auto(enabled=True, **kw) is None  # 同一天不再跑 (进程内记录)
    fresh = SourcesPurger(  # 重启后: 看 purge_log 里最近一次自动清理
        env.store,
        env.pages,
        lineage_path=env.root / "lineage.db",
        archive_dir=env.archive,
        test_mode_active=env._test_mode,
        clock=lambda: datetime.now(UTC),
    )
    assert await fresh.run_auto(enabled=True, **kw) is None
    env.clock = datetime.now(UTC) + timedelta(days=2)
    assert await env.purger.run_auto(enabled=True, **kw) is not None  # 过了一天又能跑 (这次没有可清的)


@pytest.mark.asyncio
async def test_auto_purge_only_logs_when_the_library_cannot_be_opened(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken() -> None:
        raise DatabaseUnavailable("\u6253\u4e0d\u5f00")

    monkeypatch.setattr(env.purger._store, "connection", broken)

    assert await env.purger.run_auto(enabled=True, retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY) is None


@pytest.mark.asyncio
async def test_auto_purge_swallows_refusals(env: Env) -> None:
    await seed(env)
    env.test_mode = True
    assert await env.purger.run_auto(enabled=True, retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY) is None
    assert await count(env, "snapshots") == 3


@pytest.mark.asyncio
async def test_concurrent_observation_is_not_lost(env: Env) -> None:
    """清理持写入锁整段完成; 清理前后写入的观测都完整, 原文不会被误删成悬空引用."""
    await seed(env)
    await asyncio.gather(
        purge(env),
        env.record(_obs("dmm", "v1", b"page-v1-again")),  # 与要清的 v1 里的原文同一份
    )
    conn = await env.store.connection()
    async with conn.execute("SELECT DISTINCT page_sha256 FROM page_fetches WHERE page_sha256 IS NOT NULL") as cur:
        referenced = {r[0] for r in await cur.fetchall()}
    for sha in referenced:
        assert await env.pages.get(sha) is not None


@pytest.mark.asyncio
async def test_retention_days_setting_moves_the_cutoff(env: Env) -> None:
    await seed(env)
    eight_months_ago = (NOW - timedelta(days=245)).isoformat(timespec="seconds")
    await env.age_superseded(eight_months_ago)
    longer = await env.purger.purge(retention_days=365, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
    shorter = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
    assert (longer.snapshots, shorter.snapshots) == (0, 1)
    assert cutoff_for(NOW, 365) < cutoff_for(NOW, 183)


@pytest.mark.asyncio
async def test_retention_days_cutoff_is_plain_days() -> None:
    assert cutoff_for(NOW, 1) == NOW - timedelta(days=1)
    assert cutoff_for(NOW, 183) == NOW - timedelta(days=183)
    assert cutoff_for(NOW, 3650) == NOW - timedelta(days=3650)


@pytest.mark.asyncio
async def test_preview_and_purge_use_the_day_cutoff(env: Env) -> None:
    await seed(env)
    await env.age_superseded((NOW - timedelta(days=50)).isoformat(timespec="seconds"))
    kept = await env.purger.purge(retention_days=60, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
    due = await env.purger.purge(retention_days=40, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
    assert (kept.snapshots, due.snapshots) == (0, 1)
    assert due.retention_days == 40 and due.cutoff == cutoff_for(NOW, 40).isoformat(timespec="seconds")
    done = await env.purger.purge(retention_days=40, scope=SourcesPurgeScope.SUPERSEDED_ONLY)
    assert done.snapshots == 1
    (log,) = await ao.history_rows(await env.store.connection(), "purge_log")
    assert log["retention_days"] == 40 and log["retention_months"] is None


@pytest.mark.asyncio
async def test_scope_all_keeps_the_backfilled_tail_row_of_each_site(env: Env) -> None:
    """``all`` 不再被拦, 但 ``superseded_by = 0`` (回填来的、该站仅有的最新一份) 照旧不清."""
    await seed(env)
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.execute("UPDATE snapshots SET superseded_by = 0, superseded_at = ? WHERE site_key = 'javbus'", [OLD])
    await conn.commit()
    report = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert report.purge_id is not None
    async with conn.execute("SELECT site_key FROM snapshots WHERE superseded_by = 0") as cur:
        assert [r[0] for r in await cur.fetchall()] == ["javbus"]


@pytest.mark.asyncio
async def test_old_purge_log_with_retention_months_still_restores_and_expires(env: Env) -> None:
    """旧记录 (只有 ``retention_months``, ``retention_days`` 为空) 与旧回收包照常能还原、到期; 还原 / 到期行把两列都抄过去."""
    await seed(env)
    before = await env.dump()
    report = await purge(env)
    assert report.purge_id is not None
    conn = await env.store.connection()
    await conn.execute(
        "UPDATE purge_log SET retention_months = 6, retention_days = NULL WHERE id = ?", [report.purge_id]
    )
    await conn.commit()
    restored = await env.purger.restore(report.purge_id)
    assert restored.snapshots == 1 and await env.dump() == before
    rows = await ao.history_rows(conn, "purge_log")
    restore_row = next(r for r in rows if r["action"] == "restore")
    assert (restore_row["retention_months"], restore_row["retention_days"]) == (6, None)
    env.clock = datetime.now(UTC) + timedelta(days=31)
    assert (await env.purger.expire(trash_retention_days=30)).expired == 1
    expire_row = next(r for r in await ao.history_rows(conn, "purge_log") if r["action"] == "expire")
    assert expire_row["ref_id"] == report.purge_id
    assert (expire_row["retention_months"], expire_row["retention_days"]) == (6, None)


@pytest.mark.asyncio
async def test_v6_database_gets_the_retention_days_column(tmp_path: Path) -> None:
    path = tmp_path / SOURCES_DB_NAME
    first = SourcesStore(path)
    await first.connection()
    await first.close()
    with sqlite3.connect(path) as raw:
        raw.execute("ALTER TABLE purge_log DROP COLUMN retention_days")
        raw.execute(
            "INSERT INTO purge_log (action, retention_months, created_at, code_version, source) VALUES ('purge', 6, 't', 't', 'x')"
        )
        raw.execute("PRAGMA user_version = 6")
    store = SourcesStore(path)
    conn = await store.connection()
    (row,) = await ao.history_rows(conn, "purge_log")
    assert row["retention_months"] == 6 and row["retention_days"] is None
    async with conn.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone() or (0,))[0] >= 7
    await store.close()


@pytest.mark.asyncio
async def test_janitor_does_not_auto_purge_when_switched_off(env: Env) -> None:
    await seed(env)
    hot = SimpleNamespace(
        trash=SimpleNamespace(retention_days=30),
        sources=SimpleNamespace(
            auto_purge=False, retention_days=183, purge_scope=SourcesPurgeScope.ALL, miss_page_retention_days=0
        ),
    )
    janitor = TrashJanitor(None, SimpleNamespace(hot=hot), None, sources_purger=env.purger)  # pyright: ignore[reportArgumentType]
    await janitor.run_sources_once()
    assert await count(env, "purge_log") == 0 and await count(env, "snapshots") == 3


@pytest.mark.asyncio
async def test_janitor_expires_packages_and_runs_auto_purge_from_settings(env: Env) -> None:
    await seed(env)
    hot = SimpleNamespace(
        trash=SimpleNamespace(retention_days=30),
        sources=SimpleNamespace(
            auto_purge=False,
            retention_days=183,
            purge_scope=SourcesPurgeScope.SUPERSEDED_ONLY,
            miss_page_retention_days=0,
        ),
    )
    janitor = TrashJanitor(None, SimpleNamespace(hot=hot), None, sources_purger=env.purger)  # pyright: ignore[reportArgumentType]
    await janitor.run_sources_once()
    assert await count(env, "purge_log") == 0  # 自动清理没开
    hot.sources.auto_purge = True
    await janitor.run_sources_once()
    conn = await env.store.connection()
    assert [(r["action"], r["decided_by"]) for r in await ao.history_rows(conn, "purge_log")] == [("purge", "auto")]
    env.clock = datetime.now(UTC) + timedelta(days=31)
    await janitor.run_sources_once()
    assert [r["action"] for r in await ao.history_rows(conn, "purge_log")] == ["purge", "expire"]


# ---------------------------------------------------------------- 审核第 1 轮: 必须修


def _age(path: Path, when: datetime) -> None:
    stamp = when.timestamp()
    os.utime(path, (stamp, stamp))


def _packages(env: Env) -> list[Path]:
    return sorted(env.archive.glob("purged-*.tar.zst")) if env.archive.exists() else []


def _parts(env: Env) -> list[Path]:
    return sorted(env.archive.glob("*.part")) if env.archive.exists() else []


@pytest.mark.asyncio
async def test_r1_cancelled_after_commit_keeps_the_package_and_the_log_points_at_it(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复现 R1: 提交已在 aiosqlite 线程里完成, 协程这时才被取消 -- 数据已删, 包必须还在, purge_log 指向它, 能还原."""
    await seed(env)
    before = await env.dump()
    real = SourcesPurger._delete_rows

    async def commit_then_cancel(self: SourcesPurger, *a: Any, **k: Any) -> int:
        await real(self, *a, **k)  # 提交完成
        raise asyncio.CancelledError

    monkeypatch.setattr(SourcesPurger, "_delete_rows", commit_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await purge(env)
    monkeypatch.undo()

    (package,) = _packages(env)
    assert not _parts(env)
    conn = await env.store.connection()
    (log,) = await ao.history_rows(conn, "purge_log")
    assert log["archive_path"] == package.name and log["action"] == "purge"
    assert await env.dump() != before  # 数据确实删了
    assert not env.store.write_lock.locked()
    restored = await env.purger.restore(log["id"])
    assert restored.snapshots == 1 and await env.dump() == before


@pytest.mark.asyncio
async def test_cancel_while_deleting_waits_for_the_commit_and_keeps_everything_consistent(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真正的取消 (不是模拟): 删行阶段被 cancel, 事务照常提交完 (shield), 写入锁在那之后才放, 包与记录齐全."""
    await seed(env)
    before = await env.dump()
    real = SourcesPurger._delete_rows
    started = asyncio.Event()

    async def slow(self: SourcesPurger, *a: Any, **k: Any) -> int:
        started.set()
        await asyncio.sleep(0.2)
        return await real(self, *a, **k)

    monkeypatch.setattr(SourcesPurger, "_delete_rows", slow)
    task = asyncio.create_task(purge(env))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.undo()
    assert not env.store.write_lock.locked()
    (package,) = _packages(env)
    conn = await env.store.connection()
    (log,) = await ao.history_rows(conn, "purge_log")
    assert log["archive_path"] == package.name and await count(env, "purged_snapshots") == 1
    assert await count(env, "snapshots") == 2
    await env.purger.restore(log["id"])
    assert await env.dump() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_failure_in_the_delete_step_removes_the_package_only_if_the_log_has_no_trace(
    env: Env, monkeypatch: pytest.MonkeyPatch, committed: bool
) -> None:
    """改名成正式包之后出异常: 回滚后 purge_log 里没有这个包才删它; 已经提交 (有记录) 的包一定留着."""
    await seed(env)
    before = await env.dump()
    real = SourcesPurger._delete_rows

    async def fail(self: SourcesPurger, *a: Any, **k: Any) -> int:
        if committed:
            await real(self, *a, **k)
        raise RuntimeError("boom")

    monkeypatch.setattr(SourcesPurger, "_delete_rows", fail)
    with pytest.raises(RuntimeError):
        await purge(env)
    monkeypatch.undo()
    if committed:
        assert len(_packages(env)) == 1 and await count(env, "purge_log") == 1
    else:
        assert not _packages(env) and await count(env, "purge_log") == 0
        assert await env.dump() == before
    assert not _parts(env)


@pytest.mark.asyncio
async def test_unlink_failure_does_not_mask_the_cancellation(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """清理 ``.part`` 时 unlink 失败 (被占用等) 不能盖掉原来的 CancelledError."""
    await seed(env)

    async def cancelled_after_partial_write(self: SourcesPurger, conn: Any, plan: Any, part: Path, **k: Any) -> str:
        part.write_bytes(b"partial")
        raise asyncio.CancelledError

    real_unlink = Path.unlink

    def locked(self: Path, *a: Any, **k: Any) -> None:
        if self.name.endswith(".part"):
            raise PermissionError("locked")
        real_unlink(self, *a, **k)

    monkeypatch.setattr(SourcesPurger, "_write_package", cancelled_after_partial_write)
    monkeypatch.setattr(Path, "unlink", locked)
    with pytest.raises(asyncio.CancelledError):
        await purge(env)
    monkeypatch.undo()
    assert await count(env, "snapshots") == 3 and await count(env, "purge_log") == 0


@pytest.mark.asyncio
async def test_rename_failure_becomes_purge_aborted_and_removes_the_part(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(env)
    before = await env.dump()
    real_replace = Path.replace

    def denied(self: Path, target: Any) -> Path:
        if self.name.endswith(".part"):
            raise PermissionError("denied")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", denied)
    with pytest.raises(PurgeAborted, match="改名失败"):
        await purge(env)
    monkeypatch.undo()
    assert not _parts(env) and not _packages(env)
    assert await env.dump() == before and await count(env, "purge_log") == 0


@pytest.mark.asyncio
async def test_package_size_read_failure_does_not_report_nothing_was_deleted(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed(env)

    def unreadable(_path: Path) -> int:
        raise OSError("stat failed")

    monkeypatch.setattr(purge_module, "_package_size", unreadable)
    report = await purge(env)
    assert report.purge_id is not None and report.archive_bytes is None and report.archive_path
    assert await count(env, "snapshots") == 2 and len(_packages(env)) == 1


@pytest.mark.asyncio
async def test_part_is_flushed_before_rename_and_directory_after(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    await seed(env)
    events: list[tuple[str, bool, list[str]]] = []

    def flush_file(path: Path) -> None:
        events.append(
            ("file", path.name.endswith(".part") and path.is_file(), sorted(p.name for p in path.parent.iterdir()))
        )

    def flush_dir(path: Path) -> None:
        events.append(("dir", True, sorted(p.name for p in path.iterdir())))

    monkeypatch.setattr(purge_module, "_fsync_file", flush_file)
    monkeypatch.setattr(purge_module, "_fsync_dir", flush_dir)
    report = await purge(env)
    assert [e[0] for e in events] == ["file", "dir"]
    assert events[0][1] and events[0][2] == [f"{report.archive_path}.part"]  # 改名之前: 只有 .part
    assert events[1][2] == [report.archive_path]  # 改名之后刷目录: 只有正式包


@pytest.mark.real_fsync
def test_fsync_helpers_work_on_real_files_and_tolerate_directories_that_cannot_be_opened(tmp_path: Path) -> None:
    target = tmp_path / "x.part"
    target.write_bytes(b"data")
    purge_module._fsync_file(target)
    purge_module._fsync_dir(tmp_path)  # Windows 上打不开目录就跳过, 不能抛
    purge_module._fsync_dir(tmp_path / "missing")


@pytest.mark.asyncio
async def test_r3_new_layer_two_reference_during_packaging_aborts_the_purge(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """复现 R3: 清单算好之后、删行之前, 第二层新引用了要清的快照 -- 整次中止, 什么都没删, 不留包."""
    hashes = await seed(env)
    before = await env.dump()
    real = SourcesPurger._verify_package

    async def verify_then_get_referenced(self: SourcesPurger, path: Path, plan: Any) -> None:
        await real(self, path, plan)
        await env.reference(hashes["v1"])  # 打包与校验期间, 第二层写进了对它的引用

    monkeypatch.setattr(SourcesPurger, "_verify_package", verify_then_get_referenced)
    with pytest.raises(PurgeAborted, match="第二层新引用"):
        await purge(env)
    monkeypatch.undo()
    assert await env.dump() == before
    assert not _packages(env) and not _parts(env) and await count(env, "purge_log") == 0
    again = await purge(env)  # 引用还在: 之后清理会把它列为在用而保留
    assert again.snapshots == 0 and again.kept_in_use == 1


@pytest.mark.asyncio
async def test_r2_restoring_a_purged_current_row_never_makes_two_current_rows_for_one_key(env: Env) -> None:
    """复现 R2: ``purge_scope = all`` 清掉了当前行, 之后同键有了新的当前行; 还原不能再造出第二条当前行."""
    await env.record(_obs("dmm", "旧当前", b"p-old"))
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    purged = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert purged.snapshots == 1 and await count(env, "snapshots") == 0
    await env.record(_obs("dmm", "新当前", b"p-new"))  # 同键 (同站、同详情页) 又观测到了

    restored = await env.purger.restore(purged.purge_id or 0)
    rows = await ao.history_rows(conn, "snapshots")
    current = [r for r in rows if r["superseded_by"] is None]
    assert len(current) == 1 and decode_payload(current[0]["payload"])["title"] == "新当前"
    old = next(r for r in rows if r["id"] != current[0]["id"])
    assert (old["superseded_by"], old["superseded_at"]) == (current[0]["id"], NOW.isoformat(timespec="seconds"))
    assert datetime.fromisoformat(old["superseded_at"]) >= datetime.fromisoformat(old["fetched_at"])
    assert restored.snapshots == 1 and restored.superseded_on_restore == [old["id"]]
    (restore_log,) = [r for r in await ao.history_rows(conn, "purge_log") if r["action"] == "restore"]
    assert str(old["id"]) in (restore_log["note"] or "")


@pytest.mark.asyncio
async def test_restoring_a_purged_current_row_without_conflict_keeps_it_current(env: Env) -> None:
    await env.record(_obs("dmm", "唯一", b"p"))
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    before = await env.dump()
    purged = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    restored = await env.purger.restore(purged.purge_id or 0)
    assert restored.superseded_on_restore == [] and await env.dump() == before


@pytest.mark.asyncio
async def test_scope_all_is_selectable_and_runs_in_automatic_purges(env: Env) -> None:
    """``all`` 放出来了: 设置里不再隐藏, 自动清理也照设置跑 (当前行超期未再出现的会清)."""
    props = SourcesConfig.model_json_schema()["properties"]
    assert "x-hidden" not in props["purge_scope"] and "x-hidden" not in props["retention_days"]
    assert "x-hidden" not in props["auto_purge"]
    await seed(env)
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    report = await env.purger.run_auto(enabled=True, retention_days=183, scope=SourcesPurgeScope.ALL)
    assert report is not None and report.scope is SourcesPurgeScope.ALL and report.snapshots > 0
    assert await count(env, "purge_log") == 1 and _packages(env)


# ---------------------------------------------------------------- 审核第 1 轮: 建议


def _expect(preview, **override: Any) -> PurgeExpectation:
    """确认请求: 带回预览得到的全部数字 (含 id 集合摘要与保留期); ``override`` 改其中几项造「对不上」."""
    fields: dict[str, Any] = {
        "cutoff": preview.cutoff,
        "scope": preview.scope,
        "snapshots": preview.snapshots,
        "resource_fetches": preview.resource_fetches,
        "ids_digest": preview.ids_digest,
        "retention_days": preview.retention_days,
    }
    return PurgeExpectation(**{**fields, **override})


@pytest.mark.asyncio
async def test_confirm_request_uses_the_previewed_cutoff_and_rejects_stale_expectations(env: Env) -> None:
    await seed(env)
    preview = await purge(env, dry_run=True)
    expect = _expect(preview)
    before = await env.dump()

    cases = {
        "下载记录数对不上": _expect(preview, resource_fetches=3),
        "快照数对不上": _expect(preview, snapshots=2),
        "范围对不上": _expect(preview, scope=SourcesPurgeScope.ALL),
        "分界时刻更晚": _expect(preview, cutoff=(NOW + timedelta(days=1)).isoformat()),
        "分界时刻坏了": _expect(preview, cutoff="not a time"),
        "id 集合摘要对不上": _expect(preview, ids_digest="0" * 64),
    }
    for label, wrong in cases.items():
        with pytest.raises(PurgeMismatch):
            await purge(env, expect=wrong)
        assert await env.dump() == before, label
    assert not _packages(env) and await count(env, "purge_log") == 0

    env.clock = NOW + timedelta(hours=1)  # 确认时「现在」已经往后走了, 仍按预览的分界时刻执行
    report = await purge(env, expect=expect)
    assert report.snapshots == 1 and report.cutoff == preview.cutoff and report.purge_id is not None


@pytest.mark.asyncio
async def test_confirm_request_fails_when_data_changed_after_the_preview(env: Env) -> None:
    await seed(env)
    preview = await purge(env, dry_run=True)
    await env.record(_obs("dmm", "v3", b"page-v3"))  # 预览之后又来了新内容: v2 被取代 (但取代时间是现在, 不在清单里)
    conn = await env.store.connection()
    await conn.execute(
        "UPDATE snapshots SET superseded_at = ? WHERE superseded_at > ?", [OLD, "2026-06-01T00:00:00+00:00"]
    )
    await conn.commit()
    with pytest.raises(PurgeMismatch, match="预览之后数据变了"):
        await purge(env, expect=_expect(preview))
    assert await count(env, "purge_log") == 0 and not _packages(env)


@pytest.mark.asyncio
async def test_confirm_with_same_counts_but_different_rows_is_a_mismatch(env: Env) -> None:
    """建议 5: 预览返回待删 id 集合的摘要; 条数相同、行换了一批 (预览之后一份过期、另一份被新引用) 也要被发现, 返回 409 对应的 PurgeMismatch."""
    await seed(env)
    preview = await purge(env, dry_run=True)
    assert preview.ids_digest and len(preview.ids_digest) == 64 and preview.snapshots == 1
    conn = await env.store.connection()
    # 换一批: 原来要清的 v1 (id 1) 变成当前行不可清的状态之外, 另一行 (javbus, id 3) 变成过期被取代 -> 条数仍是 1
    await conn.execute("UPDATE snapshots SET superseded_at = NULL, superseded_by = NULL WHERE id = 1")
    await conn.execute("UPDATE snapshots SET superseded_at = ?, superseded_by = 2 WHERE id = 3", [OLD])
    await conn.commit()
    now_preview = await purge(env, dry_run=True)
    assert now_preview.snapshots == preview.snapshots and now_preview.ids_digest != preview.ids_digest
    before = await env.dump()
    with pytest.raises(PurgeMismatch, match="换了一批"):
        await purge(env, expect=_expect(preview))
    assert await env.dump() == before and await count(env, "purge_log") == 0 and not _packages(env)


@pytest.mark.asyncio
async def test_purge_log_records_the_previewed_retention_days(env: Env) -> None:
    """小问题 5: 清理记录里的保留期是预览时的值 (分界时刻就是按它算的), 不是确认时设置里的当前值."""
    await seed(env)
    preview = await purge(env, dry_run=True)
    assert preview.retention_days == 183
    report = await env.purger.purge(
        retention_days=90,  # 预览之后设置改成 90 天 (分界更晚, 预览的分界仍不晚于它, 可以确认)
        scope=SourcesPurgeScope.SUPERSEDED_ONLY,
        expect=_expect(preview),
    )
    assert report.retention_days == 183 and report.cutoff == preview.cutoff
    (log,) = await ao.history_rows(await env.store.connection(), "purge_log")
    assert log["retention_days"] == 183 and log["cutoff"] == preview.cutoff


def _rewrite_package(source: Path, target: Path, replace: dict[str, bytes]) -> None:
    with tarfile.open(source, "r:zst") as src, tarfile.open(target, "w:zst") as dst:
        for member in src:
            handle = src.extractfile(member)
            data = replace.get(member.name, handle.read() if handle else b"")
            info = tarfile.TarInfo(member.name)
            info.size = len(data)
            dst.addfile(info, io.BytesIO(data))


@pytest.mark.asyncio
async def test_package_scan_streams_members_and_checks_every_page_hash(env: Env, tmp_path: Path) -> None:
    await seed(env)
    report = await purge(env)
    package = env.archive / str(report.archive_path)
    summary = purge_module._scan_package(package)
    assert summary.manifest["counts"]["snapshots"] == 1 and len(summary.page_shas) == 1
    assert not hasattr(summary, "pages") and not hasattr(summary, "rows")  # 概要里没有行内容与原文正文
    (sha,) = summary.page_shas
    tampered = tmp_path / "tampered.tar.zst"
    _rewrite_package(package, tampered, {f"pages/{sha}.zst": zstd.compress(b"not the original page")})
    with pytest.raises(ValueError, match="哈希对不上"):
        purge_module._scan_package(tampered)
    short = tmp_path / "short.tar.zst"
    _rewrite_package(package, short, {"pages/index.jsonl": b""})
    with pytest.raises(ValueError, match="原文条数与 manifest 不符"):
        purge_module._scan_package(short)


@pytest.mark.asyncio
async def test_restore_works_member_by_member_in_small_page_batches(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    many = SiteObservation(
        key="dmm",
        payload={"number": "AAA-001", "title": "v1"},
        detail_url="https://x.test/dmm/AAA-001",
        fetched_at=NOW,
        pages=[_page(b"page-a"), _page(b"page-b"), _page(b"page-c")],
        duration_ms=1,
    )
    await env.record(many)
    await env.record(_obs("dmm", "v2", b"page-shared"))
    await env.age_superseded()
    before = await env.dump()
    report = await purge(env)
    assert report.pages == 3
    monkeypatch.setattr(purge_module, "_PAGE_BATCH", 1)
    calls: list[int] = []
    real = env.pages.restore_rows

    async def spy(rows: Any) -> tuple[int, int]:
        calls.append(len(rows))
        return await real(rows)

    monkeypatch.setattr(env.pages, "restore_rows", spy)
    restored = await env.purger.restore(report.purge_id or 0)
    assert restored.pages == 3 and calls == [1, 1, 1]
    assert await env.dump() == before


@pytest.mark.asyncio
async def test_unrecorded_packages_are_listed_but_never_deleted(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    assert await env.purger.list_unrecorded_packages() == []
    stray = env.archive / "purged-20990101T000000Z.tar.zst"
    stray.write_bytes((env.archive / str(report.archive_path)).read_bytes())
    (env.archive / "notes.txt").write_text("not a package")
    assert await env.purger.list_unrecorded_packages() == [stray.name]
    env.purger._inflight.add(stray.name)  # 正在写的包不算残留
    assert await env.purger.list_unrecorded_packages() == []
    env.purger._inflight.clear()
    assert await env.purger.cleanup_stale_parts() == [] and stray.is_file()  # 维护清理也不碰它
    assert (await env.purger.expire(trash_retention_days=0)).expired == 0 and stray.is_file()


@pytest.mark.asyncio
async def test_stale_part_files_are_removed_after_24_hours(env: Env) -> None:
    env.archive.mkdir(parents=True)
    old, fresh, running = (env.archive / f"purged-{n}.tar.zst.part" for n in ("old", "fresh", "running"))
    for part, age in ((old, timedelta(hours=30)), (fresh, timedelta(hours=1)), (running, timedelta(hours=30))):
        part.write_bytes(b"x")
        stamp = (NOW - age).timestamp()
        os.utime(part, (stamp, stamp))
    other = env.archive / "something.part"
    other.write_bytes(b"x")
    _age(other, NOW - timedelta(days=9))
    env.purger._inflight.add("purged-running.tar.zst")
    assert await env.purger.cleanup_stale_parts() == [old.name]
    assert not old.exists() and fresh.exists() and running.exists() and other.exists()


@pytest.mark.asyncio
async def test_orphan_raw_pages_are_packed_with_the_next_purge_not_deleted_on_their_own(env: Env) -> None:
    orphan = await env.pages.put(b"left behind by a crash")
    nothing = await purge(env, dry_run=True)
    assert nothing.snapshots == 0 and nothing.pages == 0 and nothing.orphan_pages == 0
    assert (await purge(env)).purge_id is None and await env.pages.get(orphan) is not None  # 没有可清的快照: 不单独删

    await seed(env)
    before = await env.dump()
    preview = await purge(env, dry_run=True)
    assert preview.pages == 2 and preview.orphan_pages == 1  # v1 的 seen 原文 + 孤儿
    report = await purge(env)
    assert report.pages == 2 and report.orphan_pages == 1
    assert await env.pages.get(orphan) is None
    await env.purger.restore(report.purge_id or 0)
    assert await env.pages.get(orphan) == b"left behind by a crash"
    assert await env.dump() == before  # 孤儿原文也原样回来了


@pytest.mark.asyncio
async def test_preview_never_creates_the_databases(tmp_path: Path) -> None:
    e = Env(tmp_path)
    try:
        report = await e.purger.purge(retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
        assert report.dry_run and (report.snapshots, report.pages, report.bytes) == (0, 0, 0)
        assert not (tmp_path / SOURCES_DB_NAME).exists() and not (tmp_path / RAW_PAGES_DB_NAME).exists()
        e.test_mode = True
        assert (
            await e.purger.purge(retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
        ).blocked == "test_mode"
        assert not (tmp_path / SOURCES_DB_NAME).exists() and not (tmp_path / RAW_PAGES_DB_NAME).exists()
    finally:
        await e.close()


def test_package_status_is_a_closed_set() -> None:
    fields = {"id": 1, "created_at": "x", "archive_path": None, "archive_exists": False}
    assert PurgePackage(status="available", **fields).status == "available"
    with pytest.raises(ValueError):
        PurgePackage(status="bogus", **fields)  # pyright: ignore[reportArgumentType]


@pytest.mark.asyncio
async def test_restore_error_kinds_are_distinct(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    purge_id = report.purge_id or 0
    package = env.archive / str(report.archive_path)
    data = package.read_bytes()
    conn = await env.store.connection()

    package.write_bytes(data + b"x")
    with pytest.raises(PurgePackageCorrupt):
        await env.purger.restore(purge_id)
    package.unlink()
    with pytest.raises(PurgePackageGone):
        await env.purger.restore(purge_id)
    await conn.execute("UPDATE purge_log SET archive_path = '../evil.tar.zst' WHERE id = ?", [purge_id])
    await conn.commit()
    with pytest.raises(PurgePathInvalid):
        await env.purger.restore(purge_id)
    assert all(issubclass(k, PurgeAborted) for k in (PurgePackageCorrupt, PurgePackageGone, PurgePathInvalid))


@pytest.mark.asyncio
async def test_janitor_removes_stale_parts_too(env: Env) -> None:
    env.archive.mkdir(parents=True)
    stale = env.archive / "purged-x.tar.zst.part"
    stale.write_bytes(b"x")
    _age(stale, NOW - timedelta(days=2))
    hot = SimpleNamespace(
        trash=SimpleNamespace(retention_days=30),
        sources=SimpleNamespace(
            auto_purge=False,
            retention_days=183,
            purge_scope=SourcesPurgeScope.SUPERSEDED_ONLY,
            miss_page_retention_days=0,
        ),
    )
    janitor = TrashJanitor(None, SimpleNamespace(hot=hot), None, sources_purger=env.purger)  # pyright: ignore[reportArgumentType]
    await janitor.run_sources_once()
    assert not stale.exists()


@pytest.mark.asyncio
async def test_preview_counts_snapshots_when_the_raw_page_database_was_never_created(tmp_path: Path) -> None:
    e = Env(tmp_path)
    try:
        for title in ("v1", "v2"):
            await e.record(
                SiteObservation(
                    key="dmm",
                    payload={"number": "AAA-001", "title": title},
                    detail_url="https://x.test/dmm/AAA-001",
                    fetched_at=NOW,
                    pages=[],
                    duration_ms=1,
                )
            )
        await e.age_superseded()
        await e.lineage.connection()
        assert not (tmp_path / RAW_PAGES_DB_NAME).exists()
        report = await e.purger.purge(retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
        assert (report.snapshots, report.pages) == (1, 0)
        assert not (tmp_path / RAW_PAGES_DB_NAME).exists()  # 预览不建它
    finally:
        await e.close()


# ---------------------------------------------------------------- resource_fetches (同理按网址)


async def _resource_dump(env: Env) -> list[tuple]:
    conn = await env.store.connection()
    async with conn.execute("SELECT * FROM resource_fetches ORDER BY id") as cur:
        names = [d[0] for d in cur.description]
        keep = [i for i, n in enumerate(names) if n != "restored_at"]  # 还原时才写的标记, 不算内容
        return [tuple(r[i] for i in keep) for r in await cur.fetchall()]


async def seed_resources(env: Env) -> None:
    """a.jpg: 三次观测 (前两条被取代, 当前行是第三条); b.jpg: 只有当前行. 被取代的两条都改老."""
    for outcome in ("ok", "redownloaded", "content_unchanged"):
        await env.store.record_resource_fetch(url="https://s/a.jpg", outcome=outcome, sha256=outcome)
    await env.store.record_resource_fetch(url="https://s/b.jpg", outcome="ok")
    conn = await env.store.connection()
    await conn.execute("UPDATE resource_fetches SET superseded_at = ? WHERE superseded_at IS NOT NULL", [OLD])
    await conn.commit()


@pytest.mark.asyncio
async def test_resource_fetches_purge_only_expired_superseded_rows_and_never_the_current_one(env: Env) -> None:
    await seed_resources(env)
    report = await purge(env)
    assert (report.snapshots, report.resource_fetches) == (0, 2)
    conn = await env.store.connection()
    left = await ao.history_rows(conn, "resource_fetches")
    assert sorted((r["url"], r["outcome"]) for r in left) == [
        ("https://s/a.jpg", "content_unchanged"),
        ("https://s/b.jpg", "ok"),
    ]
    assert all(r["superseded_by"] is None for r in left)
    log = (await ao.history_rows(conn, "purge_log"))[-1]
    assert (log["action"], log["resource_fetches"]) == ("purge", 2)
    listed = await env.purger.list_purges(trash_retention_days=30)
    assert listed[0].resource_fetches == 2 and listed[0].status == "available"
    with tarfile.open(env.archive / str(report.archive_path), "r:zst") as tar:
        assert "rows/resource_fetches-0001.jsonl" in tar.getnames()


@pytest.mark.asyncio
async def test_recent_superseded_resource_rows_are_kept(env: Env) -> None:
    await seed_resources(env)
    recent = (NOW - timedelta(days=20)).isoformat(timespec="seconds")
    conn = await env.store.connection()
    await conn.execute("UPDATE resource_fetches SET superseded_at = ? WHERE superseded_at IS NOT NULL", [recent])
    await conn.commit()
    before = await _resource_dump(env)
    report = await purge(env)
    assert report.resource_fetches == 0 and await _resource_dump(env) == before


@pytest.mark.asyncio
async def test_scope_all_still_never_purges_current_resource_rows(env: Env) -> None:
    await seed_resources(env)
    conn = await env.store.connection()
    await conn.execute("UPDATE resource_fetches SET fetched_at = ?", [OLD])
    await conn.commit()
    report = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert report.resource_fetches == 2
    assert await count(env, "resource_fetches") == 2  # 每个网址最新一条留着


@pytest.mark.asyncio
async def test_resource_purge_works_together_with_snapshots_and_restores_identically(env: Env) -> None:
    await seed(env)
    await seed_resources(env)
    before, before_resources = await env.dump(), await _resource_dump(env)
    report = await purge(env)
    assert (report.snapshots, report.resource_fetches) == (1, 2)
    assert await count(env, "resource_fetches") == 2
    restored = await env.purger.restore(report.purge_id or 0)
    assert (restored.snapshots, restored.resource_fetches, restored.skipped) == (1, 2, 0)
    assert await env.dump() == before and await _resource_dump(env) == before_resources
    conn = await env.store.connection()
    assert (await ao.history_rows(conn, "purge_log"))[-1]["resource_fetches"] == 2


@pytest.mark.asyncio
async def test_resource_restore_skips_conflicting_ids(env: Env) -> None:
    await seed_resources(env)
    report = await purge(env)
    conn = await env.store.connection()
    first = report.resource_fetches
    assert first == 2
    # 同 id 的行已经被别的数据占了: 跳过并报告
    await conn.execute(
        "INSERT INTO resource_fetches (id, url, outcome, fetched_at, created_at, code_version, source) "
        "VALUES (1, 'https://s/other.jpg', 'ok', ?, ?, 't', 'x')",
        [OLD, OLD],
    )
    await conn.commit()
    restored = await env.purger.restore(report.purge_id or 0)
    assert restored.resource_fetches == 1 and restored.skipped == 1 and restored.skipped_ids["resource_fetches"] == [1]


@pytest.mark.asyncio
async def test_resource_dry_run_and_test_mode_change_nothing(env: Env) -> None:
    await seed_resources(env)
    before = await _resource_dump(env)
    preview = await purge(env, dry_run=True)
    assert preview.dry_run and preview.resource_fetches == 2 and not env.archive.exists()
    assert await _resource_dump(env) == before
    env.test_mode = True
    with pytest.raises(PurgeRefused):
        await purge(env)
    preview = await purge(env, dry_run=True)
    assert preview.blocked == "test_mode" and preview.resource_fetches == 2
    assert await _resource_dump(env) == before and not env.archive.exists()


@pytest.mark.asyncio
async def test_package_without_resource_fetches_still_scans(env: Env, tmp_path: Path) -> None:
    """旧版回收包 (manifest 的 counts / rows 没有 resource_fetches 一项, 也没有该行文件) 照样读得出来."""

    await seed(env)
    report = await purge(env)
    package = env.archive / str(report.archive_path)
    with tarfile.open(package, "r:zst") as tar:
        manifest = json.loads((tar.extractfile("manifest.json") or io.BytesIO()).read())
    manifest["counts"].pop("resource_fetches")
    manifest["rows"].pop("resource_fetches")
    old = tmp_path / "old-format.tar.zst"
    _rewrite_package(package, old, {"manifest.json": json.dumps(manifest).encode()})
    summary = purge_module._scan_package(old)
    assert summary.row_ids["resource_fetches"] == [] and len(summary.row_ids["snapshots"]) == 1


@pytest.mark.asyncio
async def test_head_row_does_not_replace_the_get_row_and_purge_keeps_both_current_rows(env: Env) -> None:
    """GET 行带内容哈希, 一直是那个网址内容的当前记录; HEAD 核对另成一条链. 清理只清被取代且过期的旧行, 两条当前行都不动."""
    url = "https://s/h.jpg"
    await env.store.record_resource_fetch(url=url, outcome="ok", sha256="g1")
    await env.store.record_resource_fetch(url=url, outcome="redownloaded", sha256="g2")  # 取代第一条 GET
    await env.store.record_resource_fetch(url=url, outcome="unchanged", method="HEAD", size=5)
    await env.store.record_resource_fetch(url=url, outcome="unchanged", method="HEAD", size=5)  # 取代第一条 HEAD
    conn = await env.store.connection()
    cur = {(r["method"], r["outcome"]) for r in await ao.current_rows(conn, "resource_fetches", {"url": url})}
    assert cur == {("GET", "redownloaded"), ("HEAD", "unchanged")}
    await conn.execute("UPDATE resource_fetches SET superseded_at = ? WHERE superseded_at IS NOT NULL", [OLD])
    await conn.commit()

    report = await purge(env, dry_run=True)
    assert report.resource_fetches == 2  # 旧 GET 一条 + 旧 HEAD 一条
    report = await purge(env)
    assert report.resource_fetches == 2
    left = await ao.history_rows(conn, "resource_fetches")
    assert sorted((r["method"], r["outcome"], r["superseded_by"] is None) for r in left) == [
        ("GET", "redownloaded", True),
        ("HEAD", "unchanged", True),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [SourcesPurgeScope.SUPERSEDED_ONLY, SourcesPurgeScope.ALL])
async def test_chain_tail_rows_with_superseded_by_zero_are_never_purged(env: Env, scope: SourcesPurgeScope) -> None:
    """N1: 回填的链尾归档行 ``superseded_by = 0`` 是这个站这部片仅有的最新一份, 快照与下载记录都不能清 (含 scope = all)."""
    await env.record(_obs("dmm", "tail", b"page-tail"))
    await env.record(_obs("javbus", "gone", b"page-gone"), number="AAA-002")
    url = "https://s/tail.jpg"
    await env.store.record_resource_fetch(url=url, outcome="ok", sha256="t1")
    await env.store.record_resource_fetch(url="https://s/old.jpg", outcome="ok", sha256="o1")
    await env.store.record_resource_fetch(url="https://s/old.jpg", outcome="redownloaded", sha256="o2")
    conn = await env.store.connection()
    # dmm 那条当作回填链尾 (superseded_by=0); javbus 那条是普通被取代 (superseded_by 指向别的行) 作对照
    await conn.execute("UPDATE snapshots SET superseded_by = 0, superseded_at = ? WHERE site_key = 'dmm'", [OLD])
    await conn.execute("UPDATE snapshots SET superseded_by = 999, superseded_at = ? WHERE site_key = 'javbus'", [OLD])
    await conn.execute("UPDATE resource_fetches SET superseded_by = 0, superseded_at = ? WHERE url = ?", [OLD, url])
    await conn.execute(
        "UPDATE resource_fetches SET superseded_at = ? WHERE url = 'https://s/old.jpg' AND superseded_by IS NOT NULL",
        [OLD],
    )
    await conn.commit()

    report = await env.purger.purge(retention_days=183, scope=scope, dry_run=True)
    assert (report.snapshots, report.resource_fetches) == (1, 1)  # 只有 javbus 与 old.jpg 的旧行
    await env.purger.purge(retention_days=183, scope=scope)
    async with conn.execute("SELECT site_key FROM snapshots WHERE superseded_by = 0") as cur:
        assert [r[0] for r in await cur.fetchall()] == ["dmm"]
    async with conn.execute("SELECT url FROM resource_fetches WHERE superseded_by = 0") as cur:
        assert [r[0] for r in await cur.fetchall()] == [url]


@pytest.mark.asyncio
async def test_purge_itself_runs_scope_all_and_still_keeps_backfilled_tail_rows(env: Env) -> None:
    """``all`` 不再被拦: 直接真清也行; 预览与真清数一致."""
    await seed(env)
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    preview = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL, dry_run=True)
    assert preview.snapshots > 0
    report = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert report.snapshots == preview.snapshots and report.purge_id is not None


# ---------------------------------------------------------------- 第 2 轮: 建议与小问题


@pytest.mark.asyncio
async def test_restored_rows_are_exempt_from_the_next_purge_within_retention(env: Env) -> None:
    """建议 1: 还原出来的行记 ``restored_at``, 保留期内不会被同一规则立即又清走 (快照与下载记录都适用); 过了保留期才能再清."""
    await seed(env)
    await seed_resources(env)
    first = await purge(env)
    assert first.snapshots == 1 and first.resource_fetches == 2
    await env.purger.restore(first.purge_id or 0)
    conn = await env.store.connection()
    async with conn.execute("SELECT COUNT(*) FROM snapshots WHERE restored_at IS NOT NULL") as cur:
        assert (await cur.fetchone() or (0,))[0] == 1
    async with conn.execute("SELECT COUNT(*) FROM resource_fetches WHERE restored_at IS NOT NULL") as cur:
        assert (await cur.fetchone() or (0,))[0] == 2
    again = await purge(env, dry_run=True)
    assert (again.snapshots, again.resource_fetches) == (0, 0)  # 立即重清: 豁免
    assert (await purge(env)).purge_id is None
    env.clock = NOW + timedelta(days=200)  # 过了保留期
    later = await purge(env, dry_run=True)
    assert (later.snapshots, later.resource_fetches) == (1, 2)


@pytest.mark.asyncio
async def test_list_purges_and_expire_do_not_create_the_database(tmp_path: Path) -> None:
    """小问题 3: 来源库文件还不存在时 ``list_purges`` / ``expire`` 直接返回空, 不为列表建库."""
    e = Env(tmp_path)
    try:
        assert await e.purger.list_purges(trash_retention_days=30) == []
        assert (await e.purger.expire(trash_retention_days=30)).expired == 0
        assert await e.purger.list_unrecorded_packages() == []
        e.archive.mkdir()
        (e.archive / "purged-20990101T000000Z.tar.zst").write_bytes(b"x")  # 库还没建: 包算没记录的, 但不为它建库
        assert await e.purger.list_unrecorded_packages() == ["purged-20990101T000000Z.tar.zst"]
        assert not (tmp_path / SOURCES_DB_NAME).exists()
    finally:
        await e.close()


@pytest.mark.asyncio
async def test_os_errors_while_packaging_become_purge_aborted_and_delete_nothing(env: Env, monkeypatch) -> None:
    """小问题 4: 打包 / 刷盘 / 建目录 / 读哈希遇到 OSError 转成 PurgeAborted (接口 503), 不是 500, 什么也不删."""
    await seed(env)
    before = await env.dump()

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    for target, name in (
        (tarfile, "open"),
        (purge_module, "_fsync_file"),
        (purge_module, "file_sha256"),
        (Path, "mkdir"),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, boom)
            with pytest.raises(PurgeAborted):
                await purge(env)
        assert await env.dump() == before and await count(env, "purge_log") == 0 and not _packages(env), name


@pytest.mark.asyncio
async def test_restore_hash_read_error_is_package_corrupt(env: Env, monkeypatch) -> None:
    await seed(env)
    report = await purge(env)

    def boom(*_a: Any, **_k: Any) -> str:
        raise OSError("read error")

    monkeypatch.setattr(purge_module, "file_sha256", boom)
    with pytest.raises(PurgePackageCorrupt):
        await env.purger.restore(report.purge_id or 0)


@pytest.mark.asyncio
async def test_os_errors_while_writing_members_or_closing_the_package_are_purge_aborted(env: Env, monkeypatch) -> None:
    """清理审核第 3 轮建议 2: 写成员 (``addfile``) 与收尾 (``close``) 出 OSError 转成 PurgeAborted, 什么也不删."""
    await seed(env)
    before = await env.dump()

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    for name in ("addfile", "close"):
        with monkeypatch.context() as patch:
            patch.setattr(tarfile.TarFile, name, boom)
            with pytest.raises(PurgeAborted):
                await purge(env)
        assert await env.dump() == before and await count(env, "purge_log") == 0 and not _packages(env), name


@pytest.mark.asyncio
async def test_os_error_while_reading_the_package_during_restore_is_package_corrupt(env: Env, monkeypatch) -> None:
    """清理审核第 3 轮建议 2: 还原读包 (``_next_item``) 出 OSError 转成 PurgePackageCorrupt, 什么也没还原."""
    await seed(env)
    report = await purge(env)
    after_purge = await env.dump()

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("read error")

    monkeypatch.setattr(purge_module, "_next_item", boom)
    with pytest.raises(PurgePackageCorrupt):
        await env.purger.restore(report.purge_id or 0)
    assert await env.dump() == after_purge


# ---------------------------------------------------------------- 审核第 1 轮补测


@pytest.mark.asyncio
async def test_scope_all_never_purges_a_superseded_by_zero_row_even_without_superseded_at(env: Env) -> None:
    """兜底: ``superseded_by = 0`` 的行 (回填来的唯一最新一份) 即使 ``superseded_at`` 为空, 范围 ``all`` 也不清."""
    await seed(env)
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.execute("UPDATE snapshots SET superseded_by = 0, superseded_at = NULL WHERE site_key = 'javbus'")
    await conn.commit()
    report = await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert report.purge_id is not None  # dmm 的当前行 (超期未再出现) 与旧行照清, 说明 all 确实在工作
    async with conn.execute("SELECT site_key FROM snapshots WHERE superseded_by = 0") as cur:
        assert [r[0] for r in await cur.fetchall()] == ["javbus"]


@pytest.mark.asyncio
async def test_test_mode_refuses_scope_all_and_changes_nothing(env: Env) -> None:
    """测试模式开着: 范围 ``all`` 的真清抛 PurgeRefused 且什么都没动; 自动清理返回 None."""
    await seed(env)
    conn = await env.store.connection()
    await conn.execute("UPDATE snapshots SET fetched_at = ?", [OLD])
    await conn.commit()
    before = await env.dump()
    logs_before = await count(env, "purge_log")
    env.test_mode = True
    with pytest.raises(PurgeRefused):
        await env.purger.purge(retention_days=183, scope=SourcesPurgeScope.ALL)
    assert await env.purger.run_auto(enabled=True, retention_days=183, scope=SourcesPurgeScope.ALL) is None
    assert await env.dump() == before and await count(env, "purge_log") == logs_before and not env.archive.exists()


@pytest.mark.asyncio
async def test_v6_database_with_the_column_already_added_upgrades_idempotently(tmp_path: Path) -> None:
    """ALTER 之后、改版本号之前中断: 版本号还是 6 但 ``retention_days`` 列已在; 重新打开不报错, 版本号升到 7."""
    path = tmp_path / SOURCES_DB_NAME
    first = SourcesStore(path)
    await first.connection()
    await first.close()
    with sqlite3.connect(path) as raw:
        raw.execute("PRAGMA user_version = 6")
        names = [r[1] for r in raw.execute("PRAGMA table_info(purge_log)")]
    assert "retention_days" in names
    store = SourcesStore(path)
    conn = await store.connection()
    async with conn.execute("PRAGMA user_version") as cur:
        assert (await cur.fetchone() or (0,))[0] == SCHEMA_VERSION
    await store.close()
    with sqlite3.connect(path) as raw:
        names = [r[1] for r in raw.execute("PRAGMA table_info(purge_log)")]
    assert names.count("retention_days") == 1


@pytest.mark.asyncio
async def test_restore_row_copies_retention_days_from_a_new_row(env: Env) -> None:
    """新行 (带 ``retention_days``) 的还原记录把 ``retention_days`` 抄过去 (``retention_months`` 仍为空)."""
    await seed(env)
    report = await env.purger.purge(retention_days=77, scope=SourcesPurgeScope.SUPERSEDED_ONLY)
    assert report.purge_id is not None
    await env.purger.restore(report.purge_id)
    conn = await env.store.connection()
    restore_row = next(r for r in await ao.history_rows(conn, "purge_log") if r["action"] == "restore")
    assert (restore_row["retention_days"], restore_row["retention_months"]) == (77, None)


@pytest.mark.asyncio
async def test_expire_row_copies_retention_days_from_a_new_row(env: Env) -> None:
    """新行 (带 ``retention_days``) 的到期记录把 ``retention_days`` 抄过去 (``retention_months`` 仍为空)."""
    await seed(env)
    report = await env.purger.purge(retention_days=77, scope=SourcesPurgeScope.SUPERSEDED_ONLY)
    assert report.purge_id is not None
    env.clock = datetime.now(UTC) + timedelta(days=31)
    assert (await env.purger.expire(trash_retention_days=30)).expired == 1
    conn = await env.store.connection()
    expire_row = next(r for r in await ao.history_rows(conn, "purge_log") if r["action"] == "expire")
    assert (expire_row["retention_days"], expire_row["retention_months"]) == (77, None)


@pytest.mark.asyncio
async def test_old_search_page_is_released_once_a_newer_miss_exists(env: Env) -> None:
    """(fork) 搜不到的旧搜索页: 同片同站有了更新的「搜不到」且旧的过了保留期才清; 详情页和最新那次的页面不动."""
    search = replace(_page(b"old-search"), url="https://x.test/search?q=AAA-001")
    detail = replace(_page(b"old-detail"), url="https://x.test/works/detail/AAA001")
    newest = replace(_page(b"new-search"), url="https://x.test/search?q=AAA-001")
    for moment, pages in ((datetime.fromisoformat(OLD), [search, detail]), (NOW, [newest])):
        await env.store.record_observations(
            subject_kind="movie",
            subject_key="AAA-001",
            observations=[],
            attempts=[FetchAttempt("heyzo", "miss", moment, pages=pages)],
        )
    before = await count(env, "page_fetches")
    report = await purge(env)
    assert report.pages == 1 and report.page_fetches == 1
    assert await count(env, "page_fetches") == before - 1
    assert await count(env, "fetch_attempts") == 2
    # 回收包能还原; 还原回来的搜索页在保留期内不再被清
    restored = await env.purger.restore(report.purge_id or 0)
    assert restored.page_fetches == 1 and await count(env, "page_fetches") == before
    again = await purge(env)
    assert (again.page_fetches, again.pages) == (0, 0) and await count(env, "page_fetches") == before


SEARCH_URL = "https://x.test/search?q=AAA-001"


async def _miss(env: Env, days_ago: int, *pages: CapturedPage, site: str = "heyzo") -> None:
    await env.store.record_observations(
        subject_kind="movie",
        subject_key="AAA-001",
        observations=[],
        attempts=[FetchAttempt(site, "miss", NOW - timedelta(days=days_ago), pages=list(pages))],
    )


def _search(body: bytes, url: str = SEARCH_URL) -> CapturedPage:
    return replace(_page(body), url=url)


async def _bodies(env: Env) -> set[bytes]:
    shas = await env.pages.list_shas(None, 1000)
    return {await env.pages.get(sha) or b"" for sha in shas}


@pytest.mark.asyncio
async def test_miss_pages_have_their_own_retention_and_auto_purge(env: Env) -> None:
    """(fork) 只清超过 30 天且被同一网址新结果顶掉的搜索页; 其它类别 (旧版本快照、详情页、别的网址、最新一份) 都不动."""
    await env.record(_obs("dmm", "one", b"snap-old"))
    await env.record(_obs("dmm", "two", b"snap-new"))
    await env.age_superseded((NOW - timedelta(days=100)).isoformat())  # 没到 183 天, 一般清理不该动它
    detail = replace(_page(b"old-detail"), url="https://x.test/works/detail/AAA001")
    await _miss(env, 60, _search(b"replaced"), detail)
    await _miss(env, 40, _search(b"replaced-2"), _search(b"other-query", "https://x.test/search?q=AAA001"))
    await _miss(env, 20, _search(b"younger-than-30"))
    await _miss(env, 1, _search(b"latest"))
    await _miss(env, 90, _search(b"only-one"), site="hmv")
    await env.pages.put(b"orphan")  # 别的孤儿原文不归这一类
    snapshots, attempts = await count(env, "snapshots"), await count(env, "fetch_attempts")

    report = await env.purger.run_auto_miss_pages(retention_days=30)

    assert report is not None and (report.page_fetches, report.pages, report.snapshots) == (2, 2, 0)
    assert report.bytes > 0
    bodies = await _bodies(env)
    assert not {b"replaced", b"replaced-2"} & bodies
    assert {b"old-detail", b"other-query", b"younger-than-30", b"latest", b"only-one", b"orphan"} <= bodies
    assert {b"snap-old", b"snap-new"} <= bodies
    assert (await count(env, "snapshots"), await count(env, "fetch_attempts")) == (snapshots, attempts)
    check = await check_pages(env.store)
    assert check.totals()[LOST] == 0  # 尝试行的 page_shas 还列着清掉的哈希, 不算丢失

    # 每天一次; 一般清理的「每天一次」不受这次影响
    await _miss(env, 0, _search(b"latest-2"))
    assert await env.purger.run_auto_miss_pages(retention_days=30) is None
    general = await env.purger.run_auto(enabled=True, retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY)
    assert general is not None and general.snapshots == 0

    restored = await env.purger.restore(report.purge_id or 0)
    assert (restored.page_fetches, restored.pages) == (2, 2)
    again = await env.purger.purge_miss_pages(retention_days=30)
    assert again.page_fetches == 0


@pytest.mark.asyncio
async def test_janitor_cleans_miss_pages_even_with_auto_purge_off(env: Env) -> None:
    await _miss(env, 60, _search(b"replaced"))
    await _miss(env, 1, _search(b"latest"))
    hot = SimpleNamespace(
        trash=SimpleNamespace(retention_days=30),
        sources=SimpleNamespace(
            auto_purge=False,
            retention_days=183,
            purge_scope=SourcesPurgeScope.ALL,
            miss_page_retention_days=SourcesConfig().miss_page_retention_days,
        ),
    )
    janitor = TrashJanitor(None, SimpleNamespace(hot=hot), None, sources_purger=env.purger)  # pyright: ignore[reportArgumentType]
    await janitor.run_sources_once()
    conn = await env.store.connection()
    rows = await ao.history_rows(conn, "purge_log")
    assert [(r["action"], r["scope"], r["page_fetches"]) for r in rows] == [("purge", "miss_pages", 1)]
    assert await _bodies(env) == {b"latest"}


@pytest.mark.asyncio
async def test_miss_page_auto_purge_is_off_at_zero(env: Env) -> None:
    await _miss(env, 60, _search(b"replaced"))
    await _miss(env, 1, _search(b"latest"))
    assert await env.purger.run_auto_miss_pages(retention_days=0) is None
    env.test_mode = True
    assert await env.purger.run_auto_miss_pages(retention_days=30) is None
    assert await _bodies(env) == {b"replaced", b"latest"}
    env.test_mode = False
    # 0 时一般清理沿用自己的保留期 (60 天没超过 183 天); 单独设 30 天后一般清理也按 30 天
    assert (await purge(env)).page_fetches == 0
    report = await env.purger.purge(
        retention_days=183, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True, miss_page_days=30
    )
    assert report.page_fetches == 1


@pytest.mark.asyncio
async def test_body_shared_by_several_misses_is_released_once_the_last_record_goes(env: Env) -> None:
    """(fork) 按天分两轮清: 尝试行的 ``page_shas`` 还列着哈希, 不能因此永远删不掉; 保留页正文相同时要留下."""
    await _miss(env, 40, _search(b"shared"))
    await _miss(env, 29, _search(b"shared"))
    await _miss(env, 1, _search(b"changed"))
    # 另一个站: 旧页与要保留的最新页正文相同
    await _miss(env, 40, _search(b"same-as-latest"), site="hmv")
    await _miss(env, 1, _search(b"same-as-latest"), site="hmv")

    first = await env.purger.run_auto_miss_pages(retention_days=30)
    assert first is not None and (first.page_fetches, first.pages) == (2, 0)
    assert await _bodies(env) == {b"shared", b"changed", b"same-as-latest"}

    env.clock = NOW + timedelta(days=2)
    env.purger = SourcesPurger(  # 「每天一次」按 purge_log 的真实时间算, 这里直接调清理本身
        env.store,
        env.pages,
        lineage_path=env.root / "lineage.db",
        archive_dir=env.archive,
        test_mode_active=env._test_mode,
        clock=lambda: env.clock,
    )
    second = await env.purger.purge_miss_pages(retention_days=30)
    assert (second.page_fetches, second.pages) == (1, 1)
    assert await _bodies(env) == {b"changed", b"same-as-latest"}
    assert (await check_pages(env.store)).totals()[LOST] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", ["no-hash", "body-not-stored"])
async def test_newer_miss_without_a_stored_body_does_not_replace_the_old_page(env: Env, newer: str) -> None:
    await _miss(env, 60, _search(b"old"))
    await _miss(env, 1, replace(_search(b"new"), truncated=newer == "no-hash"))
    if newer == "body-not-stored":
        conn = await env.store.connection()
        await conn.execute("UPDATE page_fetches SET body_stored = 0 WHERE id = (SELECT MAX(id) FROM page_fetches)")
        await conn.commit()
    report = await env.purger.purge_miss_pages(retention_days=30)
    assert report.page_fetches == 0 and b"old" in await _bodies(env)


@pytest.mark.asyncio
async def test_test_mode_does_not_raise_an_alert_for_the_miss_page_purge(env: Env) -> None:
    await _miss(env, 60, _search(b"replaced"))
    await _miss(env, 1, _search(b"latest"))
    env.test_mode = True
    board = AlertBoard()
    failures.bind(board)
    try:
        for _ in range(failures.THRESHOLD + 1):
            assert await env.purger.run_auto_miss_pages(retention_days=30) is None
        assert not board.items()
        env.test_mode = False  # 跳过的那几次不占「每天一次」
        report = await env.purger.run_auto_miss_pages(retention_days=30)
        assert report is not None and report.page_fetches == 1
    finally:
        failures.bind(None)


@pytest.mark.asyncio
async def test_confirm_request_checks_the_miss_search_pages(env: Env) -> None:
    """(fork) 旧搜索页记录的 id 进摘要: 预览后天数改小、或又刮到新的「搜不到」, 确认时不能多删."""
    await _miss(env, 60, _search(b"a"))
    await _miss(env, 20, _search(b"b"))
    await _miss(env, 1, _search(b"c"))
    preview = await purge(env, dry_run=True, miss_page_days=30)
    assert (preview.snapshots, preview.page_fetches) == (0, 1)

    with pytest.raises(PurgeMismatch):
        await purge(env, expect=_expect(preview), miss_page_days=10)
    other = "https://x.test/search?q=AAA002"
    await _miss(env, 50, _search(b"d", other))
    await _miss(env, 0, _search(b"e", other))  # 预览之后又有新结果: 多出一条可清的
    with pytest.raises(PurgeMismatch):
        await purge(env, expect=_expect(preview), miss_page_days=30)
    assert await count(env, "purge_log") == 0 and not _packages(env)

    fresh = await purge(env, dry_run=True, miss_page_days=30)
    env.clock = NOW + timedelta(hours=1)
    report = await purge(env, expect=_expect(fresh), miss_page_days=30)
    assert report.page_fetches == 2 and await _bodies(env) == {b"b", b"c", b"e"}


@pytest.mark.asyncio
async def test_janitor_cleans_miss_pages_even_if_the_general_purge_blows_up(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _miss(env, 60, _search(b"replaced"))
    await _miss(env, 1, _search(b"latest"))

    async def boom(**_: Any) -> None:
        raise RuntimeError("cannot read purge_log")

    monkeypatch.setattr(env.purger, "run_auto", boom)
    hot = SimpleNamespace(
        trash=SimpleNamespace(retention_days=30),
        sources=SimpleNamespace(
            auto_purge=True,
            retention_days=183,
            purge_scope=SourcesPurgeScope.SUPERSEDED_ONLY,
            miss_page_retention_days=30,
        ),
    )
    janitor = TrashJanitor(None, SimpleNamespace(hot=hot), None, sources_purger=env.purger)  # pyright: ignore[reportArgumentType]
    with pytest.raises(RuntimeError):
        await janitor.run_sources_once()
    assert await _bodies(env) == {b"latest"}


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", ["ui", "api", "api:sync-script"])
async def test_purge_log_records_the_operator_and_keeps_old_rows(env: Env, operator: str) -> None:
    await seed(env)
    conn = await env.store.connection()
    await ao.append_row(conn, "purge_log", {"action": "purge"}, decided_by="user")  # 旧行
    with as_operator(operator):
        report = await purge(env)
        assert report.purge_id is not None
        await env.purger.restore(report.purge_id)
    rows = await ao.history_rows(conn, "purge_log")
    assert [r["decided_by"] for r in rows] == ["user", operator, operator]


@pytest.mark.asyncio
async def test_q166_repeated_misses_do_not_pile_up_search_pages(env: Env) -> None:
    """(Q166) 同一搜索网址反复「搜不到」: 过了保留期只剩最新一份原文."""
    for days, body in ((90, b"round-1"), (60, b"round-2"), (45, b"round-3"), (1, b"round-4")):
        await _miss(env, days, _search(body))

    await env.purger.run_auto_miss_pages(retention_days=30)

    assert await _bodies(env) == {b"round-4"}
