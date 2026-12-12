"""第一层的保留期清理: 唯一的删除路径. 可撤回: 先打回收包, 校验读回无误才从库里删.

规则 (``superseded_only``), 一行快照全部满足才清:

1. ``superseded_at`` 早于 (现在 - 保留期); 当前行 (没被取代的) 永不清. ``purge_scope = all`` 时当前行也可清
   (最后一次观测 -- 抓取或 ``snapshot_seen`` -- 早于保留期), 但下面两条照样生效.
2. 第二层 (``lineage.db``) 没在用: 当前行 (``superseded_by IS NULL``) 的 ``field_values.payload_sha256`` 与
   ``identity_site_verdicts.payload_sha256`` 引用到的哈希对应的快照不清. 用 ``file:...?mode=ro`` 普通只读连接读 (不加 immutable);
   **读不到或查询失败整次中止 (``PurgeAborted``), 不降级成只看时间**.
3. 测试模式开着 (含关了但账本里还有可撤回记录) 时不清 (``PurgeRefused``; 预览 ``blocked="test_mode"``).

一并清的: 这些快照自己的 ``snapshot_seen`` 与 ``page_fetches``; 之后不再被任何 ``page_fetches`` / ``snapshots.page_shas`` /
``snapshot_seen.page_shas`` / ``fetch_attempts.page_shas`` 引用的原文 (``raw-pages.db``). ``fetch_attempts`` 本身不清.
``purged_snapshots`` 每份被清的快照一行, ``purge_log`` 每次动作一行 (``purge`` / ``restore`` / ``expire``), 都只追加.

回收包 ``data/archive/purged-<UTC 时间>.tar.zst`` (tar 外层 zstd, Python 3.14 标准库):

- ``manifest.json``: ``{format, schema_version, created_at, cutoff, scope, counts, rows: {表: [文件...]}, pages_index}``;
- ``rows/<表>-<序号>.jsonl``: 被清的行, 一行一个对象, 含原 ``id`` 与全部列; BLOB (``snapshots.payload``) 写成 ``{"$b64": "..."}``;
- ``pages/index.jsonl`` 与 ``pages/<sha256>.zst``: 被清的原文, 压缩态原样.

顺序: 持来源库写入锁 -> 算清单 -> 写 ``.part`` 包 -> 重新打开校验 (行数、行 id、每份原文解压后哈希) -> 改名成正式包 ->
一个事务里写 ``purge_log`` / ``purged_snapshots`` 并删行 -> 删孤儿原文. 打包或校验失败什么也不删 (并删掉残留的包).
还原把包里的行按原 id 插回 (``INSERT OR IGNORE``, 冲突的跳过并报告), 原文放回, 记一行 ``restore``.
到期 (回收包超过 ``trash.retention_days``) 由维护任务真正删包, 记一行 ``expire``; ``retention_days = 0`` 不按时间到期.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import sqlite3
import tarfile
from collections.abc import Awaitable, Callable, Iterable, Sequence
from compression import zstd
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel, Field

from ..config.manager import SourcesPurgeScope
from ..lineage import append_only as ao
from .store import FETCH_ATTEMPTS, PAGE_FETCHES, PURGE_LOG, PURGED_SNAPSHOTS, SNAPSHOT_SEEN, SNAPSHOTS

if TYPE_CHECKING:
    import aiosqlite

    from .pages import RawPageStore
    from .store import SourcesStore

logger = structlog.get_logger()

PACKAGE_PREFIX = "purged-"
PACKAGE_SUFFIX = ".tar.zst"
PACKAGE_FORMAT = 1
ACTION_PURGE = "purge"
ACTION_RESTORE = "restore"
ACTION_EXPIRE = "expire"
DECIDED_USER = "user"
DECIDED_AUTO = "auto"
BLOCKED_TEST_MODE = "test_mode"

ROW_TABLES = (SNAPSHOTS, SNAPSHOT_SEEN, PAGE_FETCHES)
"""进回收包的表 (按依赖顺序: 还原时先快照, 后指向它的行)."""

_IN_CHUNK = 400
_ROWS_PER_FILE = 2000
_SAMPLE_LIMIT = 10
_SKIPPED_ID_LIMIT = 50
_AUTO_INTERVAL = timedelta(hours=24)
_AVG_MONTH_DAYS = 30.4375
_PACKAGE_NAME = re.compile(r"^purged-[0-9A-Za-z_.-]+\.tar\.zst$")


class PurgeError(RuntimeError):
    """清理 / 还原不能继续 (基类)."""


class PurgeAborted(PurgeError):
    """依赖的东西读不到或校验没过, 整次中止, 没有删任何数据 (第二层读不到、回收包没打成 / 校验失败 / 包被改过)."""


class PurgeRefused(PurgeError):
    """按规则不让做 (测试模式开着、包已还原过 / 已到期)."""


class PurgeNotFound(PurgeError):
    """没有这条清理记录."""


class PurgeSample(BaseModel):
    site_key: str
    subject_kind: str
    subject_key: str
    superseded_at: str | None = None


class PurgeReport(BaseModel):
    """预览与执行共用的结果. 预览 (``dry_run``) 时 ``purge_id`` / ``archive_path`` 为空, 没改任何数据."""

    dry_run: bool
    cutoff: str
    retention_months: int
    scope: SourcesPurgeScope
    blocked: str | None = Field(default=None, description="不能真清的原因 (``test_mode``); 预览仍给出会清多少")
    snapshots: int = 0
    seen: int = 0
    page_fetches: int = 0
    pages: int = 0
    resource_fetches: int = 0
    bytes: int = Field(default=0, description="会释放 / 已释放的字节 (快照正文 + 压缩原文)")
    kept_in_use: int = Field(default=0, description="因第二层当前行在用而保留的快照行数 (已过期但不清)")
    kept_in_use_hashes: int = 0
    samples: list[PurgeSample] = Field(default_factory=list)
    purge_id: int | None = None
    archive_path: str | None = None
    archive_bytes: int | None = None
    pages_leftover: int = Field(default=0, description="行已删但原文没删成的条数 (原文留在原文库, 回收包里也有)")


class PurgePackage(BaseModel):
    """一次清理留下的回收包及其状态."""

    id: int
    created_at: str
    status: str = Field(description="available 可还原 / restored 已还原 / expired 已到期删除 / missing 包文件不在了")
    archive_path: str | None
    archive_exists: bool
    archive_bytes: int | None = None
    expires_at: str | None = None
    restored_at: str | None = None
    decided_by: str | None = None
    cutoff: str | None = None
    scope: str | None = None
    snapshots: int = 0
    seen: int = 0
    page_fetches: int = 0
    pages: int = 0
    resource_fetches: int = 0
    bytes: int = 0


class RestoreReport(BaseModel):
    purge_id: int
    snapshots: int = 0
    seen: int = 0
    page_fetches: int = 0
    pages: int = 0
    skipped: int = Field(default=0, description="行 id 已存在而跳过的条数 (含原文已在库里的)")
    skipped_ids: dict[str, list[int]] = Field(default_factory=dict, description="跳过的行 id, 每张表最多列 50 个")


class ExpireReport(BaseModel):
    expired: int = 0
    failed: list[str] = Field(default_factory=list)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def cutoff_for(now: datetime, retention_months: int) -> datetime:
    """保留期的分界时刻: ``now`` 往前 ``retention_months`` 个月 (一个月按 30.4375 天)."""
    return now - timedelta(days=retention_months * _AVG_MONTH_DAYS)


def _chunks[T](items: Sequence[T]) -> Iterable[Sequence[T]]:
    for start in range(0, len(items), _IN_CHUNK):
        yield items[start : start + _IN_CHUNK]


def _marks(count: int) -> str:
    return ",".join("?" * count)


def _jsonify(row: dict[str, Any]) -> dict[str, Any]:
    return {k: ({"$b64": base64.b64encode(v).decode("ascii")} if isinstance(v, bytes) else v) for k, v in row.items()}


def _unjson(row: dict[str, Any]) -> dict[str, Any]:
    return {
        k: (base64.b64decode(v["$b64"]) if isinstance(v, dict) and set(v) == {"$b64"} else v) for k, v in row.items()
    }


def _line(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _shas_from_json(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _read_lineage_shas(path: Path) -> set[str]:
    """第二层当前行引用的快照哈希. 只读连接, 不加 immutable; 任何失败抛 ``PurgeAborted``."""
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=15)
    except sqlite3.Error as exc:
        raise PurgeAborted(f"读不到第二层 {path.name}, 清理已中止 (没有删任何数据): {exc}") from exc
    try:
        found: set[str] = set()
        for table in ("field_values", "identity_site_verdicts"):
            cur = conn.execute(
                f"SELECT DISTINCT payload_sha256 FROM {table} WHERE superseded_by IS NULL AND payload_sha256 IS NOT NULL"
            )
            found.update(str(r[0]) for r in cur.fetchall() if r[0])
        return found
    except sqlite3.Error as exc:
        raise PurgeAborted(f"查询第二层 {path.name} 失败, 清理已中止 (没有删任何数据): {exc}") from exc
    finally:
        conn.close()


async def _rows_by_ids(conn: aiosqlite.Connection, table: str, ids: Sequence[int]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for chunk in _chunks(ids):
        async with conn.execute(
            f"SELECT * FROM {ao._ident(table)} WHERE id IN ({_marks(len(chunk))}) ORDER BY id", list(chunk)
        ) as cur:
            names = [d[0] for d in cur.description]
            out.extend(dict(zip(names, row, strict=True)) for row in await cur.fetchall())
    return out


class _Plan:
    def __init__(self) -> None:
        self.snapshot_ids: list[int] = []
        self.seen_ids: list[int] = []
        self.page_fetch_ids: list[int] = []
        self.page_shas: list[str] = []
        self.page_bytes = 0
        self.snapshot_bytes = 0
        self.kept_in_use = 0
        self.kept_in_use_hashes = 0
        self.samples: list[PurgeSample] = []

    @property
    def total_bytes(self) -> int:
        return self.snapshot_bytes + self.page_bytes


class SourcesPurger:
    """来源库的保留期清理、还原与回收包到期. 会话级, 与 ``SourcesStore`` / ``RawPageStore`` 同寿命."""

    def __init__(
        self,
        store: SourcesStore,
        pages: RawPageStore,
        *,
        lineage_path: Path | Callable[[], Path],
        archive_dir: Path | Callable[[], Path],
        test_mode_active: Callable[[], Awaitable[bool]],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._pages = pages
        self._lineage_path = lineage_path
        self._archive_dir = archive_dir
        self._test_mode_active = test_mode_active
        self._clock = clock or (lambda: datetime.now(UTC))
        self._last_auto: datetime | None = None

    def _lineage(self) -> Path:
        source = self._lineage_path
        return source if isinstance(source, Path) else source()

    def _archive(self) -> Path:
        source = self._archive_dir
        return source if isinstance(source, Path) else source()

    # ---- 清单 ----

    async def _plan(self, conn: aiosqlite.Connection, *, cutoff: datetime, scope: SourcesPurgeScope) -> _Plan:
        referenced = await asyncio.to_thread(_read_lineage_shas, self._lineage())
        cut = _iso(cutoff)
        sql = (
            f"SELECT id, payload_sha256, site_key, subject_kind, subject_key, superseded_at, LENGTH(payload) FROM {SNAPSHOTS} "
            "WHERE (superseded_at IS NOT NULL AND superseded_at < ?)"
        )
        params: list[Any] = [cut]
        if scope is SourcesPurgeScope.ALL:
            sql += (
                " OR (superseded_at IS NULL AND MAX(fetched_at, COALESCE("
                f"(SELECT MAX(seen_at) FROM {SNAPSHOT_SEEN} WHERE snapshot_id = {SNAPSHOTS}.id), '')) < ?)"
            )
            params.append(cut)
        sql += " ORDER BY id"
        plan = _Plan()
        kept_hashes: set[str] = set()
        async with conn.execute(sql, params) as cur:
            candidates = await cur.fetchall()
        for sid, sha, site_key, kind, subject, superseded_at, size in candidates:
            if sha in referenced:
                plan.kept_in_use += 1
                kept_hashes.add(sha)
                continue
            plan.snapshot_ids.append(int(sid))
            plan.snapshot_bytes += int(size or 0)
            if len(plan.samples) < _SAMPLE_LIMIT:
                plan.samples.append(
                    PurgeSample(site_key=site_key, subject_kind=kind, subject_key=subject, superseded_at=superseded_at)
                )
        plan.kept_in_use_hashes = len(kept_hashes)
        if not plan.snapshot_ids:
            return plan
        doomed = set(plan.snapshot_ids)
        candidate_shas: set[str] = set()
        for chunk in _chunks(plan.snapshot_ids):
            async with conn.execute(
                f"SELECT id, page_shas FROM {SNAPSHOT_SEEN} WHERE snapshot_id IN ({_marks(len(chunk))})", list(chunk)
            ) as cur:
                for seen_id, shas in await cur.fetchall():
                    plan.seen_ids.append(int(seen_id))
                    candidate_shas.update(_shas_from_json(shas))
            async with conn.execute(
                f"SELECT id, page_sha256 FROM {PAGE_FETCHES} WHERE snapshot_id IN ({_marks(len(chunk))})", list(chunk)
            ) as cur:
                for pf_id, sha in await cur.fetchall():
                    plan.page_fetch_ids.append(int(pf_id))
                    if sha:
                        candidate_shas.add(sha)
            async with conn.execute(
                f"SELECT page_shas FROM {SNAPSHOTS} WHERE id IN ({_marks(len(chunk))})", list(chunk)
            ) as cur:
                for (shas,) in await cur.fetchall():
                    candidate_shas.update(_shas_from_json(shas))
        # 仍被引用的原文: 没进清单的 page_fetches / 快照 / seen / 失败尝试
        doomed_pf = set(plan.page_fetch_ids)
        doomed_seen = set(plan.seen_ids)
        still: set[str] = set()
        async with conn.execute(f"SELECT id, page_sha256 FROM {PAGE_FETCHES} WHERE page_sha256 IS NOT NULL") as cur:
            still.update(sha for pf_id, sha in await cur.fetchall() if pf_id not in doomed_pf)
        async with conn.execute(f"SELECT id, page_shas FROM {SNAPSHOTS} WHERE page_shas IS NOT NULL") as cur:
            for sid, shas in await cur.fetchall():
                if sid not in doomed:
                    still.update(_shas_from_json(shas))
        async with conn.execute(f"SELECT id, page_shas FROM {SNAPSHOT_SEEN} WHERE page_shas IS NOT NULL") as cur:
            for seen_id, shas in await cur.fetchall():
                if seen_id not in doomed_seen:
                    still.update(_shas_from_json(shas))
        async with conn.execute(f"SELECT page_shas FROM {FETCH_ATTEMPTS} WHERE page_shas IS NOT NULL") as cur:
            for (shas,) in await cur.fetchall():
                still.update(_shas_from_json(shas))
        orphans = sorted(candidate_shas - still)
        sizes = await self._pages.stored_sizes(orphans)
        plan.page_shas = [sha for sha in orphans if sha in sizes]
        plan.page_bytes = sum(sizes[sha] for sha in plan.page_shas)
        return plan

    def _report(
        self,
        plan: _Plan,
        *,
        dry_run: bool,
        cutoff: datetime,
        months: int,
        scope: SourcesPurgeScope,
        blocked: str | None,
    ) -> PurgeReport:
        return PurgeReport(
            dry_run=dry_run,
            cutoff=_iso(cutoff),
            retention_months=months,
            scope=scope,
            blocked=blocked,
            snapshots=len(plan.snapshot_ids),
            seen=len(plan.seen_ids),
            page_fetches=len(plan.page_fetch_ids),
            pages=len(plan.page_shas),
            bytes=plan.total_bytes,
            kept_in_use=plan.kept_in_use,
            kept_in_use_hashes=plan.kept_in_use_hashes,
            samples=plan.samples,
        )

    async def preview(self, *, retention_months: int, scope: SourcesPurgeScope) -> PurgeReport:
        """只读预览 (``dry_run``): 会清几行、几字节、哪些因第二层在用而保留; 不改任何数据, 不写包."""
        conn = await self._store.connection()
        now = self._clock()
        cutoff = cutoff_for(now, retention_months)
        plan = await self._plan(conn, cutoff=cutoff, scope=scope)
        blocked = BLOCKED_TEST_MODE if await self._test_mode_active() else None
        return self._report(plan, dry_run=True, cutoff=cutoff, months=retention_months, scope=scope, blocked=blocked)

    # ---- 清理 ----

    async def purge(
        self,
        *,
        retention_months: int,
        scope: SourcesPurgeScope,
        dry_run: bool = False,
        decided_by: str = DECIDED_USER,
    ) -> PurgeReport:
        if dry_run:
            return await self.preview(retention_months=retention_months, scope=scope)
        if await self._test_mode_active():
            raise PurgeRefused("测试模式开着, 不清理来源库历史")
        conn = await self._store.connection()
        async with self._store.write_lock:
            # 锁内再看一遍: 取锁期间测试模式可能刚被打开
            if await self._test_mode_active():
                raise PurgeRefused("测试模式开着, 不清理来源库历史")
            now = self._clock()
            cutoff = cutoff_for(now, retention_months)
            plan = await self._plan(conn, cutoff=cutoff, scope=scope)
            report = self._report(
                plan, dry_run=False, cutoff=cutoff, months=retention_months, scope=scope, blocked=None
            )
            if not plan.snapshot_ids:
                return report
            archive_dir = self._archive()
            archive_dir.mkdir(parents=True, exist_ok=True)
            final = self._unique_package_path(archive_dir, now)
            part = final.with_name(final.name + ".part")
            try:
                digest = await self._write_package(conn, plan, part, now=now, cutoff=cutoff, scope=scope)
                await self._verify_package(part, plan)
                part.replace(final)
            except BaseException:
                part.unlink(missing_ok=True)
                raise
            try:
                purge_id = await self._delete_rows(
                    conn,
                    plan,
                    report,
                    final,
                    digest,
                    now=now,
                    decided_by=decided_by,
                )
            except BaseException:
                final.unlink(missing_ok=True)
                raise
            report.purge_id = purge_id
            report.archive_path = final.name
            report.archive_bytes = final.stat().st_size
            try:
                await self._pages.delete(plan.page_shas)
            except Exception:
                report.pages_leftover = len(plan.page_shas)
                logger.error("sources purge: orphan pages not deleted", purge_id=purge_id, exc_info=True)
        logger.info(
            "sources purged",
            purge_id=report.purge_id,
            snapshots=report.snapshots,
            pages=report.pages,
            bytes=report.bytes,
            archive=report.archive_path,
            decided_by=decided_by,
        )
        return report

    @staticmethod
    def _unique_package_path(directory: Path, now: datetime) -> Path:
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        path = directory / f"{PACKAGE_PREFIX}{stamp}{PACKAGE_SUFFIX}"
        n = 1
        while path.exists() or path.with_name(path.name + ".part").exists():
            n += 1
            path = directory / f"{PACKAGE_PREFIX}{stamp}-{n}{PACKAGE_SUFFIX}"
        return path

    async def _write_package(
        self,
        conn: aiosqlite.Connection,
        plan: _Plan,
        part: Path,
        *,
        now: datetime,
        cutoff: datetime,
        scope: SourcesPurgeScope,
    ) -> str:
        """写包到 ``part`` 并返回整个包文件的 sha256."""
        tar = await asyncio.to_thread(tarfile.open, part, "w:zst")
        try:
            members: dict[str, list[str]] = {}

            def add(name: str, data: bytes) -> None:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mtime = int(now.timestamp())
                tar.addfile(info, io.BytesIO(data))

            for table, ids in (
                (SNAPSHOTS, plan.snapshot_ids),
                (SNAPSHOT_SEEN, plan.seen_ids),
                (PAGE_FETCHES, plan.page_fetch_ids),
            ):
                files: list[str] = []
                for index, block in enumerate(range(0, len(ids), _ROWS_PER_FILE), start=1):
                    rows = await _rows_by_ids(conn, table, ids[block : block + _ROWS_PER_FILE])
                    name = f"rows/{table}-{index:04d}.jsonl"
                    data = b"".join(_line(_jsonify(r)) for r in rows)
                    await asyncio.to_thread(add, name, data)
                    files.append(name)
                members[table] = files
            index_lines: list[bytes] = []
            for chunk in _chunks(plan.page_shas):
                stored = await self._pages.stored_rows(list(chunk))
                for row in stored:
                    await asyncio.to_thread(add, f"pages/{row['sha256']}.zst", row["body_zst"])
                    index_lines.append(_line({k: row[k] for k in ("sha256", "size", "content_type", "first_seen_at")}))
            await asyncio.to_thread(add, "pages/index.jsonl", b"".join(index_lines))
            manifest = {
                "format": PACKAGE_FORMAT,
                "created_at": _iso(now),
                "cutoff": _iso(cutoff),
                "scope": str(scope),
                "counts": {
                    SNAPSHOTS: len(plan.snapshot_ids),
                    SNAPSHOT_SEEN: len(plan.seen_ids),
                    PAGE_FETCHES: len(plan.page_fetch_ids),
                    "pages": len(index_lines),
                },
                "rows": members,
                "pages_index": "pages/index.jsonl",
            }
            await asyncio.to_thread(
                add, "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")
            )
        finally:
            await asyncio.to_thread(tar.close)
        return await asyncio.to_thread(_file_sha256, part)

    async def _verify_package(self, path: Path, plan: _Plan) -> None:
        """重新打开包, 核对行数、行 id 与每份原文的哈希; 与清单不一致就抛 ``PurgeAborted``."""
        try:
            contents = await asyncio.to_thread(_read_package, path)
        except Exception as exc:
            raise PurgeAborted(f"回收包读回失败, 没有删任何数据: {exc}") from exc
        expected = {
            SNAPSHOTS: sorted(plan.snapshot_ids),
            SNAPSHOT_SEEN: sorted(plan.seen_ids),
            PAGE_FETCHES: sorted(plan.page_fetch_ids),
        }
        for table, ids in expected.items():
            if sorted(int(r["id"]) for r in contents.rows[table]) != ids:
                raise PurgeAborted(f"回收包校验失败 ({table} 的行与清单不一致), 没有删任何数据")
        if sorted(contents.pages) != sorted(plan.page_shas):
            raise PurgeAborted("回收包校验失败 (原文与清单不一致), 没有删任何数据")

    async def _delete_rows(
        self,
        conn: aiosqlite.Connection,
        plan: _Plan,
        report: PurgeReport,
        package: Path,
        digest: str,
        *,
        now: datetime,
        decided_by: str,
    ) -> int:
        try:
            purge_id = await ao.append_row(
                conn,
                PURGE_LOG,
                {
                    "action": ACTION_PURGE,
                    "ref_id": None,
                    "cutoff": report.cutoff,
                    "retention_months": report.retention_months,
                    "scope": str(report.scope),
                    "snapshots": report.snapshots,
                    "seen": report.seen,
                    "page_fetches": report.page_fetches,
                    "pages": report.pages,
                    "resource_fetches": 0,
                    "bytes": report.bytes,
                    "skipped": 0,
                    "archive_path": package.name,
                    "archive_sha256": digest,
                },
                source="purge",
                decided_by=decided_by,
                commit=False,
            )
            stamp = _iso(now)
            for chunk in _chunks(plan.snapshot_ids):
                async with conn.execute(
                    f"SELECT payload_sha256, site_key, subject_kind, subject_key, detail_url, fetched_at FROM {SNAPSHOTS} "
                    f"WHERE id IN ({_marks(len(chunk))})",
                    list(chunk),
                ) as cur:
                    rows = await cur.fetchall()
                for sha, site_key, kind, subject, detail_url, fetched_at in rows:
                    await ao.append_row(
                        conn,
                        PURGED_SNAPSHOTS,
                        {
                            "payload_sha256": sha,
                            "site_key": site_key,
                            "subject_kind": kind,
                            "subject_key": subject,
                            "detail_url": detail_url,
                            "fetched_at": fetched_at,
                            "purged_at": stamp,
                            "purge_id": purge_id,
                        },
                        source="purge",
                        decided_by=decided_by,
                        commit=False,
                    )
            for table, ids in (
                (PAGE_FETCHES, plan.page_fetch_ids),
                (SNAPSHOT_SEEN, plan.seen_ids),
                (SNAPSHOTS, plan.snapshot_ids),
            ):
                for chunk in _chunks(ids):
                    await conn.execute(f"DELETE FROM {table} WHERE id IN ({_marks(len(chunk))})", list(chunk))
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        return purge_id

    # ---- 回收包列表 / 还原 / 到期 ----

    async def list_purges(self, *, trash_retention_days: int) -> list[PurgePackage]:
        conn = await self._store.connection()
        rows = await ao.history_rows(conn, PURGE_LOG)
        follow: dict[int, dict[str, dict[str, Any]]] = {}
        for row in rows:
            if row["action"] in (ACTION_RESTORE, ACTION_EXPIRE) and row["ref_id"] is not None:
                follow.setdefault(int(row["ref_id"]), {})[row["action"]] = row
        out: list[PurgePackage] = []
        archive_dir = self._archive()
        for row in rows:
            if row["action"] != ACTION_PURGE:
                continue
            after = follow.get(int(row["id"]), {})
            path = archive_dir / row["archive_path"] if row["archive_path"] else None
            exists = bool(path and path.is_file())
            if ACTION_EXPIRE in after:
                status = "expired"
            elif ACTION_RESTORE in after:
                status = "restored"
            elif not exists:
                status = "missing"
            else:
                status = "available"
            expires_at = None
            if trash_retention_days > 0 and status in ("available", "restored"):
                created = datetime.fromisoformat(row["created_at"])
                expires_at = _iso(created + timedelta(days=trash_retention_days))
            out.append(
                PurgePackage(
                    id=int(row["id"]),
                    created_at=row["created_at"],
                    status=status,
                    archive_path=row["archive_path"],
                    archive_exists=exists,
                    archive_bytes=path.stat().st_size if exists and path else None,
                    expires_at=expires_at,
                    restored_at=after[ACTION_RESTORE]["created_at"] if ACTION_RESTORE in after else None,
                    decided_by=row["decided_by"],
                    cutoff=row["cutoff"],
                    scope=row["scope"],
                    snapshots=row["snapshots"],
                    seen=row["seen"],
                    page_fetches=row["page_fetches"],
                    pages=row["pages"],
                    resource_fetches=row["resource_fetches"],
                    bytes=row["bytes"],
                )
            )
        out.sort(key=lambda p: p.id, reverse=True)
        return out

    async def restore(self, purge_id: int, *, decided_by: str = DECIDED_USER) -> RestoreReport:
        conn = await self._store.connection()
        async with self._store.write_lock:
            rows = await ao.history_rows(conn, PURGE_LOG)
            entry = next((r for r in rows if r["id"] == purge_id and r["action"] == ACTION_PURGE), None)
            if entry is None:
                raise PurgeNotFound(f"没有这条清理记录: {purge_id}")
            for row in rows:
                if row["ref_id"] == purge_id and row["action"] == ACTION_EXPIRE:
                    raise PurgeRefused("这个回收包已到期删除, 不能还原")
                if row["ref_id"] == purge_id and row["action"] == ACTION_RESTORE:
                    raise PurgeRefused("这个回收包已经还原过")
            name = entry["archive_path"]
            if not name or not _PACKAGE_NAME.match(name):
                raise PurgeAborted("清理记录里的回收包路径不合法")
            package = self._archive() / name
            if not package.is_file():
                raise PurgeAborted(f"回收包不在了: {name}")
            digest = await asyncio.to_thread(_file_sha256, package)
            if entry["archive_sha256"] and digest != entry["archive_sha256"]:
                raise PurgeAborted("回收包与清理时记下的哈希不一致 (被改过或损坏), 没有还原任何东西")
            try:
                contents = await asyncio.to_thread(_read_package, package)
            except Exception as exc:
                raise PurgeAborted(f"回收包读不出来, 没有还原任何东西: {exc}") from exc
            report = RestoreReport(purge_id=purge_id)
            page_rows = [
                {**meta, "body_zst": contents.pages[meta["sha256"]]}
                for meta in contents.page_index
                if meta["sha256"] in contents.pages
            ]
            inserted_pages, skipped_pages = await self._pages.restore_rows(page_rows)
            report.pages = inserted_pages
            report.skipped += skipped_pages
            try:
                for table in ROW_TABLES:
                    restored, skipped_ids = await self._insert_rows(conn, table, contents.rows[table])
                    setattr(report, table if table != SNAPSHOT_SEEN else "seen", restored)
                    report.skipped += len(skipped_ids)
                    if skipped_ids:
                        report.skipped_ids[table] = skipped_ids[:_SKIPPED_ID_LIMIT]
                await ao.append_row(
                    conn,
                    PURGE_LOG,
                    {
                        "action": ACTION_RESTORE,
                        "ref_id": purge_id,
                        "cutoff": entry["cutoff"],
                        "retention_months": entry["retention_months"],
                        "scope": entry["scope"],
                        "snapshots": report.snapshots,
                        "seen": report.seen,
                        "page_fetches": report.page_fetches,
                        "pages": report.pages,
                        "resource_fetches": 0,
                        "bytes": 0,
                        "skipped": report.skipped,
                        "archive_path": name,
                        "archive_sha256": digest,
                    },
                    source="purge",
                    decided_by=decided_by,
                    note=("冲突跳过: " + json.dumps(report.skipped_ids, ensure_ascii=False))
                    if report.skipped
                    else None,
                    commit=False,
                )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        logger.info(
            "sources purge restored",
            purge_id=purge_id,
            snapshots=report.snapshots,
            pages=report.pages,
            skipped=report.skipped,
        )
        return report

    @staticmethod
    async def _insert_rows(
        conn: aiosqlite.Connection, table: str, rows: Sequence[dict[str, Any]]
    ) -> tuple[int, list[int]]:
        async with conn.execute(f"PRAGMA table_info({ao._ident(table)})") as cur:
            known = {r[1] for r in await cur.fetchall()}
        inserted = 0
        skipped: list[int] = []
        for raw in rows:
            row = {k: v for k, v in _unjson(raw).items() if k in known}
            columns = [ao._ident(c) for c in row]
            cur = await conn.execute(
                f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) VALUES ({_marks(len(columns))})",
                [row[c] for c in columns],
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped.append(int(raw["id"]))
        return inserted, skipped

    async def expire(self, *, trash_retention_days: int) -> ExpireReport:
        """回收包超过 ``trash.retention_days`` 就删掉包文件并记 ``expire`` 行; 0 不按时间到期; 测试模式开着时不动."""
        report = ExpireReport()
        if trash_retention_days <= 0 or await self._test_mode_active():
            return report
        conn = await self._store.connection()
        now = self._clock()
        async with self._store.write_lock:
            rows = await ao.history_rows(conn, PURGE_LOG)
            done = {int(r["ref_id"]) for r in rows if r["action"] == ACTION_EXPIRE and r["ref_id"] is not None}
            for row in rows:
                if row["action"] != ACTION_PURGE or row["id"] in done:
                    continue
                if datetime.fromisoformat(row["created_at"]) + timedelta(days=trash_retention_days) > now:
                    continue
                name = row["archive_path"]
                try:
                    if name and _PACKAGE_NAME.match(name):
                        (self._archive() / name).unlink(missing_ok=True)
                    await ao.append_row(
                        conn,
                        PURGE_LOG,
                        {
                            "action": ACTION_EXPIRE,
                            "ref_id": int(row["id"]),
                            "cutoff": row["cutoff"],
                            "retention_months": row["retention_months"],
                            "scope": row["scope"],
                            "snapshots": row["snapshots"],
                            "seen": row["seen"],
                            "page_fetches": row["page_fetches"],
                            "pages": row["pages"],
                            "resource_fetches": row["resource_fetches"],
                            "bytes": row["bytes"],
                            "skipped": 0,
                            "archive_path": name,
                            "archive_sha256": row["archive_sha256"],
                        },
                        source="purge",
                        decided_by=DECIDED_AUTO,
                        note=f"回收包超过 {trash_retention_days} 天, 已删除",
                    )
                    report.expired += 1
                except Exception as exc:
                    report.failed.append(f"{name}: {exc}")
                    logger.warning("sources purge package expire failed", package=name, exc_info=True)
        if report.expired:
            logger.info("sources purge packages expired", expired=report.expired)
        return report

    async def run_auto(self, *, enabled: bool, retention_months: int, scope: SourcesPurgeScope) -> PurgeReport | None:
        """自动清理: 开着才跑, 每天最多一次 (进程内记最近一次尝试, 并看 ``purge_log`` 里最近一次自动清理的时间). 失败只记日志."""
        if not enabled:
            return None
        now = self._clock()
        if self._last_auto is not None and now - self._last_auto < _AUTO_INTERVAL:
            return None
        conn = await self._store.connection()
        rows = await ao.history_rows(conn, PURGE_LOG, {"action": ACTION_PURGE, "decided_by": DECIDED_AUTO})
        if rows and now - datetime.fromisoformat(rows[-1]["created_at"]) < _AUTO_INTERVAL:
            self._last_auto = datetime.fromisoformat(rows[-1]["created_at"])
            return None
        self._last_auto = now
        try:
            return await self.purge(retention_months=retention_months, scope=scope, decided_by=DECIDED_AUTO)
        except PurgeError as exc:
            logger.warning("sources auto purge skipped", reason=str(exc))
        except Exception:
            logger.error("sources auto purge failed", exc_info=True)
        return None


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


class _PackageContents:
    def __init__(self) -> None:
        self.manifest: dict[str, Any] = {}
        self.rows: dict[str, list[dict[str, Any]]] = {t: [] for t in ROW_TABLES}
        self.pages: dict[str, bytes] = {}
        self.page_index: list[dict[str, Any]] = []


def _read_package(path: Path) -> _PackageContents:
    """读回整个包 (同时校验: 每份原文解压后的哈希等于文件名, manifest 里的计数等于实际读到的). 同步, 放进线程里调."""
    out = _PackageContents()
    with tarfile.open(path, "r:zst") as tar:
        for member in tar:
            if not member.isfile():
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            data = handle.read()
            name = member.name
            if name == "manifest.json":
                out.manifest = json.loads(data.decode("utf-8"))
            elif name == "pages/index.jsonl":
                out.page_index = [json.loads(line) for line in data.decode("utf-8").splitlines() if line]
            elif name.startswith("pages/") and name.endswith(".zst"):
                sha = name[len("pages/") : -len(".zst")]
                if hashlib.sha256(zstd.decompress(data)).hexdigest() != sha:
                    raise ValueError(f"原文 {sha} 解压后哈希对不上")
                out.pages[sha] = data
            elif name.startswith("rows/") and name.endswith(".jsonl"):
                table = name[len("rows/") :].rsplit("-", 1)[0]
                if table in out.rows:
                    out.rows[table].extend(json.loads(line) for line in data.decode("utf-8").splitlines() if line)
    if not out.manifest:
        raise ValueError("包里没有 manifest.json")
    counts = out.manifest.get("counts", {})
    for table in ROW_TABLES:
        if counts.get(table) != len(out.rows[table]):
            raise ValueError(f"{table} 行数与 manifest 不符")
    if counts.get("pages") != len(out.pages) or counts.get("pages") != len(out.page_index):
        raise ValueError("原文条数与 manifest 不符")
    return out
