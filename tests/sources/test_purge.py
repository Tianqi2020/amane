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
import sqlite3
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from amane.aggregate.models import FetchAttempt, SiteObservation
from amane.config.manager import SourcesPurgeScope
from amane.crawlers.http import CapturedPage
from amane.lineage import append_only as ao
from amane.lineage.store import VALUES, VERDICTS, LineageStore
from amane.sources import RAW_PAGES_DB_NAME, SOURCES_DB_NAME, RawPageStore, SourcesStore
from amane.sources.purge import (
    PurgeAborted,
    PurgeNotFound,
    PurgeRefused,
    SourcesPurger,
    cutoff_for,
)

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
                out[table] = [tuple(r) for r in await cur.fetchall()]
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
    """dmm: v1 (被 v2 取代, 有自己的 seen 与原文) + v2 (当前, 与 v1 共用一份原文); javbus: 只有当前行."""
    await env.record(_obs("dmm", "v1", b"page-shared"))
    await env.record(_obs("dmm", "v1", b"page-v1-again"))  # v1 的 seen 行, 带另一份原文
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
    return await env.purger.purge(retention_months=6, scope=SourcesPurgeScope.SUPERSEDED_ONLY, **kw)


# ---------------------------------------------------------------- 规则


@pytest.mark.asyncio
async def test_purges_only_expired_superseded_and_never_current_rows(env: Env) -> None:
    await seed(env)
    report = await purge(env)
    assert (report.snapshots, report.seen, report.page_fetches) == (1, 1, 2)
    conn = await env.store.connection()
    rows = await ao.history_rows(conn, "snapshots")
    assert sorted(r["site_key"] for r in rows) == ["dmm", "javbus"]  # v1 没了, 两个当前行都在
    assert all(r["superseded_by"] is None for r in rows)


@pytest.mark.asyncio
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
    report = await env.purger.purge(retention_months=6, scope=SourcesPurgeScope.ALL)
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
    report = await env.purger.purge(retention_months=6, scope=SourcesPurgeScope.ALL)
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
        attempts=[FetchAttempt("heyzo", "miss", NOW, pages=[_page(b"page-v1-again")])],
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
    assert (log["action"], log["decided_by"], log["scope"], log["retention_months"]) == (
        "purge",
        "auto",
        "superseded_only",
        6,
    )
    assert (log["snapshots"], log["seen"], log["page_fetches"], log["pages"]) == (1, 1, 2, 1)
    assert log["bytes"] == report.bytes > 0
    assert log["archive_path"] == report.archive_path and log["archive_path"].startswith("purged-")
    assert log["archive_sha256"] and log["cutoff"] == cutoff_for(NOW, 6).isoformat(timespec="seconds")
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
        2,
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
    env.clock = NOW + timedelta(days=400)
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
    assert (preview.snapshots, preview.seen, preview.page_fetches, preview.pages) == (1, 1, 2, 1)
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
    assert restored.snapshots == 1 and restored.seen == 0 and restored.page_fetches == 2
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
    with pytest.raises(PurgeAborted):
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
        ("purge", None, "user"),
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
    with pytest.raises(PurgeAborted):
        await env.purger.restore(report.purge_id or 0)


@pytest.mark.asyncio
async def test_auto_purge_runs_at_most_once_a_day_and_only_when_enabled(env: Env) -> None:
    await seed(env)
    kw = {"retention_months": 6, "scope": SourcesPurgeScope.SUPERSEDED_ONLY}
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
async def test_auto_purge_swallows_refusals(env: Env) -> None:
    await seed(env)
    env.test_mode = True
    assert await env.purger.run_auto(enabled=True, retention_months=6, scope=SourcesPurgeScope.SUPERSEDED_ONLY) is None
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
async def test_retention_months_setting_moves_the_cutoff(env: Env) -> None:
    await seed(env)
    eight_months_ago = (NOW - timedelta(days=245)).isoformat(timespec="seconds")
    await env.age_superseded(eight_months_ago)
    longer = await env.purger.purge(retention_months=12, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
    shorter = await env.purger.purge(retention_months=6, scope=SourcesPurgeScope.SUPERSEDED_ONLY, dry_run=True)
    assert (longer.snapshots, shorter.snapshots) == (0, 1)
    assert cutoff_for(NOW, 12) < cutoff_for(NOW, 6)


@pytest.mark.asyncio
async def test_janitor_expires_packages_and_runs_auto_purge_from_settings(env: Env) -> None:
    from types import SimpleNamespace

    from amane.app.trash_janitor import TrashJanitor

    await seed(env)
    hot = SimpleNamespace(
        trash=SimpleNamespace(retention_days=30),
        sources=SimpleNamespace(auto_purge=False, retention_months=6, purge_scope=SourcesPurgeScope.SUPERSEDED_ONLY),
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
