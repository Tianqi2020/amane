"""第一层来源库 (站点观测): 独立 SQLite (``sources.db``), 只追加, 不经 Alembic, 数据管理页归「受保护」.

只记「站点给了什么」, 不记项目怎么处理 (后者在第二层 ``lineage.db``, 用 ``payload_sha256 + site_key`` 引用这里).
表都用 ``lineage.append_only`` 建 (公共列: ``id`` / ``created_at`` / ``superseded_at`` / ``superseded_by`` / ``code_version`` /
``source`` / ``decided_by`` / ``note``):

- ``snapshots``: 站点快照观测. 逻辑键 ``(subject_kind, subject_key, site_key, detail_url)`` (``detail_url`` 为空按空串), 同键新内容追加并取代旧行;
  同一番号的兄弟条目 (同站、不同详情页) 因此不会互相取代. 键里的 ``detail_url`` 是 ``normalize_detail_url`` 规范化之后的网址
  (只删 ``i3_*`` / ``utm_*`` / ``dmmref`` / ``fbclid`` / ``gclid`` 等跟踪参数与 ``#fragment``, 协议与主机转小写, 其余字节与参数顺序原样保留),
  实时写入与回填共用; **原始网址在 ``page_fetches.url``** (快照正文的 ``source_url`` 是引擎规范化之后的网址, 旧 NFO ``local_nfo`` 例外:
  它没有页面, ``source_url`` 是原网址, 不规范化). ``payload`` 是 zstd 压缩的规范 JSON (去掉顶层 ``_`` 标记键, 与 ``payload_sha256`` 同口径).
- ``snapshot_seen``: 内容没变 (同键哈希与当前行相同) 时只追加一行「某时刻站点仍是这个值」.
- ``page_fetches``: 详情阶段截到的每个页面应答 (网址、状态码、类型...); 原文按 ``page_sha256`` 放在 ``raw-pages.db``.
- ``fetch_attempts``: 真请求没产出可用快照 (没找到 / 空结果 / 与线索对不上 / 出错): 只记尝试, **不顶替**已有快照.

写入顺序: 第一层 -> 第二层 -> 主库. ``record_observations`` 一部片的全部观测在一个事务里写完; 写失败只记 error, 不抛 (不挡刮削).
表结构版本用 ``PRAGMA user_version`` 自管; 会话级单连接, 首次用到才建文件.
- ``purge_log`` / ``purged_snapshots``: 保留期清理的记录 (清理本身见 ``sources.purge``, 是唯一的删除路径).
- ``resource_fetches``: 图片 / 预告逐个网址的外部观测 (下载结果、被拒的原因、HEAD 核对). 逻辑键 ``(url, method)``: 同网址同方法的新观测追加并取代旧行,
  每个网址最新的一条 GET 和最新的一条 HEAD 各是一条当前行 (保留期清理永不清); HEAD 只是核对, 不顶替带内容哈希的 GET 行. ``method`` 是 ``GET`` / ``HEAD``; 视频只记地址、大小、类型、哈希, 不存文件. 裁切派生
  (``derived:``) 不是外部观测, 不记. 由 ``ResourceStore`` 在下载 / 取回原图 / HEAD 核对处写入 (``sources.resource_context``), 失败只记 error.

表结构版本 (``PRAGMA user_version``): 1 = B1 初版; 2 = 快照逻辑键加入 ``detail_url`` (旧行的空 ``detail_url`` 改成空串, 重建键索引),
并新增清理记录两张表; 3 = ``detail_url`` 按规范化规则重算 (同键出现多条当前行时, 抓取时间最晚的留作当前行, 其余被它取代);
4 = 新增 ``resource_fetches`` 表 (``_create_tables`` 用 ``IF NOT EXISTS`` 建, 旧库打开时补上, 旧行不动);
5 = ``resource_fetches`` 的逻辑键由 ``(url)`` 改成 ``(url, method)``, 按新键重算取代链 (``_migrate_4_to_5``). 单独升一版而不改 v4:
版本号一旦在任何库上写过就不能再改含义, 升版本让已跑过 v4 的库也会补算.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from compression import zstd
from datetime import UTC, datetime
from itertools import pairwise
from typing import TYPE_CHECKING, Any

import aiosqlite
import structlog

from ..db import raw_archive
from ..lineage import append_only as ao
from ..net.urls import normalize_detail_url
from .safeopen import DatabaseUnavailable, OpenBackoff, open_guarded

if TYPE_CHECKING:
    from pathlib import Path

    from ..aggregate.models import FetchAttempt, SiteObservation
    from ..crawlers.http import CapturedPage
    from .pages import RawPageStore

logger = structlog.get_logger()

SOURCES_DB_NAME = "sources.db"
SCHEMA_VERSION = 5

_SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")
_SOURCES_FILES = frozenset(SOURCES_DB_NAME + suffix for suffix in _SQLITE_SUFFIXES)

SNAPSHOTS = "snapshots"
SNAPSHOT_SEEN = "snapshot_seen"
PAGE_FETCHES = "page_fetches"
FETCH_ATTEMPTS = "fetch_attempts"
PURGE_LOG = "purge_log"
PURGED_SNAPSHOTS = "purged_snapshots"
RESOURCE_FETCHES = "resource_fetches"
_KNOWN_TABLES = frozenset(
    {SNAPSHOTS, SNAPSHOT_SEEN, PAGE_FETCHES, FETCH_ATTEMPTS, PURGE_LOG, PURGED_SNAPSHOTS, RESOURCE_FETCHES}
)

TIME_BASIS_OBSERVED = "observed"
TIME_BASIS_TASK = "task"
TIME_BASIS_IMPORT_INFERRED = "import_inferred"
TIME_BASIS_ARCHIVE = "archive"

_SNAPSHOT_COLUMNS = (
    "subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, metadata_id INTEGER, actor_id INTEGER, "
    "site_key TEXT NOT NULL, payload_sha256 TEXT NOT NULL, payload BLOB NOT NULL, detail_url TEXT, "
    "fetched_at TEXT NOT NULL, time_basis TEXT NOT NULL DEFAULT 'observed', task_id INTEGER, page_shas TEXT, "
    "duration_ms INTEGER, http_status INTEGER"
)
_SEEN_COLUMNS = "snapshot_id INTEGER NOT NULL, seen_at TEXT NOT NULL, task_id INTEGER, page_shas TEXT"
_PAGE_COLUMNS = (
    "snapshot_id INTEGER, seen_id INTEGER, attempt_id INTEGER, method TEXT, url TEXT, final_url TEXT, "
    "http_status INTEGER, content_type TEXT, fetched_at TEXT NOT NULL, rendered INTEGER NOT NULL DEFAULT 0, "
    "truncated INTEGER NOT NULL DEFAULT 0, page_sha256 TEXT"
)
_ATTEMPT_COLUMNS = (
    "subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, metadata_id INTEGER, actor_id INTEGER, "
    "site_key TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT, http_status INTEGER, fetched_at TEXT NOT NULL, "
    "task_id INTEGER, page_shas TEXT, duration_ms INTEGER"
)
_PURGE_LOG_COLUMNS = (
    "action TEXT NOT NULL, ref_id INTEGER, cutoff TEXT, retention_months INTEGER, scope TEXT, "
    "snapshots INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0, page_fetches INTEGER NOT NULL DEFAULT 0, "
    "pages INTEGER NOT NULL DEFAULT 0, resource_fetches INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0, "
    "skipped INTEGER NOT NULL DEFAULT 0, archive_path TEXT, archive_sha256 TEXT"
)
_PURGED_COLUMNS = (
    "payload_sha256 TEXT NOT NULL, site_key TEXT NOT NULL, subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, "
    "detail_url TEXT, fetched_at TEXT, purged_at TEXT NOT NULL, purge_id INTEGER NOT NULL"
)


_RESOURCE_COLUMNS = (
    "url TEXT NOT NULL, site_key TEXT, kind TEXT, method TEXT NOT NULL DEFAULT 'GET', "
    "subject_kind TEXT, subject_key TEXT, metadata_id INTEGER, actor_id INTEGER, "
    "fetched_at TEXT NOT NULL, time_basis TEXT NOT NULL DEFAULT 'observed', task_id INTEGER, "
    "http_status INTEGER, content_type TEXT, size INTEGER, sha256 TEXT, outcome TEXT NOT NULL, "
    "prior_sha256 TEXT, detail TEXT"
)


def is_sources_file(name: str) -> bool:
    """文件名是否属于来源库 (含 WAL / SHM / journal 旁路文件)."""
    return name.lower() in _SOURCES_FILES


def is_empty_snapshot(payload: Mapping[str, Any]) -> bool:
    """除番号外没有任何字段 (全是空值): 站点其实没给东西, 不当快照."""
    return not any(value for key, value in payload.items() if key != "number" and not str(key).startswith("_"))


def _iso(moment: datetime) -> str:
    return (
        moment.astimezone(UTC).isoformat(timespec="seconds") if moment.tzinfo else moment.isoformat(timespec="seconds")
    )


def encode_payload(payload: Mapping[str, Any]) -> tuple[str, bytes]:
    stripped = raw_archive.strip_marks(payload)
    return raw_archive.payload_sha256(stripped), zstd.compress(raw_archive.canonical_bytes(stripped))


def decode_payload(blob: bytes) -> dict[str, Any]:
    """还原 ``snapshots.payload`` (zstd 压缩的规范 JSON)."""
    return json.loads(zstd.decompress(bytes(blob)).decode("utf-8"))


def _json_list(values: Sequence[str]) -> str | None:
    return json.dumps(list(values)) if values else None


def _last_status(pages: Sequence[CapturedPage]) -> int | None:
    return next((p.http_status for p in reversed(pages) if p.http_status is not None), None)


class SourcesStore:
    """会话级: 单连接经 aiosqlite 内部串行化; 首次用到才建文件."""

    def __init__(self, db_path: Path | str, pages: RawPageStore | None = None) -> None:
        self._db_path = str(db_path)
        self._pages = pages
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._backoff = OpenBackoff(SOURCES_DB_NAME)

    @property
    def path(self) -> str:
        return self._db_path

    @property
    def write_lock(self) -> asyncio.Lock:
        """写入锁: ``record_observations`` 与保留期清理 / 还原 / 回填各自持它完成一整次写, 互不交错 (不可重入, 取锁前先 ``connection()``)."""
        return self._lock

    async def connection(self) -> aiosqlite.Connection:
        if self._conn is None:
            async with self._lock:
                if self._conn is None:
                    self._backoff.check()
                    try:
                        self._conn = await self._open()
                    except Exception as exc:
                        raise self._backoff.fail(exc) from exc
        return self._conn

    async def _open(self) -> aiosqlite.Connection:
        conn = await open_guarded(self._db_path, SOURCES_DB_NAME, _KNOWN_TABLES)
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            async with conn.execute("PRAGMA user_version") as cur:
                row = await cur.fetchone()
            version = int(row[0]) if row else 0
            if version > SCHEMA_VERSION:
                raise RuntimeError(f"{SOURCES_DB_NAME} 的表结构版本 {version} 比本程序认识的新")
            await self._create_tables(conn)
            if 0 < version < 2:
                await self._migrate_1_to_2(conn)
            if 0 < version < 3:
                await self._migrate_2_to_3(conn)
            if 0 < version < 5:
                await self._migrate_4_to_5(conn)
            if version < SCHEMA_VERSION:
                await conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                await conn.commit()
        except BaseException:
            await conn.close()
            raise
        return conn

    @staticmethod
    async def _create_tables(conn: aiosqlite.Connection) -> None:
        await ao.ensure_table(
            conn,
            SNAPSHOTS,
            _SNAPSHOT_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOTS}_key2 ON {SNAPSHOTS}(subject_kind, subject_key, site_key, detail_url)",
                f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOTS}_payload ON {SNAPSHOTS}(payload_sha256)",
                f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOTS}_metadata ON {SNAPSHOTS}(metadata_id)",
            ),
        )
        await ao.ensure_table(
            conn,
            SNAPSHOT_SEEN,
            _SEEN_COLUMNS,
            indexes=(f"CREATE INDEX IF NOT EXISTS ix_{SNAPSHOT_SEEN}_snapshot ON {SNAPSHOT_SEEN}(snapshot_id)",),
        )
        await ao.ensure_table(
            conn,
            PAGE_FETCHES,
            _PAGE_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{PAGE_FETCHES}_snapshot ON {PAGE_FETCHES}(snapshot_id)",
                f"CREATE INDEX IF NOT EXISTS ix_{PAGE_FETCHES}_page ON {PAGE_FETCHES}(page_sha256)",
            ),
        )
        await ao.ensure_table(
            conn,
            FETCH_ATTEMPTS,
            _ATTEMPT_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{FETCH_ATTEMPTS}_key ON {FETCH_ATTEMPTS}(subject_kind, subject_key, site_key)",
            ),
        )
        await ao.ensure_table(
            conn,
            PURGE_LOG,
            _PURGE_LOG_COLUMNS,
            indexes=(f"CREATE INDEX IF NOT EXISTS ix_{PURGE_LOG}_ref ON {PURGE_LOG}(ref_id)",),
        )
        await ao.ensure_table(
            conn,
            PURGED_SNAPSHOTS,
            _PURGED_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{PURGED_SNAPSHOTS}_sha ON {PURGED_SNAPSHOTS}(payload_sha256)",
                f"CREATE INDEX IF NOT EXISTS ix_{PURGED_SNAPSHOTS}_purge ON {PURGED_SNAPSHOTS}(purge_id)",
            ),
        )

        await ao.ensure_table(
            conn,
            RESOURCE_FETCHES,
            _RESOURCE_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{RESOURCE_FETCHES}_url ON {RESOURCE_FETCHES}(url)",
                f"CREATE INDEX IF NOT EXISTS ix_{RESOURCE_FETCHES}_subject ON {RESOURCE_FETCHES}(subject_kind, subject_key)",
            ),
        )

    @staticmethod
    async def _migrate_1_to_2(conn: aiosqlite.Connection) -> None:
        """v1 -> v2: 键里加入 ``detail_url`` (空值统一成空串, 与新行一致), 旧的三列键索引换掉. 不改旧行的取代关系.

        局限: v1 的取代关系是按三列键 (没有 ``detail_url``) 写的, 同一番号同站的兄弟条目 (不同详情页) 在 v1 里互相取代.
        这一步不重建它们 (旧链上的行不知道谁本该是各自的当前行); 之后新写入的行才按四列键各自成链.
        """
        await conn.execute(f"UPDATE {SNAPSHOTS} SET detail_url = '' WHERE detail_url IS NULL")
        await conn.execute(f"DROP INDEX IF EXISTS ix_{SNAPSHOTS}_key")
        await conn.commit()

    @staticmethod
    async def _migrate_4_to_5(conn: aiosqlite.Connection) -> None:
        """v4 -> v5: ``resource_fetches`` 的取代链按 ``(url, method)`` 重算 (v4 按 ``url``, HEAD 行会顶掉 GET 行).

        每组按 ``(fetched_at, id)`` 排序, 每行应被下一行取代, 最后一行是当前行. 指针本来就对的行不动 (保留原 ``superseded_at``);
        指针不对的改成下一行, ``superseded_at`` 取两者抓取时间较晚者; 最后一行若被标为已取代, 改回当前. 可重复执行.
        """
        async with conn.execute(
            f"SELECT id, url, method, fetched_at, superseded_by FROM {RESOURCE_FETCHES} ORDER BY url, method"
        ) as cur:
            rows = await cur.fetchall()
        groups: dict[tuple[str, str], list[tuple[datetime, int, int | None]]] = {}
        for row_id, url, method, fetched_at, superseded_by in rows:
            groups.setdefault((url, method or "GET"), []).append(
                (datetime.fromisoformat(fetched_at), int(row_id), superseded_by)
            )
        for members in groups.values():
            members.sort(key=lambda m: (m[0], m[1]))
            for (old_at, old_id, old_by), (new_at, new_id, _nb) in pairwise(members):
                if old_by != new_id:
                    await conn.execute(
                        f"UPDATE {RESOURCE_FETCHES} SET superseded_by = ?, superseded_at = ? WHERE id = ?",
                        [new_id, _iso(max(old_at, new_at)), old_id],
                    )
            _last_at, last_id, last_by = members[-1]
            if last_by is not None:
                await conn.execute(
                    f"UPDATE {RESOURCE_FETCHES} SET superseded_by = NULL, superseded_at = NULL WHERE id = ?", [last_id]
                )
        await conn.commit()

    @staticmethod
    async def _migrate_2_to_3(conn: aiosqlite.Connection) -> None:
        """v2 -> v3: ``detail_url`` 按 ``normalize_detail_url`` 重算 (原始网址在 ``page_fetches.url``).

        注意: 规范化后来改成「只删跟踪参数、保留原顺序和原字节」(本期审核建议 2), 本迁移跑在新规则上; 已经在旧规则 (参数排序) 下
        写进库的 ``detail_url`` 不再重算 (原串已不在键里), 只影响同一网址带 2 个以上顺序不同的非跟踪参数的少数行, 之后的新写入各自成链.

        规范化后同一个键下可能有多条当前行 (同一部片从搜索结果的不同位置进来): 抓取时间最晚的留作当前行, 其余依次被后一条取代,
        ``superseded_at`` 取两者抓取时间较晚者 (不早于自己的 ``fetched_at``). 已被取代的行只改网址, 取代关系不动.
        """
        async with conn.execute(
            f"SELECT id, detail_url FROM {SNAPSHOTS} WHERE detail_url IS NOT NULL AND detail_url <> ''"
        ) as cur:
            rows = await cur.fetchall()
        for row_id, url in rows:
            normalized = normalize_detail_url(url)
            if normalized != url:
                await conn.execute(f"UPDATE {SNAPSHOTS} SET detail_url = ? WHERE id = ?", [normalized, row_id])
        async with conn.execute(
            f"SELECT id, subject_kind, subject_key, site_key, detail_url, fetched_at FROM {SNAPSHOTS} "
            "WHERE superseded_by IS NULL ORDER BY subject_kind, subject_key, site_key, detail_url"
        ) as cur:
            current = await cur.fetchall()
        groups: dict[tuple[str, str, str, str], list[tuple[int, str]]] = {}
        for row_id, kind, subject, site, url, fetched_at in current:
            groups.setdefault((kind, subject, site, url or ""), []).append((int(row_id), fetched_at))
        for members in groups.values():
            if len(members) < 2:
                continue
            members.sort(key=lambda m: (datetime.fromisoformat(m[1]), m[0]))
            for (old_id, old_at), (new_id, new_at) in pairwise(members):
                stamp = max(datetime.fromisoformat(old_at), datetime.fromisoformat(new_at))
                await conn.execute(
                    f"UPDATE {SNAPSHOTS} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                    [_iso(stamp), new_id, old_id],
                )
        await conn.commit()

    async def record_resource_fetch(
        self,
        *,
        url: str,
        outcome: str,
        method: str = "GET",
        kind: str | None = None,
        site_key: str | None = None,
        subject_kind: str | None = None,
        subject_key: str | None = None,
        metadata_id: int | None = None,
        actor_id: int | None = None,
        task_id: int | None = None,
        http_status: int | None = None,
        content_type: str | None = None,
        size: int | None = None,
        sha256: str | None = None,
        prior_sha256: str | None = None,
        detail: Mapping[str, Any] | None = None,
        fetched_at: datetime | None = None,
        time_basis: str = TIME_BASIS_OBSERVED,
        source: str = "resource",
        decided_by: str = "system",
        note: str | None = None,
    ) -> int | None:
        """记一次图片 / 预告的外部观测, 同网址旧行被它取代. ``derived:`` 网址不记 (返回 ``None``).

        写失败只记 error, 返回 ``None``, 不抛 (第一层是旁路, 不能影响取图结果).
        """
        if not url or url.startswith("derived:"):
            return None
        try:
            conn = await self.connection()
            async with self._lock:
                try:
                    row_id = await ao.append_row(
                        conn,
                        RESOURCE_FETCHES,
                        {
                            "url": url,
                            "site_key": site_key or None,
                            "kind": kind,
                            "method": method,
                            "subject_kind": subject_kind,
                            "subject_key": subject_key,
                            "metadata_id": metadata_id,
                            "actor_id": actor_id,
                            "fetched_at": _iso(fetched_at or datetime.now(UTC)),
                            "time_basis": time_basis,
                            "task_id": task_id,
                            "http_status": http_status,
                            "content_type": content_type,
                            "size": size,
                            "sha256": sha256,
                            "outcome": outcome,
                            "prior_sha256": prior_sha256,
                            "detail": json.dumps(detail, ensure_ascii=False, default=str) if detail else None,
                        },
                        key={"url": url, "method": method},
                        source=source,
                        decided_by=decided_by,
                        note=note,
                        commit=False,
                    )
                    await conn.commit()
                except BaseException:
                    await conn.rollback()
                    raise
            return row_id
        except DatabaseUnavailable:
            return None
        except Exception:
            logger.error("sources resource fetch record failed", url=url, outcome=outcome, exc_info=True)
            return None

    async def _store_pages(self, pages: Sequence[CapturedPage]) -> list[str | None]:
        """页面原文放进原文库, 返回各页的 sha256 (超限没截下正文的为 None)."""
        out: list[str | None] = []
        for page in pages:
            if self._pages is None or page.truncated or not page.body:
                out.append(None)
            else:
                out.append(await self._pages.put(page.body, page.content_type))
        return out

    async def record_observations(
        self,
        *,
        subject_kind: str,
        subject_key: str,
        observations: Sequence[SiteObservation],
        attempts: Sequence[FetchAttempt] = (),
        metadata_id: int | None = None,
        actor_id: int | None = None,
        task_id: int | None = None,
        source: str = "scrape",
        decided_by: str = "system",
    ) -> dict[str, str]:
        """一个对象 (一部片 / 一位演员) 的全部观测, 一个事务写完. 返回 ``{site_key: payload_sha256}`` (只含有快照的站).

        - 同键且哈希与当前行相同: 只写 ``snapshot_seen``; 内容不同: 追加新快照并取代旧行.
        - 空结果 (除番号外没有任何字段) 与 ``attempts`` (没找到 / 对不上 / 出错): 只写 ``fetch_attempts``, 不顶替.
        - 原文先放进原文库, 再写 ``page_fetches``.
        写失败只记 error, 返回空字典, 不抛 (第一层是旁路, 不挡刮削).
        """
        if not observations and not attempts:
            return {}
        try:
            return await self._record(
                subject_kind=subject_kind,
                subject_key=subject_key,
                observations=observations,
                attempts=attempts,
                metadata_id=metadata_id,
                actor_id=actor_id,
                task_id=task_id,
                source=source,
                decided_by=decided_by,
            )
        except DatabaseUnavailable:
            return {}
        except Exception:
            logger.error(
                "sources record failed",
                subject_kind=subject_kind,
                subject_key=subject_key,
                sites=[o.key for o in observations],
                exc_info=True,
            )
            return {}

    async def _record(
        self,
        *,
        subject_kind: str,
        subject_key: str,
        observations: Sequence[SiteObservation],
        attempts: Sequence[FetchAttempt],
        metadata_id: int | None,
        actor_id: int | None,
        task_id: int | None,
        source: str,
        decided_by: str,
    ) -> dict[str, str]:
        usable: list[SiteObservation] = []
        empties: list[SiteObservation] = []
        for obs in observations:
            (empties if is_empty_snapshot(obs.payload) else usable).append(obs)
        encoded = await asyncio.to_thread(lambda: [encode_payload(o.payload) for o in usable])
        conn = await self.connection()
        hashes: dict[str, str] = {}
        base = {"subject_kind": subject_kind, "subject_key": subject_key}
        ids = {"metadata_id": metadata_id, "actor_id": actor_id}

        async def write_pages(pages: Sequence[CapturedPage], shas: Sequence[str | None], **link: int) -> None:
            for page, sha in zip(pages, shas, strict=True):
                await ao.append_row(
                    conn,
                    PAGE_FETCHES,
                    {
                        "snapshot_id": None,
                        "seen_id": None,
                        "attempt_id": None,
                        **link,
                        "method": page.method,
                        "url": page.url,
                        "final_url": page.final_url,
                        "http_status": page.http_status,
                        "content_type": page.content_type,
                        "fetched_at": _iso(page.fetched_at),
                        "rendered": int(page.rendered),
                        "truncated": int(page.truncated),
                        "page_sha256": sha,
                    },
                    source=source,
                    decided_by=decided_by,
                    commit=False,
                )

        async def write_attempt(
            key: str,
            outcome: str,
            reason: str | None,
            moment: datetime,
            pages: Sequence[CapturedPage],
            shas: Sequence[str | None],
            duration_ms: int | None,
            http_status: int | None = None,
        ) -> None:
            status = http_status if http_status is not None else _last_status(pages)
            if outcome == "miss" and status is not None and status >= 400 and status != 404:
                outcome = "http_error"
            attempt_id = await ao.append_row(
                conn,
                FETCH_ATTEMPTS,
                {
                    **base,
                    **ids,
                    "site_key": key,
                    "outcome": outcome,
                    "reason": reason,
                    "http_status": status,
                    "fetched_at": _iso(moment),
                    "task_id": task_id,
                    "page_shas": _json_list([s for s in shas if s]),
                    "duration_ms": duration_ms,
                },
                source=source,
                decided_by=decided_by,
                commit=False,
            )
            await write_pages(pages, shas, attempt_id=attempt_id)

        async with self._lock:
            # 原文放进原文库也在锁内: 保留期清理持同一把锁删孤儿原文, 不会在「刚存好、行还没写」的空档里把它删掉.
            page_shas = {id(o): await self._store_pages(o.pages) for o in (*usable, *empties)}
            attempt_shas = {id(a): await self._store_pages(a.pages) for a in attempts}
            try:
                for obs, (sha, blob) in zip(usable, encoded, strict=True):
                    shas = page_shas[id(obs)]
                    detail_url = normalize_detail_url(obs.detail_url)
                    key = {**base, "site_key": obs.key, "detail_url": detail_url}
                    current = await ao.current_rows(conn, SNAPSHOTS, key)
                    present = [s for s in shas if s]
                    if current and current[0]["payload_sha256"] == sha:
                        seen_id = await ao.append_row(
                            conn,
                            SNAPSHOT_SEEN,
                            {
                                "snapshot_id": current[0]["id"],
                                "seen_at": _iso(obs.fetched_at),
                                "task_id": task_id,
                                "page_shas": _json_list(present),
                            },
                            source=source,
                            decided_by=decided_by,
                            commit=False,
                        )
                        await write_pages(obs.pages, shas, snapshot_id=int(current[0]["id"]), seen_id=seen_id)
                    else:
                        snapshot_id = await ao.append_row(
                            conn,
                            SNAPSHOTS,
                            {
                                **key,
                                **ids,
                                "payload_sha256": sha,
                                "payload": blob,
                                "fetched_at": _iso(obs.fetched_at),
                                "time_basis": TIME_BASIS_OBSERVED,
                                "task_id": task_id,
                                "page_shas": _json_list(present),
                                "duration_ms": obs.duration_ms,
                                "http_status": _last_status(obs.pages),
                            },
                            key=key,
                            source=source,
                            decided_by=decided_by,
                            commit=False,
                        )
                        await write_pages(obs.pages, shas, snapshot_id=snapshot_id)
                    hashes[obs.key] = sha
                for obs in empties:
                    await write_attempt(
                        obs.key, "empty", None, obs.fetched_at, obs.pages, page_shas[id(obs)], obs.duration_ms
                    )
                for att in attempts:
                    await write_attempt(
                        att.key,
                        att.outcome,
                        att.reason,
                        att.fetched_at,
                        att.pages,
                        attempt_shas[id(att)],
                        att.duration_ms,
                        att.http_status,
                    )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        return hashes

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
