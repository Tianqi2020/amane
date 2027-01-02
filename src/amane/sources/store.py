"""第一层来源库 (站点观测): 独立 SQLite (``sources.db``), 只追加, 不经 Alembic, 数据管理页归「受保护」.

只记「站点给了什么」, 不记项目怎么处理 (后者在第二层 ``lineage.db``, 用 ``payload_sha256 + site_key`` 引用这里).
表都用 ``lineage.append_only`` 建 (公共列: ``id`` / ``created_at`` / ``superseded_at`` / ``superseded_by`` / ``code_version`` /
``source`` / ``decided_by`` / ``note``):

- ``snapshots``: 站点快照观测. 逻辑键 ``(subject_kind, subject_key, site_key, detail_url)`` (``detail_url`` 为空按空串), 同键新内容追加并取代旧行;
  同一番号的兄弟条目 (同站、不同详情页) 因此不会互相取代. (fork) 影片快照的键另按归属 (``metadata_id``) 分开,
  别的片名下的行不比也不取代. 没记归属的行: 番号还没有条目时首刮写的就是这种, 建好条目后按行补上归属 (``claim_movie_snapshots``);
  番号只有这一部片时, 带归属的写入拿它比内容 (相同就认到本片名下, 不同就取代); 有同号片时不动它, 本片另起自己的行. ``metadata_id`` 是第一层只追加的例外: 只填一次、原地写, 只填空值. 键里的 ``detail_url`` 是 ``normalize_detail_url`` 规范化之后的网址
  (只删 ``i3_*`` / ``utm_*`` / ``dmmref`` / ``fbclid`` / ``gclid`` 等跟踪参数与 ``#fragment``, 协议与主机转小写, 其余字节与参数顺序原样保留),
  实时写入与回填共用; **原始网址在 ``page_fetches.url``** (快照正文的 ``source_url`` 是引擎规范化之后的网址, 旧 NFO ``local_nfo`` 例外:
  ``source_url`` 是原网址, 不规范化; 它的页面是 NFO 文件本身 (``origin_kind=file``)). ``payload`` 是 zstd 压缩的规范 JSON (去掉顶层 ``_`` 标记键, 与 ``payload_sha256`` 同口径).
- ``snapshot_seen``: 内容没变 (同键哈希与当前行相同) 时只追加一行「某时刻站点仍是这个值」(本机镜像库页面 ``origin_kind = db`` 另有一条: 与这份快照已有页面记录逐项相同的不再追加 ``page_fetches``, 见 ``REPEATABLE_PAGE_ORIGINS``). **seen 行可能没有正文**: 内容没变时只记页面元信息
  (``page_fetches`` 的网址、状态码、大小、正文哈希), 正文不再存; 但当前行及其全部 seen 行都没存过正文 (回填出来的行、原文库当时不可用) 时,
  这次照样存一份并把正文哈希记进这条 seen.
- ``page_fetches``: 详情阶段截到的每个页面应答 (网址、状态码、类型...); 原文按 ``page_sha256`` 放在 ``raw-pages.db`` (原文库不可用时
  只记元信息, 哈希为空). **网址入库前打码** (``redact_url``): userinfo、查询串与 fragment 里名字像密钥的参数值换成 ``***``, 其余字节原样.
- ``fetch_attempts``: 真请求没产出可用快照 (没找到 / 空结果 / 与线索对不上 / 出错): 只记尝试, **不顶替**已有快照.

写入顺序: 第一层 -> 第二层 -> 主库. ``record_observations`` 一部片的全部观测在一个事务里写完; 写失败只记 error, 不抛 (不挡刮削).
表结构版本用 ``PRAGMA user_version`` 自管; 会话级单连接, 首次用到才建文件.
- ``purge_log`` / ``purged_snapshots``: 保留期清理与重复页面记录清理 (``dedupe``) 的记录 (清理本身见 ``sources.purge``). 另一条删除路径是「删除弃置片的数据」
  (``sources.film_delete``, 只删专属这部片的行, 删前写 jsonl 备份).
- ``resource_fetches``: 图片 / 预告逐个网址的外部观测 (下载结果、被拒的原因、HEAD 核对). 逻辑键 ``(url, method)``: 同网址同方法的新观测追加并取代旧行,
  每个网址最新的一条 GET 和最新的一条 HEAD 各是一条当前行 (保留期清理永不清); HEAD 只是核对, 不顶替带内容哈希的 GET 行. ``method`` 是 ``GET`` / ``HEAD`` / ``PEEK`` (只读文件头取图片尺寸, ``kind = size_probe``, 自成一组, 不取代 GET / HEAD 行); 视频只记地址、大小、类型、哈希, 不存文件. 裁切派生
  (``derived:``) 不是外部观测, 不记. 由 ``ResourceStore`` 在下载 / 取回原图 / HEAD 核对处写入 (``sources.resource_context``), 失败只记 error.

表结构版本 (``PRAGMA user_version``): 1 = B1 初版; 2 = 快照逻辑键加入 ``detail_url`` (旧行的空 ``detail_url`` 改成空串, 重建键索引),
并新增清理记录两张表; 3 = ``detail_url`` 按规范化规则重算 (同键出现多条当前行时, 抓取时间最晚的留作当前行, 其余被它取代);
4 = 新增 ``resource_fetches`` 表 (``_create_tables`` 用 ``IF NOT EXISTS`` 建, 旧库打开时补上, 旧行不动);
5 = ``resource_fetches`` 的逻辑键由 ``(url)`` 改成 ``(url, method)``, 按新键重算取代链 (``_migrate_4_to_5``), 单独升一版而不改 v4:
版本号一旦在任何库上写过就不能再改含义, 升版本让已跑过 v4 的库也会补算;
6 = 补列 ``restored_at`` (快照与下载记录: 还原出来的行保留期内不再被清) 与 ``page_fetches.size`` (``_migrate_5_to_6``);
7 = ``purge_log`` 补列 ``retention_days`` (保留期改按天记; 旧行的 ``retention_months`` 原样留着不改, 新行只写天数, ``_migrate_6_to_7``);
8 = ``page_fetches`` 补列 ``origin_kind`` / ``origin_time`` / ``origin_version`` / ``origin_detail`` (原始来源不是 HTTP 时的种类、来源自带的时间与版本、
白名单键的详情) 与 ``body_stored`` (正文真存进原文库记 1, 只算了哈希记 0; 旧行为空, 由页面核对任务分类, ``_migrate_7_to_8``);
9 = ``page_fetches`` 补列 ``restored_at`` (清理掉又还原的搜索页保留期内不再被清, ``_migrate_8_to_9``);
10 = ``page_fetches`` / ``fetch_attempts`` 补列 ``exit`` (请求用的出口名, 只记名字; 旧行为空 = 当时没记, ``_migrate_9_to_10``).

``page_fetches`` 的 ``origin_kind`` 不为空 (``file`` / ``db`` / ``reuse``) 时 ``url`` 原样写入 (本机路径、``r18dev://...``, 不打码), ``origin_detail`` 只收
``ORIGIN_DETAIL_KEYS`` 里的键.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from compression import zstd
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiosqlite
import structlog

from .. import failures, task_issues
from ..crawlers.parsing import fold_number  # (fork, Q563)
from ..db import raw_archive
from ..lineage import append_only as ao
from ..net.errors import FailureReason
from ..net.urls import normalize_detail_url, redact_stored_url
from ..store_backup import backup_if_outdated
from ..utils.name_key import match_key  # (fork, Q563)
from .pages import sha256_hex
from .safeopen import DatabaseTooNew, DatabaseUnavailable, OpenBackoff, open_guarded, too_new

if TYPE_CHECKING:
    from ..aggregate.models import FetchAttempt, SiteObservation
    from ..crawlers.http import CapturedPage
    from .pages import RawPageStore

logger = structlog.get_logger()

_FETCH_LOST = "来源库写不进, 下载观测丢了"  # (fork)

SOURCES_DB_NAME = "sources.db"
PENDING_RESOURCE_FETCHES_MAX = 5000
"""下载记录补写队列的上限 (内存里最多排这么多行); 超过丢新来的并记 error."""
RESOURCE_FETCH_BATCH = 200
"""补写队列每次拿写入锁最多写的行数 (一个事务), 写完放锁."""
SCHEMA_VERSION = 10

_SQLITE_SUFFIXES = ("", "-wal", "-shm", "-journal")
_SOURCES_FILES = frozenset(SOURCES_DB_NAME + suffix for suffix in _SQLITE_SUFFIXES)

SNAPSHOTS = "snapshots"
SNAPSHOT_SEEN = "snapshot_seen"
PAGE_FETCHES = "page_fetches"
FETCH_ATTEMPTS = "fetch_attempts"
PURGE_LOG = "purge_log"
PURGED_SNAPSHOTS = "purged_snapshots"
REPARSE_SOURCE = "reparse"
"""(fork) 快照行的 ``source``: 解析代码改过后用存着的原页重新解析出来的."""
RESOURCE_FETCHES = "resource_fetches"
REFERENCE_WORKS = "reference_works"
"""(fork, Q563) 参考站的演员作品表 (外部抓取): 按 (站, 本片番号, 名字) 记, 同键新的一次取代旧的."""
_KNOWN_TABLES = frozenset(
    {
        SNAPSHOTS,
        SNAPSHOT_SEEN,
        PAGE_FETCHES,
        FETCH_ATTEMPTS,
        PURGE_LOG,
        PURGED_SNAPSHOTS,
        RESOURCE_FETCHES,
        REFERENCE_WORKS,
    }
)

ORIGIN_DETAIL_KEYS: Mapping[str, frozenset[str]] = {
    "file": frozenset({"size", "mtime_ns", "is_backup"}),
    "db": frozenset({"content_id", "dvd_id", "imported_at_basis", "dump_etag", "dump_last_modified"}),
    "reuse": frozenset({"reused"}),
}
"""各种原始来源的 ``origin_detail`` 允许放的键. 白名单外的键写入时丢掉 (并记 error): 连接串、库名一类不许进第一层."""

REPEATABLE_PAGE_ORIGINS = frozenset({"db"})
"""内容没变时, 与这份快照已有页面记录完全相同的页面不再追加 ``page_fetches`` 行的原始来源 (见 ``SourcesStore._page_already_recorded``).
本机镜像库行的页面元信息 (网址、库指纹、导入时间、大小、正文哈希) 由内容与库版本完全决定, 重查一次不带来新信息; 「又看到一次」由 ``snapshot_seen`` 记."""

TIME_BASIS_OBSERVED = "observed"
TIME_BASIS_TASK = "task"
TIME_BASIS_IMPORT_INFERRED = "import_inferred"
TIME_BASIS_ARCHIVE = "archive"

_SNAPSHOT_COLUMNS = (
    "subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, metadata_id INTEGER, actor_id INTEGER, "
    "site_key TEXT NOT NULL, payload_sha256 TEXT NOT NULL, payload BLOB NOT NULL, detail_url TEXT, "
    "fetched_at TEXT NOT NULL, time_basis TEXT NOT NULL DEFAULT 'observed', task_id INTEGER, page_shas TEXT, "
    "duration_ms INTEGER, http_status INTEGER, restored_at TEXT"
)
_SEEN_COLUMNS = "snapshot_id INTEGER NOT NULL, seen_at TEXT NOT NULL, task_id INTEGER, page_shas TEXT"
_PAGE_COLUMNS = (
    "snapshot_id INTEGER, seen_id INTEGER, attempt_id INTEGER, method TEXT, url TEXT, final_url TEXT, "
    "http_status INTEGER, content_type TEXT, fetched_at TEXT NOT NULL, rendered INTEGER NOT NULL DEFAULT 0, "
    "truncated INTEGER NOT NULL DEFAULT 0, page_sha256 TEXT, size INTEGER, "
    "origin_kind TEXT, origin_time TEXT, origin_version TEXT, origin_detail TEXT, body_stored INTEGER, restored_at TEXT, "
    "exit TEXT"
)
_ATTEMPT_COLUMNS = (
    "subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, metadata_id INTEGER, actor_id INTEGER, "
    "site_key TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT, http_status INTEGER, fetched_at TEXT NOT NULL, "
    "task_id INTEGER, page_shas TEXT, duration_ms INTEGER, exit TEXT"
)
_PURGE_LOG_COLUMNS = (
    "action TEXT NOT NULL, ref_id INTEGER, cutoff TEXT, retention_months INTEGER, retention_days INTEGER, scope TEXT, "
    "snapshots INTEGER NOT NULL DEFAULT 0, seen INTEGER NOT NULL DEFAULT 0, page_fetches INTEGER NOT NULL DEFAULT 0, "
    "pages INTEGER NOT NULL DEFAULT 0, resource_fetches INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0, "
    "skipped INTEGER NOT NULL DEFAULT 0, archive_path TEXT, archive_sha256 TEXT"
)
_PURGED_COLUMNS = (
    "payload_sha256 TEXT NOT NULL, site_key TEXT NOT NULL, subject_kind TEXT NOT NULL, subject_key TEXT NOT NULL, "
    "detail_url TEXT, fetched_at TEXT, purged_at TEXT NOT NULL, purge_id INTEGER NOT NULL"
)


_REFERENCE_WORKS_COLUMNS = (  # (fork, Q563)
    "site_key TEXT NOT NULL, subject_key TEXT NOT NULL, name_key TEXT NOT NULL, person_id TEXT, url TEXT, "
    "numbers TEXT NOT NULL, complete INTEGER NOT NULL, fetched_at TEXT NOT NULL, task_id INTEGER"
)
_RESOURCE_COLUMNS = (
    "url TEXT NOT NULL, site_key TEXT, kind TEXT, method TEXT NOT NULL DEFAULT 'GET', "
    "subject_kind TEXT, subject_key TEXT, metadata_id INTEGER, actor_id INTEGER, "
    "fetched_at TEXT NOT NULL, time_basis TEXT NOT NULL DEFAULT 'observed', task_id INTEGER, "
    "http_status INTEGER, content_type TEXT, size INTEGER, sha256 TEXT, outcome TEXT NOT NULL, "
    "prior_sha256 TEXT, detail TEXT, restored_at TEXT"
)


def is_sources_file(name: str) -> bool:
    """文件名是否属于来源库 (含 WAL / SHM / journal 旁路文件)."""
    return name.lower() in _SOURCES_FILES


def is_empty_snapshot(payload: Mapping[str, Any]) -> bool:
    """除番号与详情网址外没有任何字段 (全是空值): 站点其实没给东西, 不当快照. 网址只说明「请求过这一页」, 番号只是查询的回显, 都不算内容."""
    return not any(
        value for key, value in payload.items() if key not in {"number", "source_url"} and not str(key).startswith("_")
    )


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


def redact_url(url: str) -> str:
    """入库前网址打码 (``net.urls.redact_stored_url``): userinfo、查询串与 fragment 里名字像密钥的参数值换成 ``***``, 其余字节原样."""
    return redact_stored_url(url)


def _json_list(values: Sequence[str]) -> str | None:
    return json.dumps(list(values)) if values else None


def _origin_detail_json(page: CapturedPage) -> str | None:
    """``origin_detail`` 转 JSON, 只留该种来源白名单里的键; 白名单外的键丢掉并记 error (连接串、库名不许进第一层)."""
    if not page.origin_detail:
        return None
    allowed = ORIGIN_DETAIL_KEYS.get(page.origin_kind or "", frozenset())
    kept = {k: v for k, v in page.origin_detail.items() if k in allowed}
    if len(kept) != len(page.origin_detail):
        logger.error(
            "origin_detail keys outside whitelist dropped",
            origin_kind=page.origin_kind,
            dropped=sorted(set(page.origin_detail) - allowed),
        )
    return json.dumps(kept, ensure_ascii=False, sort_keys=True, default=str) if kept else None


def _last_status(pages: Sequence[CapturedPage]) -> int | None:
    return next((p.http_status for p in reversed(pages) if p.http_status is not None), None)


def _fail_task_if_too_new(exc: BaseException) -> None:
    """(fork) 库比程序新时第一层写入全丢: 正在跑的任务记失败, 不能当作做成了."""
    if isinstance(exc, DatabaseTooNew):
        task_issues.fail(f"第一层抓取记录没存下: {exc}")


class StoreClosedError(RuntimeError):
    """来源库已关闭后又被读写."""


def _same_but_check_note(row: Mapping[str, Any], obs: SiteObservation) -> bool:
    """(fork) 与当前行只差 ``same_number_check`` 记号 (它记的是「取的时候知道文件时长」, 不是来源给的内容)."""
    old = decode_payload(row["payload"])
    if old.get("same_number_check") == obs.payload.get("same_number_check"):
        return False
    return raw_archive.comparable_payload(old) == raw_archive.comparable_payload(obs.payload)


@dataclass(frozen=True)
class SnapshotVersion:
    """(fork) 来源库里的一行快照 (正文压缩着, 用到才解)."""

    id: int
    site_key: str
    payload_sha256: str
    current: bool
    blob: bytes

    def payload(self) -> dict[str, Any]:
        return decode_payload(self.blob)


class SourcesStore:
    """会话级: 单连接经 aiosqlite 内部串行化; 首次用到才建文件."""

    def __init__(self, db_path: Path | str, pages: RawPageStore | None = None) -> None:
        self._db_path = str(db_path)
        self._pages = pages
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._backoff = OpenBackoff(SOURCES_DB_NAME)
        self._pending: deque[dict[str, Any]] = deque()
        self._drain_task: asyncio.Task[None] | None = None
        # (fork, Q545) 首刮交出去、还没认领的没归属行 → 交给了哪个任务; 别的任务看到同一行时不再交出去
        self._first_rows: dict[int, int | None] = {}
        self._dropped = 0
        self._closed = False

    @property
    def pages(self) -> RawPageStore | None:
        """配套的详情页原文库 (没接原文库时为空: 只算哈希、不存正文)."""
        return self._pages

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def path(self) -> str:
        return self._db_path

    @property
    def write_lock(self) -> asyncio.Lock:
        """写入锁: ``record_observations`` 与保留期清理 / 还原 / 回填各自持它完成一整次写, 互不交错 (不可重入, 取锁前先 ``connection()``)."""
        return self._lock

    async def connection(self) -> aiosqlite.Connection:
        if self._closed:
            raise StoreClosedError(f"{SOURCES_DB_NAME} 的连接已关闭, 不能再读写")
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
            async with conn.execute("PRAGMA user_version") as cur:
                row = await cur.fetchone()
            version = int(row[0]) if row else 0
            if version > SCHEMA_VERSION:
                raise too_new(SOURCES_DB_NAME, version, SCHEMA_VERSION)
            await asyncio.to_thread(backup_if_outdated, self._db_path, SCHEMA_VERSION)  # (fork) 做不成就不升级
            await conn.execute("PRAGMA journal_mode=WAL")
            await self._create_tables(conn)
            if 0 < version < 2:
                await self._migrate_1_to_2(conn)
            if 0 < version < 3:
                await self._migrate_2_to_3(conn)
            if 0 < version < 5:
                await self._migrate_4_to_5(conn)
            if 0 < version < 6:
                await self._migrate_5_to_6(conn)
            if 0 < version < 7:
                await self._migrate_6_to_7(conn)
            if 0 < version < 8:
                await self._migrate_7_to_8(conn)
            if 0 < version < 9:
                await self._migrate_8_to_9(conn)
            if 0 < version < 10:
                await self._migrate_9_to_10(conn)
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
                # (fork) 逐站请求记录按尝试查页面 (``gap_reads.film_requests``); 随 v10, 每次打开都跑, 新库与旧库都有
                f"CREATE INDEX IF NOT EXISTS ix_{PAGE_FETCHES}_attempt ON {PAGE_FETCHES}(attempt_id)",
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

        await ao.ensure_table(  # (fork, Q563) 只新增表, 不改表结构版本
            conn,
            REFERENCE_WORKS,
            _REFERENCE_WORKS_COLUMNS,
            indexes=(
                f"CREATE INDEX IF NOT EXISTS ix_{REFERENCE_WORKS}_key ON {REFERENCE_WORKS}(site_key, subject_key, name_key)",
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
    async def _migrate_9_to_10(conn: aiosqlite.Connection) -> None:
        """(fork) v9 -> v10: ``page_fetches`` / ``fetch_attempts`` 补列 ``exit`` (出口名). 旧行为空, 可重复执行."""
        for table in (PAGE_FETCHES, FETCH_ATTEMPTS):
            async with conn.execute(f"PRAGMA table_info({table})") as cur:
                have = {r[1] for r in await cur.fetchall()}
            if "exit" not in have:
                await conn.execute(f"ALTER TABLE {table} ADD COLUMN exit TEXT")
        await conn.commit()

    @staticmethod
    async def _migrate_8_to_9(conn: aiosqlite.Connection) -> None:
        """(fork) v8 -> v9: ``page_fetches`` 补列 ``restored_at``. 旧行为空, 可重复执行."""
        async with conn.execute(f"PRAGMA table_info({PAGE_FETCHES})") as cur:
            have = {r[1] for r in await cur.fetchall()}
        if "restored_at" not in have:
            await conn.execute(f"ALTER TABLE {PAGE_FETCHES} ADD COLUMN restored_at TEXT")
        await conn.commit()

    @staticmethod
    async def _migrate_7_to_8(conn: aiosqlite.Connection) -> None:
        """v7 -> v8: ``page_fetches`` 补列 ``origin_*`` 与 ``body_stored``. 旧行为空 (``body_stored`` 不在迁移里回算: 迁移不能依赖原文库); 可重复执行."""
        async with conn.execute(f"PRAGMA table_info({PAGE_FETCHES})") as cur:
            have = {r[1] for r in await cur.fetchall()}
        for column, sql_type in (
            ("origin_kind", "TEXT"),
            ("origin_time", "TEXT"),
            ("origin_version", "TEXT"),
            ("origin_detail", "TEXT"),
            ("body_stored", "INTEGER"),
        ):
            if column not in have:
                await conn.execute(f"ALTER TABLE {PAGE_FETCHES} ADD COLUMN {column} {sql_type}")
        await conn.commit()

    @staticmethod
    async def _migrate_6_to_7(conn: aiosqlite.Connection) -> None:
        """v6 -> v7: ``purge_log`` 补列 ``retention_days`` (保留期改按天). 旧行 ``retention_days`` 为空、``retention_months`` 照旧; 可重复执行."""
        async with conn.execute(f"PRAGMA table_info({PURGE_LOG})") as cur:
            have = {r[1] for r in await cur.fetchall()}
        if "retention_days" not in have:
            await conn.execute(f"ALTER TABLE {PURGE_LOG} ADD COLUMN retention_days INTEGER")
        await conn.commit()

    @staticmethod
    async def _migrate_5_to_6(conn: aiosqlite.Connection) -> None:
        """v5 -> v6: 补列 ``snapshots.restored_at`` / ``resource_fetches.restored_at`` (还原出来的行在保留期内不再被清) 与
        ``page_fetches.size`` (只记元信息的页面观测也有大小). 旧行为空, 可重复执行."""
        for table, column, sql_type in (
            (SNAPSHOTS, "restored_at", "TEXT"),
            (RESOURCE_FETCHES, "restored_at", "TEXT"),
            (PAGE_FETCHES, "size", "INTEGER"),
        ):
            async with conn.execute(f"PRAGMA table_info({table})") as cur:
                have = {r[1] for r in await cur.fetchall()}
            if column not in have:
                await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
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

        **不阻塞取图**: 写入锁空闲时当场写 (返回行 id); 锁被占着 (保留期清理 / 回填 / 别的写入) 或前面还有排着的行时, 只把这一行放进
        内存里的有界队列 (``PENDING_RESOURCE_FETCHES_MAX``) 就返回 ``None``, 由后台任务在锁释放后补写 (保持先后顺序). 队列满了丢掉新来的
        并记 error (写明丢了几条); 进程在补写前退出会丢队列里的行 (第一层是旁路, 取图结果不受影响). 写失败只记 error, 不抛.
        """
        if not url or url.startswith("derived:"):
            return None
        row: dict[str, Any] = {
            "values": {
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
            "source": source,
            "decided_by": decided_by,
            "note": note,
        }
        if self._lock.locked() or self._pending:
            self._enqueue_resource_fetch(row)
            return None
        try:
            conn = await self.connection()
            if self._lock.locked():  # 取连接的空档里锁被别人拿走了
                self._enqueue_resource_fetch(row)
                return None
            async with self._lock:
                return await self._append_resource_fetch(conn, row)
        except DatabaseUnavailable as exc:
            _fail_task_if_too_new(exc)
            failures.lost("resource_fetch", _FETCH_LOST, exc)  # (fork)
            return None
        except Exception as exc:
            logger.error("sources resource fetch record failed", url=url, outcome=outcome, exc_info=True)
            failures.lost("resource_fetch", _FETCH_LOST, exc)  # (fork)
            return None

    async def record_reference_works(
        self,
        *,
        site_key: str,
        number: str,
        name: str,
        person_id: str,
        url: str,
        numbers: Sequence[str],
        complete: bool,
        task_id: int | None = None,
    ) -> None:
        """(fork, Q563) 记一次取到的演员作品表."""
        conn = await self.connection()
        key = {"site_key": site_key, "subject_key": fold_number(number), "name_key": match_key(name)}
        values = {
            **key,
            "person_id": person_id,
            "url": redact_url(url),
            "numbers": list(numbers),
            "complete": int(complete),
            "fetched_at": ao.now_iso(),
            "task_id": task_id,
        }
        async with self.write_lock:
            await ao.append_row(conn, REFERENCE_WORKS, values, key=key, source=site_key)

    async def latest_reference_works(self, *, site_key: str, number: str, name: str) -> tuple[str, ...] | None:
        """(fork, Q563) 最近一次取到的作品表番号; 没取过返回 ``None``."""
        conn = await self.connection()
        where = {"site_key": site_key, "subject_key": fold_number(number), "name_key": match_key(name)}
        rows = await ao.current_rows(conn, REFERENCE_WORKS, where, limit=1)
        return tuple(json.loads(rows[0]["numbers"])) if rows else None

    async def latest_resource_kind(self, url: str) -> str | None:
        """这个网址最近一条 GET 观测的 ``kind`` (没有、库不可用、出错都返回 ``None``): 取回原图等后来的观测沿用它."""
        try:
            conn = await self.connection()
            rows = await ao.current_rows(conn, RESOURCE_FETCHES, {"url": url, "method": "GET"}, limit=1)
        except DatabaseUnavailable:
            return None
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
            logger.error("sources resource kind lookup failed", url=url, exc_info=True)
            return None
        failures.ok("sources_read")  # (fork)
        return (rows[0]["kind"] or None) if rows else None

    async def resource_fetch_history(self, url: str) -> list[dict[str, Any]]:
        """(fork) 这个网址历次的 GET 观测, 旧的在前 (``detail`` 已解析成字典); 库不可用抛出."""
        conn = await self.connection()
        rows = await ao.history_rows(conn, RESOURCE_FETCHES, {"url": url, "method": "GET"})
        for row in rows:
            row["detail"] = json.loads(row["detail"]) if row.get("detail") else {}
        return rows

    async def latest_resource_fetch(self, url: str) -> dict[str, Any] | None:  # (fork) 下架片剧照存档兜底的负缓存
        """这个网址当前那条 GET 观测 (``outcome`` / ``fetched_at`` / ``detail`` 已解析成字典); 没有、库不可用、出错都返回 ``None``."""
        try:
            conn = await self.connection()
            rows = await ao.current_rows(conn, RESOURCE_FETCHES, {"url": url, "method": "GET"}, limit=1)
        except DatabaseUnavailable:
            return None
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
            logger.error("sources resource fetch lookup failed", url=url, exc_info=True)
            return None
        failures.ok("sources_read")  # (fork)
        if not rows:
            return None
        row = dict(rows[0])
        try:
            row["detail"] = json.loads(row["detail"]) if row.get("detail") else {}
        except TypeError, ValueError:
            row["detail"] = {}
        return row

    async def current_snapshot_times(self, *, subject_kind: str, subject_key: str) -> dict[str, datetime] | None:
        """某个对象当前快照 (没被取代的) 各站的取得时刻 (``snapshots.fetched_at``), 站点键 -> 同站多份取最晚; 库不可用 / 出错返回 ``None`` (读不出不当成没有)."""
        try:
            conn = await self.connection()
            async with conn.execute(
                f"SELECT site_key, MAX(fetched_at) FROM {SNAPSHOTS} "
                "WHERE subject_kind = ? AND subject_key = ? AND superseded_by IS NULL GROUP BY site_key",
                (subject_kind, subject_key),
            ) as cur:
                rows = await cur.fetchall()
            failures.ok("sources_read")  # (fork)
            return {str(site): datetime.fromisoformat(str(at)) for site, at in rows if site and at}
        except DatabaseUnavailable:
            return None
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
            logger.error("sources snapshot times lookup failed", subject_key=subject_key, exc_info=True)
            return None

    async def movie_detail_payloads(
        self, *, subject_key: str, site_key: str
    ) -> list[tuple[str, dict[str, Any]]] | None:
        """(fork, Q534) 一部片在某站归档过的全部快照 (含已被取代的) 的 ``(详情页网址, 内容)``, 新的在前; 库不可用 / 出错返回 ``None``."""
        try:
            conn = await self.connection()
            async with conn.execute(
                f"SELECT detail_url, payload FROM {SNAPSHOTS} "
                "WHERE subject_kind = 'movie' AND subject_key = ? AND site_key = ? AND detail_url IS NOT NULL "
                "ORDER BY id DESC",
                (subject_key, site_key),
            ) as cur:
                rows = await cur.fetchall()
            found = [(str(url), decode_payload(blob)) for url, blob in rows]
            failures.ok("sources_read")
            return found
        except DatabaseUnavailable:
            return None
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)
            logger.error("sources detail payload lookup failed", subject_key=subject_key, exc_info=True)
            return None

    async def actor_snapshot_ids(self, actor_id: int) -> list[tuple[str, dict[str, str]]]:
        """(fork, 审查第 3 轮) 这位演员归档过的全部站点快照 (含已被取代的) 给过的外部编号: ``(站点, provider_ids)``; 库不可用 / 出错返回空."""
        try:
            conn = await self.connection()
            async with conn.execute(
                f"SELECT site_key, payload FROM {SNAPSHOTS} WHERE subject_kind = 'actor' AND subject_key = ?",
                (str(actor_id),),
            ) as cur:
                rows = await cur.fetchall()
            out: list[tuple[str, dict[str, str]]] = []
            for site, blob in rows:
                ids = decode_payload(blob).get("provider_ids")
                if isinstance(ids, dict) and ids:
                    out.append((str(site), {str(k): str(v) for k, v in ids.items() if v}))
            failures.ok("sources_read")  # (fork)
            return out
        except DatabaseUnavailable:
            return []
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
            logger.error("sources actor ids lookup failed", actor_id=actor_id, exc_info=True)
            return []

    async def last_actor_attempts(self) -> dict[tuple[int, str], tuple[str, datetime]]:
        """(fork) 每位演员每站最近一次没取到资料的尝试: (演员, 站) → (``miss`` / ``error`` / ``http_error``, 时刻); 库不可用 / 出错返回空.

        启动时调用: 还没有来源库文件时直接返回空, 不为查询去建库."""
        if self._conn is None and not Path(self._db_path).exists():
            return {}
        try:
            conn = await self.connection()
            async with conn.execute(
                f"SELECT actor_id, site_key, outcome, MAX(fetched_at) FROM {FETCH_ATTEMPTS} "
                "WHERE subject_kind = 'actor' AND actor_id IS NOT NULL GROUP BY actor_id, site_key"
            ) as cur:
                rows = await cur.fetchall()
            failures.ok("sources_read")  # (fork)
            return {(int(i), str(site)): (str(kind), datetime.fromisoformat(str(at))) for i, site, kind, at in rows}
        except DatabaseUnavailable:
            return {}
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
            logger.error("sources actor attempts lookup failed", exc_info=True)
            return {}

    async def live_since(self) -> datetime | None:
        """来源库开始实时记录刮削的时刻: 最早一条刮削写入的快照或失败尝试 (``source = 'scrape'``) 的写入时间.

        批量清除任务据此判断哪些刮削记录还要留给回填 (``db/repos/tasks.py::retained_scrapes``). 按 id 取第一条, 不扫全表.
        保留期清理删掉最早的快照后这个时刻只会变晚 (多留, 不会少留); 没有记录 / 库不可用 / 出错返回 ``None``."""
        try:
            conn = await self.connection()
            found: list[datetime] = []
            for table in (SNAPSHOTS, FETCH_ATTEMPTS):
                async with conn.execute(
                    f"SELECT created_at FROM {table} WHERE source = 'scrape' ORDER BY id LIMIT 1"
                ) as cur:
                    row = await cur.fetchone()
                if row is not None and row[0]:
                    found.append(datetime.fromisoformat(str(row[0])))
            failures.ok("sources_read")  # (fork)
            return min(found) if found else None
        except DatabaseUnavailable:
            return None
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
            logger.error("sources live-since lookup failed", exc_info=True)
            return None

    async def stored_detail_page(  # (fork) 演员详情页复用 (minnano)
        self, *, subject_kind: str, subject_key: str, site_key: str, detail_url: str
    ) -> tuple[bytes, datetime] | None:
        """某个对象 (如一位演员) 在某站当前快照的最新一份留存页面原文, 和这份快照**最后一次观测**的时刻 (快照取得时刻与它的
        ``snapshot_seen`` 里最晚的 ``seen_at`` 取晚者: 内容没变就是资料没变, 页面仍然有效); 没有留存、库不可用、出错都返回 ``None``.

        只读: 当前快照 (没被取代的) 及其 ``snapshot_seen`` 关联的页面里, 正文哈希非空且原文库里取得到的最新一份. **不设行数上限**:
        演员页每次取回的字节都可能不同, 资料不变时来源库只记哈希不存正文, 最新的若干行没有正文, 要往前找到真存了正文的那一行.
        """
        if self._pages is None:
            return None
        try:
            conn = await self.connection()
            async with conn.execute(
                "SELECT pf.page_sha256, s.fetched_at, "
                "(SELECT MAX(seen_at) FROM snapshot_seen WHERE snapshot_id = s.id) "
                "FROM snapshots s JOIN page_fetches pf ON pf.snapshot_id = s.id "
                "WHERE s.subject_kind = ? AND s.subject_key = ? AND s.site_key = ? AND s.detail_url = ? "
                "AND s.superseded_by IS NULL AND pf.superseded_by IS NULL AND pf.truncated = 0 "
                "AND pf.page_sha256 IS NOT NULL ORDER BY pf.fetched_at DESC, pf.id DESC",
                (subject_kind, subject_key, site_key, normalize_detail_url(detail_url)),
            ) as cur:
                rows = [(str(r[0]), str(r[1]), str(r[2]) if r[2] else None) for r in await cur.fetchall()]
            for sha, fetched_at, seen_at in rows:
                body = await self._pages.get(sha)
                if body is not None:
                    observed = max(datetime.fromisoformat(t) for t in (fetched_at, seen_at) if t)
                    return body, observed
            failures.ok("sources_read")  # (fork)
        except DatabaseUnavailable:
            return None
        except Exception as exc:
            failures.note("sources_read", "来源库一直读不出", exc)  # (fork)
            logger.error("sources stored page lookup failed", subject_key=subject_key, site=site_key, exc_info=True)
        return None

    async def pages_after(self, *, subject_kind: str, site_key: str, after: int) -> list[tuple[int, str, str]] | None:
        """(fork) 编号大于 ``after`` 的当前快照里存着正文的详情页 ``(快照编号, 对象键, 正文哈希)``, 同一对象新的在前; 库不可用或读不到 (锁住、IO 错误等) 时 ``None``."""
        if self._pages is None:
            return None
        try:
            conn = await self.connection()
            async with conn.execute(
                "SELECT s.id, s.subject_key, pf.page_sha256 FROM snapshots s JOIN page_fetches pf ON pf.snapshot_id = s.id "
                "WHERE s.subject_kind = ? AND s.site_key = ? AND s.id > ? AND s.superseded_by IS NULL "
                "AND pf.superseded_by IS NULL AND pf.truncated = 0 AND pf.page_sha256 IS NOT NULL "
                "AND pf.body_stored IS NOT 0 ORDER BY pf.fetched_at DESC, pf.id DESC",
                (subject_kind, site_key, after),
            ) as cur:
                return [(int(r[0]), str(r[1]), str(r[2])) for r in await cur.fetchall()]
        except DatabaseUnavailable:
            return None
        except sqlite3.Error as exc:  # (fork) Q413
            failures.note("sources_read", "来源库一直读不出", exc)
            logger.error("sources pages-after lookup failed", site=site_key, exc_info=True)
            return None

    async def subjects_with_stored_page(self, *, subject_kind: str, site_key: str) -> set[str] | None:
        """(fork) 某站当前快照里存着详情页正文的对象键 (只记了哈希的不算); 来源库或原文库不可用时 ``None`` (分不清有没有存)."""
        if self._pages is None:
            return None
        try:
            conn = await self.connection()
            async with conn.execute(
                "SELECT DISTINCT s.subject_key FROM snapshots s JOIN page_fetches pf ON pf.snapshot_id = s.id "
                "WHERE s.subject_kind = ? AND s.site_key = ? AND s.superseded_by IS NULL AND pf.superseded_by IS NULL "
                "AND pf.truncated = 0 AND pf.page_sha256 IS NOT NULL AND pf.body_stored IS NOT 0",
                (subject_kind, site_key),
            ) as cur:
                return {str(row[0]) for row in await cur.fetchall()}
        except DatabaseUnavailable:
            return None

    async def missed_with_pages(self, site_key: str) -> list[tuple[int | None, str]]:
        """(fork) 某站最近一次尝试是「没有这部片」但取到过存档原始页 (快照里有东西却不是本片详情页)、至今没有快照的
        ``(影片条目 id, 番号)``; 很多尝试没记条目 id, 那时只能按番号认."""
        conn = await self.connection()
        async with conn.execute(
            f"SELECT DISTINCT attempt_id FROM {PAGE_FETCHES} WHERE attempt_id IS NOT NULL AND url LIKE '%id!_/%' ESCAPE '!'"
        ) as cursor:
            with_page = {row[0] for row in await cursor.fetchall()}
        async with conn.execute(
            f"SELECT subject_key FROM {SNAPSHOTS} WHERE subject_kind = 'movie' AND site_key = ? AND superseded_by IS NULL",
            (site_key,),
        ) as cursor:
            seen = {str(row[0]).upper() for row in await cursor.fetchall()}
        async with conn.execute(
            f"SELECT id, subject_key, metadata_id, reason FROM {FETCH_ATTEMPTS} WHERE subject_kind = 'movie' "
            "AND site_key = ? AND superseded_by IS NULL ORDER BY fetched_at DESC, id DESC",
            (site_key,),
        ) as cursor:
            attempts = await cursor.fetchall()
        missed: list[tuple[int | None, str]] = []
        for attempt_id, key, metadata_id, reason in attempts:
            if str(key).upper() in seen:
                continue
            seen.add(str(key).upper())  # 只看最近一次
            if reason == "not_found" and attempt_id in with_page:
                missed.append((metadata_id, str(key)))
        return missed

    async def latest_missed(self, site_key: str) -> list[tuple[int | None, str]]:
        """(fork) 某站最近一次尝试是「没有这部片」(``miss``)、且至今没有现行快照的 ``(影片条目 id, 番号)``."""
        conn = await self.connection()
        async with conn.execute(
            f"SELECT subject_key FROM {SNAPSHOTS} WHERE subject_kind = 'movie' AND site_key = ? AND superseded_by IS NULL",
            (site_key,),
        ) as cursor:
            seen = {str(row[0]).upper() for row in await cursor.fetchall()}
        async with conn.execute(
            f"SELECT subject_key, metadata_id, outcome FROM {FETCH_ATTEMPTS} WHERE subject_kind = 'movie' "
            "AND site_key = ? AND superseded_by IS NULL ORDER BY fetched_at DESC, id DESC",
            (site_key,),
        ) as cursor:
            attempts = await cursor.fetchall()
        missed: list[tuple[int | None, str]] = []
        for key, metadata_id, outcome in attempts:
            if str(key).upper() in seen:
                continue
            seen.add(str(key).upper())  # 只看最近一次
            if outcome == "miss":
                missed.append((metadata_id, str(key)))
        return missed

    async def _movie_rows(
        self,
        column: str,
        values: Sequence[Any],
        owners: Mapping[int, str] | None = None,
    ) -> list[tuple[Any, Any, str, tuple[str, int], bytes, str, str]]:
        """``column`` (``metadata_id`` / ``subject_key``) 在 ``values`` 里的影片当前快照: ``(值, metadata_id, 站点键, (抓取时间, id), 正文, 详情页网址, 写入来源)``.

        (fork, Q544) ``owners`` (``metadata_id`` -> 番号): 按 ``metadata_id`` 认归属时番号也要对得上. 影片编号会复用 (删掉最大号的片后新片拿到同一编号),
        不核对的话新片读到旧片的快照."""
        out: list[tuple[Any, Any, str, tuple[str, int], bytes, str, str]] = []
        conn = await self.connection()
        for start in range(0, len(values), 500):
            chunk = list(values[start : start + 500])
            marks = ",".join("?" * len(chunk))
            async with conn.execute(
                f"SELECT id, {column}, metadata_id, site_key, fetched_at, payload, detail_url, source, subject_key FROM {SNAPSHOTS} "
                f"WHERE subject_kind = 'movie' AND superseded_by IS NULL AND {column} IN ({marks})",
                chunk,
            ) as cur:
                rows = await cur.fetchall()
            out.extend(
                (v, mid, str(site), (str(at), int(rid)), blob, str(url or ""), str(source or ""))
                for rid, v, mid, site, at, blob, url, source, key in rows
                if owners is None or str(key).upper() == owners[int(v)].upper()
            )
        return out

    async def movie_snapshot_versions(
        self, metadata_id: int | None, number: str, *, by_number: bool = True
    ) -> list[SnapshotVersion]:
        """(fork) 这部片在来源库的全部快照行 (含已被取代的); 归属口径同 ``current_movie_raw``."""
        out: dict[int, SnapshotVersion] = {}
        conn = await self.connection()
        queries: list[tuple[str, list[Any]]] = []
        if metadata_id is not None:
            # (fork, Q544) 番号也要对得上: 编号会复用
            queries.append(("metadata_id = ? AND upper(subject_key) = ?", [metadata_id, number.upper()]))
        if by_number:
            numbers = list(dict.fromkeys([number, number.upper()]))
            marks = ",".join("?" * len(numbers))
            queries.append((f"subject_key IN ({marks})", numbers))
        for where, params in queries:
            async with conn.execute(
                f"SELECT id, metadata_id, site_key, payload_sha256, payload, superseded_by FROM {SNAPSHOTS} "
                f"WHERE subject_kind = 'movie' AND {where}",
                params,
            ) as cur:
                for rid, mid, site, sha, blob, superseded in await cur.fetchall():
                    if mid is None or metadata_id is None or int(mid) == metadata_id:
                        out[int(rid)] = SnapshotVersion(int(rid), str(site), str(sha), superseded is None, blob)
        return list(out.values())

    async def movie_snapshot_hashes(self) -> set[str]:
        """(fork) 来源库里全部影片快照的哈希 (含已被取代的); 第二层自检用."""
        conn = await self.connection()
        async with conn.execute(f"SELECT payload_sha256 FROM {SNAPSHOTS} WHERE subject_kind = 'movie'") as cur:
            return {str(row[0]) for row in await cur.fetchall()}

    async def multi_page_movie_snapshots(self, site: str) -> list[tuple[int | None, str]]:
        """(fork) 现行快照存了两页以上原页的影片 (某一来源站): ``(metadata_id, 番号)``."""
        conn = await self.connection()
        async with conn.execute(
            f"SELECT s.metadata_id, s.subject_key FROM {SNAPSHOTS} s WHERE s.subject_kind = 'movie' AND s.site_key = ? "
            f"AND s.superseded_by IS NULL AND (SELECT COUNT(DISTINCT p.url) FROM {PAGE_FETCHES} p "
            "WHERE p.snapshot_id = s.id AND +p.superseded_by IS NULL) > 1",
            [site],
        ) as cur:
            return [(None if mid is None else int(mid), str(number)) for mid, number in await cur.fetchall()]

    async def current_movie_raw(
        self,
        metadata_id: int | None,
        number: str,
        *,
        by_number: bool = True,
        prefer_urls: Mapping[str, str] | None = None,
        reparsed: dict[str, list[dict[str, Any]]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """这部片各站的当前快照原文 (只读, 不写): ``{站点键: 快照内容}``, 供离线重算 (``RECOMPUTE``) 当沙盒里的快照.

        取法同 ``movie_actor_credits``: 按 ``metadata_id`` 查到的, 加上按番号 (``subject_key``) 查到、且 ``metadata_id`` 为空或就是这部片的
        (早期写入没有记 ``metadata_id``); 同一个站键有多行 (不同详情页) 时取抓取时间最晚的 (再按 id). 只取当前行 (``superseded_by`` 为空).
        ``by_number=False`` (同号有多个条目时) 只取明确记着这部片 ``metadata_id`` 的行, 忽略没有归属的按番号行 (可能是兄弟条目的).
        (fork) ``prefer_urls`` (站点键 -> 详情页网址, 取自库里 ``raw`` 里这部片现用的那一页): 同一个站键有多行时, 详情页与它一致的那一行先于「抓取时间最晚」
        的行. 一致性核对把选错片的站改取了另一页后, 错的那页内容变了重新抓到也不会让下次离线重算又拿到错片 (原始观测照留, 只是不当这部片的快照).
        (fork) 给了 ``reparsed`` 时, 「取到的那一行是用存着的原页重新解析出来的」(``source = reparse``) 的站填入它取代掉的旧内容
        (往回取到第一份不是重新解析出来的为止).
        内容是第一层记下的快照 (已去掉 ``_`` 开头的内部标记); 标记由调用方从库里的 ``raw`` 叠加. 库不可用时抛 ``DatabaseUnavailable``.
        """
        latest: dict[str, tuple[tuple[int, str, int], bytes, str]] = {}
        wanted = {site: normalize_detail_url(url) for site, url in (prefer_urls or {}).items() if url}

        def offer(site: str, order: tuple[str, int], blob: bytes, url: str, source: str) -> None:
            rank = (1 if wanted.get(site) and url == wanted[site] else 0, *order)
            if site not in latest or rank > latest[site][0]:
                latest[site] = (rank, blob, source)

        if metadata_id is not None:
            for _, _, site, order, blob, url, source in await self._movie_rows(
                "metadata_id", [metadata_id], owners={metadata_id: number}
            ):
                offer(site, order, blob, url, source)
        if by_number:
            for _, mid, site, order, blob, url, source in await self._movie_rows(
                "subject_key", list(dict.fromkeys([number, number.upper()]))
            ):
                if mid is None or metadata_id is None or int(mid) == metadata_id:
                    offer(site, order, blob, url, source)
        if reparsed is not None:
            for site, (rank, _, source) in latest.items():
                if source == REPARSE_SOURCE:
                    reparsed[site] = await self._replaced_payloads(rank[2])
        return {site: decode_payload(blob) for site, (_, blob, _) in sorted(latest.items())}

    async def _replaced_payloads(self, snapshot_id: int) -> list[dict[str, Any]]:
        """(fork) 重新解析出来的影片快照 ``snapshot_id`` 取代掉的旧内容, 由近到远, 到第一份不是重新解析出来的为止."""
        conn = await self.connection()
        async with conn.execute(
            f"SELECT s.id, s.superseded_by, s.source, s.payload, s.metadata_id, w.metadata_id FROM {SNAPSHOTS} w, {SNAPSHOTS} s "
            "WHERE w.id = ? AND s.subject_kind = 'movie' AND s.subject_key = w.subject_key AND s.site_key = w.site_key",
            [snapshot_id],
        ) as cur:
            # (fork) 一行可能取代了不止一行: 优先同归属的前驱, 其次没归属的
            replaced: dict[int, tuple[int, str, bytes]] = {}
            ranks: dict[int, int] = {}
            for rid, by, source, blob, mid, own in await cur.fetchall():
                if not by:
                    continue
                rank = 2 if mid == own else 1 if mid is None else 0
                if rank >= ranks.get(int(by), 0):
                    ranks[int(by)] = rank
                    replaced[int(by)] = (int(rid), str(source or ""), blob)
        out: list[dict[str, Any]] = []
        while snapshot_id in replaced:
            snapshot_id, source, blob = replaced.pop(snapshot_id)
            out.append(decode_payload(blob))
            if source != REPARSE_SOURCE:
                break
        return out

    async def movie_actor_credits(
        self, films: Mapping[int, str]
    ) -> dict[int, dict[str, tuple[tuple[str, str | None], ...]]]:
        """这些影片 (``{metadata_id: 番号}``), 各站最新快照署名里的演员: ``{metadata_id: {站点键: ((名字, 性别), ...)}}`` (只读, 不写).

        每部片按站合并两类行: 按 ``metadata_id`` 查到的, 加上按番号 (``subject_key``) 查到、且 ``metadata_id`` 为空或就是这部片的
        (早期写入没有记 ``metadata_id``; 有的站带、有的站不带也都取到); 同一个站有多行时取抓取时间最晚的 (再按 id). 只取当前行
        (``superseded_by`` 为空); 没有 ``actors`` 的快照不出现. 库不可用时抛 ``DatabaseUnavailable`` (调用方决定怎么办).
        """
        latest: dict[tuple[int, str], tuple[tuple[str, int], bytes]] = {}

        def offer(film: int, site: str, order: tuple[str, int], blob: bytes) -> None:
            if (film, site) not in latest or order > latest[film, site][0]:
                latest[film, site] = (order, blob)

        for film, _, site, order, blob, _url, _source in await self._movie_rows(
            "metadata_id", sorted(films), owners=films
        ):
            offer(int(film), site, order, blob)
        by_number: dict[str, list[int]] = {}
        for film, number in films.items():
            by_number.setdefault(number, []).append(film)
        for number, mid, site, order, blob, _url, _source in await self._movie_rows("subject_key", sorted(by_number)):
            for film in by_number[number]:
                if mid is None or int(mid) == film:
                    offer(film, site, order, blob)
        out: dict[int, dict[str, tuple[tuple[str, str | None], ...]]] = {}
        for (film, site), (_, blob) in latest.items():
            actors = decode_payload(blob).get("actors")
            if not isinstance(actors, list):
                continue
            credited: list[tuple[str, str | None]] = []
            for actor in actors:
                name = actor.get("name") if isinstance(actor, Mapping) else actor
                if name:
                    gender = actor.get("gender") if isinstance(actor, Mapping) else None
                    credited.append((str(name), str(gender) if gender else None))
            if credited:
                out.setdefault(film, {})[site] = tuple(credited)
        return out

    @staticmethod
    async def _append_resource_row(conn: aiosqlite.Connection, row: Mapping[str, Any]) -> int:
        """持着写入锁追加一行, 不提交 (调用方提交 / 回滚)."""
        values = row["values"]
        return await ao.append_row(
            conn,
            RESOURCE_FETCHES,
            values,
            key={"url": values["url"], "method": values["method"]},
            source=row["source"],
            decided_by=row["decided_by"],
            note=row["note"],
            commit=False,
        )

    @classmethod
    async def _append_resource_fetch(cls, conn: aiosqlite.Connection, row: Mapping[str, Any]) -> int:
        """持着写入锁写一行并提交 (失败回滚后抛)."""
        try:
            row_id = await cls._append_resource_row(conn, row)
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        return row_id

    def _enqueue_resource_fetch(self, row: dict[str, Any]) -> None:
        if len(self._pending) >= PENDING_RESOURCE_FETCHES_MAX:
            self._dropped += 1
            if self._dropped == 1:
                logger.error(
                    "sources resource fetch queue full, dropping records",
                    limit=PENDING_RESOURCE_FETCHES_MAX,
                    url=row["values"]["url"],
                )
            return
        self._pending.append(row)
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.get_running_loop().create_task(self._drain_resource_fetches())

    async def _drain_resource_fetches(self) -> None:
        """后台补写队列: 每次拿锁只写一批 (``RESOURCE_FETCH_BATCH`` 行一个事务), 批与批之间放锁让别的写入 (清理 / 回填 / 新观测) 插进来.

        一批整体失败时回滚, 改成逐行各自提交 (一行坏不连累其余). 库打不开时清队列前先记 error, 写明丢了几条.
        """
        try:
            while self._pending:
                conn = await self.connection()
                async with self._lock:
                    batch = [self._pending.popleft() for _ in range(min(RESOURCE_FETCH_BATCH, len(self._pending)))]
                    await self._write_resource_batch(conn, batch)
                await asyncio.sleep(0)  # 放锁后让等着的写入先拿到
            failures.ok("resource_queue")  # (fork)
        except DatabaseUnavailable as exc:
            lost = len(self._pending)
            self._pending.clear()
            logger.error("sources db unavailable: queued resource fetch records dropped", dropped=lost, error=str(exc))
            failures.lost("resource_fetch", _FETCH_LOST, exc, count=max(lost, 1))  # (fork)
        except Exception as exc:
            logger.error("sources resource fetch queue drain failed", pending=len(self._pending), exc_info=True)
            failures.note("resource_queue", "下载观测的后台补写一直出错", exc)  # (fork)
        finally:
            if self._dropped:
                logger.error("sources resource fetch queue overflowed: records dropped", dropped=self._dropped)
                self._dropped = 0

    async def _write_resource_batch(self, conn: aiosqlite.Connection, batch: Sequence[Mapping[str, Any]]) -> None:
        """持着写入锁写一批: 先一个事务; 失败回滚后逐行各自提交, 坏行只记 error."""
        try:
            for row in batch:
                await self._append_resource_row(conn, row)
            await conn.commit()
            return
        except Exception:
            await conn.rollback()
        for row in batch:
            try:
                await self._append_resource_fetch(conn, row)
            except Exception as exc:
                logger.error(
                    "sources resource fetch record failed",
                    url=row["values"]["url"],
                    outcome=row["values"]["outcome"],
                    exc_info=True,
                )
                failures.lost("resource_fetch", _FETCH_LOST, exc)  # (fork)

    async def flush(self) -> None:
        """等排队的下载记录补写完 (关闭前、测试里用)."""
        while self._drain_task is not None and not self._drain_task.done():
            await asyncio.shield(self._drain_task)
        if self._pending:  # 队列里有行但没有在跑的补写任务 (任务出错退出): 再起一次
            self._drain_task = asyncio.get_running_loop().create_task(self._drain_resource_fetches())
            await asyncio.shield(self._drain_task)

    async def _store_pages(
        self, pages: Sequence[CapturedPage], *, keep_body: bool = True
    ) -> tuple[list[str | None], list[str | None]]:
        """页面原文放进原文库 (一个事务). 返回 ``(各页的正文 sha256, 其中真存进原文库的 sha256)``; 超限没截下正文的为 ``None``.

        ``keep_body = False`` (内容没变、只写 ``snapshot_seen`` 的那次观测) 只算哈希, 不存正文: 原文库不因同一份内容反复刷新而增长.
        """
        usable = [p for p in pages if not p.truncated and p.body]
        if keep_body and self._pages is not None and usable:
            try:
                stored = iter(await self._pages.put_many([(p.body, p.content_type) for p in usable]))
            except DatabaseUnavailable as exc:
                # 原文库打不开 (坏库 / 冷却中): 降级. 页面只记元信息, 正文哈希记空 (库里没有这份正文), 快照照写, 并记一条 error
                logger.error("raw pages store unavailable: snapshots written without page bodies", error=str(exc))
                _fail_task_if_too_new(exc)  # (fork)
                failures.lost("raw_pages", "原文库打不开, 页面正文没存", exc, count=len(usable))  # (fork)
                return [None] * len(pages), [None] * len(pages)
            shas = [next(stored) if (not p.truncated and p.body) else None for p in pages]
            return shas, list(shas)
        hashes = await asyncio.to_thread(
            lambda: [None if p.truncated or not p.body else sha256_hex(p.body) for p in pages]
        )
        return hashes, [None] * len(pages)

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
        note: str | None = None,
        on_error: Callable[[Exception], None] | None = None,  # (fork) 写失败时告诉调用方 (回填按失败计)
        siblings: bool | None = None,  # (fork)
        unowned: list[int] | None = None,  # (fork)
    ) -> dict[str, str]:
        """一个对象 (一部片 / 一位演员) 的全部观测, 一个事务写完. 返回 ``{site_key: payload_sha256}`` (只含有快照的站).

        - 同键且哈希与当前行相同: 只写 ``snapshot_seen``; 内容不同: 追加新快照并取代旧行.
        - 空结果 (除番号外没有任何字段) 与 ``attempts`` (没找到 / 对不上 / 出错): 只写 ``fetch_attempts``, 不顶替.
        - 原文先放进原文库, 再写 ``page_fetches``.
        写失败记 error、计入告警并调 ``on_error``, 返回空字典, 不抛 (第一层是旁路, 不挡刮削).

        (fork) ``siblings``: 番号有没有别的影片条目. ``True`` 只比、只取代本片名下的行; ``False`` (只有这一部) 内容相同的没归属行认到
        本片名下; ``None`` (不知道) 照常比与取代没归属的行, 不认领. ``unowned``: 没带 ``metadata_id`` 时, 写下的 (没有同号片时还有
        又看到的) 没归属影片快照行 id 追加进去; 有同号片时只是又看到的存量行说不准是谁的, 不交出去 (提交成功后), 建好条目后交给 ``claim_movie_snapshots``.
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
                note=note,
                siblings=siblings,
                unowned=unowned,
            )
        except Exception as exc:
            if not isinstance(exc, DatabaseUnavailable):  # 打不开的库另有日志
                logger.error(
                    "sources record failed",
                    subject_kind=subject_kind,
                    subject_key=subject_key,
                    sites=[o.key for o in observations],
                    exc_info=True,
                )
            _fail_task_if_too_new(exc)  # (fork)
            failures.lost("sources_record", "来源库写不进, 站点快照没存下", exc)  # (fork)
            if on_error is not None:
                on_error(exc)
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
        note: str | None = None,
        siblings: bool | None = None,
        unowned: list[int] | None = None,
    ) -> dict[str, str]:
        written_unowned: list[int] = []  # (fork) 提交成功才交给调用方: 回滚后行 id 会被别的写入重用
        claimed: list[tuple[str, str, int]] = []  # (fork) 提交后记日志
        usable: list[SiteObservation] = []
        empties: list[SiteObservation] = []
        for obs in observations:
            (empties if is_empty_snapshot(obs.payload) else usable).append(obs)
        encoded = await asyncio.to_thread(lambda: [encode_payload(o.payload) for o in usable])
        conn = await self.connection()
        hashes: dict[str, str] = {}
        base = {"subject_kind": subject_kind, "subject_key": subject_key}
        ids = {"metadata_id": metadata_id, "actor_id": actor_id}

        async def write_pages(
            pages: Sequence[CapturedPage],
            shas: Sequence[str | None],
            stored: Sequence[str | None],
            *,
            dedup_snapshot: int | None = None,
            **link: int,
        ) -> None:
            for page, sha, kept in zip(pages, shas, stored, strict=True):
                detail = _origin_detail_json(page)
                if (
                    dedup_snapshot is not None
                    and kept is None
                    and await self._page_already_recorded(conn, dedup_snapshot, page, sha, detail)
                ):
                    continue
                native = page.origin_kind is not None  # 不是 HTTP 应答: 网址 (本机路径、r18dev://...) 原样写, 不打码
                await ao.append_row(
                    conn,
                    PAGE_FETCHES,
                    {
                        "snapshot_id": None,
                        "seen_id": None,
                        "attempt_id": None,
                        **link,
                        "method": page.method,
                        "url": page.url if native else redact_url(page.url),
                        "final_url": redact_url(page.final_url) if page.final_url else None,
                        "http_status": page.http_status,
                        "content_type": page.content_type,
                        "fetched_at": _iso(page.fetched_at),
                        "rendered": int(page.rendered),
                        "truncated": int(page.truncated),
                        "page_sha256": sha,
                        "size": None if page.truncated else len(page.body),
                        "origin_kind": page.origin_kind,
                        "origin_time": _iso(page.origin_time) if page.origin_time else None,
                        "origin_version": page.origin_version,
                        "origin_detail": detail,
                        "body_stored": int(kept is not None),
                        "exit": page.exit,  # (fork)
                    },
                    source=source,
                    decided_by=decided_by,
                    note=note,
                    commit=False,
                )

        async def write_attempt(
            key: str,
            outcome: str,
            reason: str | None,
            moment: datetime,
            pages: Sequence[CapturedPage],
            shas: Sequence[str | None],
            stored: Sequence[str | None],
            duration_ms: int | None,
            http_status: int | None = None,
            kept: Sequence[str | None] | None = None,
            own_note: str | None = None,  # (fork)
            exit_name: str | None = None,  # (fork)
        ) -> None:
            status = http_status if http_status is not None else _last_status(pages)
            if outcome == "miss" and status is not None and status >= 400 and status != 404:
                outcome = "http_error"
            elif outcome == "error" and reason == FailureReason.HTTP_ERROR.value:
                outcome = "http_error"  # ``SourceError(HTTP_ERROR)`` (其余 4xx / 5xx) 也记成 http_error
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
                    "page_shas": _json_list([s for s in (shas if kept is None else kept) if s]),
                    "duration_ms": duration_ms,
                    "exit": exit_name or next((p.exit for p in reversed(pages) if p.exit), None),  # (fork)
                },
                source=source,
                decided_by=decided_by,
                note=own_note or note,
                commit=False,
            )
            await write_pages(pages, shas, stored, attempt_id=attempt_id)

        async with self._lock:
            # 原文放进原文库也在锁内: 保留期清理持同一把锁删孤儿原文, 不会在「刚存好、行还没写」的空档里把它删掉.
            # 内容没变 (哈希与同键当前行相同, 只会写 snapshot_seen) 的观测不存正文, 只记页面元信息与正文哈希 (原文库不因反复刷新而增长).
            unchanged = await self._unchanged_ids(conn, usable, encoded, base, metadata_id, siblings)
            page_shas: dict[int, list[str | None]] = {}
            stored_shas: dict[int, list[str | None]] = {}
            for o in (*usable, *empties):
                page_shas[id(o)], stored_shas[id(o)] = await self._store_pages(
                    o.pages, keep_body=id(o) not in unchanged
                )
            attempt_shas = {id(a): await self._store_pages(a.pages) for a in attempts}
            try:
                for obs, (sha, blob) in zip(usable, encoded, strict=True):
                    shas = page_shas[id(obs)]
                    kept_shas = stored_shas[id(obs)]
                    detail_url = normalize_detail_url(obs.detail_url)
                    key = {**base, "site_key": obs.key, "detail_url": detail_url}
                    current, replaced = await self._current_of_owner(conn, key, metadata_id, siblings)  # (fork)
                    present = [s for s in kept_shas if s]  # 真存进原文库的; 只记元信息的不在其中
                    if current and (current[0]["payload_sha256"] == sha or _same_but_check_note(current[0], obs)):
                        sha = str(current[0]["payload_sha256"])  # (fork) 同一份内容记原来的哈希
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
                            note=note,
                            commit=False,
                        )
                        if subject_kind == "movie" and current[0]["metadata_id"] is None:  # (fork)
                            if metadata_id is None:
                                row_id = int(current[0]["id"])
                                # 有同号片时这行可能是旧片的, 不认给这次的新条目; (Q545) 同号两部同时首刮时不抢对方写下的行
                                if not siblings and self._first_rows.get(row_id, task_id) == task_id:
                                    written_unowned.append(row_id)
                            elif siblings is False:  # 番号只有这一部片: 又看到同一份内容, 归属补上
                                claimed += await self._claim(conn, metadata_id, [int(current[0]["id"])])
                        await write_pages(
                            obs.pages,
                            shas,
                            kept_shas,
                            dedup_snapshot=int(current[0]["id"]),
                            snapshot_id=int(current[0]["id"]),
                            seen_id=seen_id,
                        )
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
                            source=source,
                            decided_by=decided_by,
                            note=note,
                            commit=False,
                        )
                        if metadata_id is None:  # (fork, Q545) 交给了别的任务、还没认领的行是那部片的, 不取代
                            replaced = [i for i in replaced if self._first_rows.get(i, task_id) == task_id]
                        await conn.executemany(  # (fork) 只取代同一归属的行 (见 ``_current_of_owner``)
                            f"UPDATE {SNAPSHOTS} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                            [(ao.now_iso(), snapshot_id, old_id) for old_id in replaced],
                        )
                        if subject_kind == "movie" and metadata_id is None:  # (fork)
                            written_unowned.append(snapshot_id)
                        await write_pages(obs.pages, shas, kept_shas, snapshot_id=snapshot_id)
                    hashes[obs.key] = sha
                for obs in empties:
                    await write_attempt(
                        obs.key,
                        "empty",
                        None,
                        obs.fetched_at,
                        obs.pages,
                        page_shas[id(obs)],
                        stored_shas[id(obs)],
                        obs.duration_ms,
                    )
                for att in attempts:
                    await write_attempt(
                        att.key,
                        att.outcome,
                        att.reason,
                        att.fetched_at,
                        att.pages,
                        attempt_shas[id(att)][0],
                        attempt_shas[id(att)][1],
                        att.duration_ms,
                        att.http_status,
                        attempt_shas[id(att)][1],
                        att.note,  # (fork)
                        att.exit,  # (fork)
                    )
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise
        if unowned is not None:
            unowned.extend(written_unowned)
            self._first_rows.update(dict.fromkeys(written_unowned, task_id))  # (fork, Q545)
        if metadata_id is not None:
            self._log_claimed(metadata_id, claimed)
        return hashes

    @staticmethod
    async def _claim(conn: aiosqlite.Connection, metadata_id: int, ids: Sequence[int]) -> list[tuple[str, str, int]]:
        """(fork) 给没归属的影片快照行补上归属 (不提交), 返回实际补上的 ``(番号, 站点键, 行 id)``. 只填空着的归属, 正文、页面与取代链都不动."""
        claimed: list[tuple[str, str, int]] = []
        for row_id in ids:
            async with conn.execute(
                f"UPDATE {SNAPSHOTS} SET metadata_id = ? WHERE id = ? AND metadata_id IS NULL AND subject_kind = 'movie' "
                "RETURNING subject_key, site_key",
                [metadata_id, row_id],
            ) as cur:
                claimed.extend([(str(number), str(site), row_id) for number, site in await cur.fetchall()])
        return claimed

    @staticmethod
    def _log_claimed(metadata_id: int, claimed: Sequence[tuple[str, str, int]]) -> None:
        for number, site, row_id in claimed:
            logger.info("sources snapshot claimed", number=number, site=site, snapshot=row_id, metadata_id=metadata_id)

    async def claim_movie_snapshots(self, metadata_id: int, ids: Sequence[int]) -> None:
        """(fork) 首刮时条目还没建, 来源库先写下了没归属的行: 建好条目后把这些行认到它名下 (``record_observations`` 的 ``unowned``).

        写失败记 error、计入告警, 不抛.
        """
        if not ids:
            return
        for row_id in ids:  # (fork, Q545)
            self._first_rows.pop(row_id, None)
        try:
            conn = await self.connection()
            async with self._lock:
                try:
                    claimed = await self._claim(conn, metadata_id, ids)
                    await conn.commit()
                except BaseException:
                    await conn.rollback()
                    raise
        except Exception as exc:
            logger.error("sources snapshot claim failed", metadata_id=metadata_id, exc_info=True)
            failures.lost("sources_record", "来源库写不进, 站点快照没记下归属", exc)
            return
        self._log_claimed(metadata_id, claimed)

    async def _unchanged_ids(
        self,
        conn: aiosqlite.Connection,
        usable: Sequence[SiteObservation],
        encoded: Sequence[tuple[str, bytes]],
        base: Mapping[str, str],
        metadata_id: int | None,
        siblings: bool | None,
    ) -> set[int]:
        """这一批里「内容没变、且原文库里已经有这份内容的正文」的观测 (``id(obs)``): 写进去的只会是 ``snapshot_seen``, 不再存正文.

        哈希与同键当前行 (或这一批里排在前面的同键观测) 相同才算内容没变; 但当前行及其所有 ``snapshot_seen`` 行都没存过正文
        (例如回填出来的行、或原文库当时不可用) 时, 这次照样存一份并把正文哈希记进这条 seen, 否则以后内容一直不变就永远存不下原文.
        """
        latest: dict[tuple[str, str], tuple[str, bool]] = {}
        out: set[int] = set()
        for obs, (sha, _blob) in zip(usable, encoded, strict=True):
            key = (obs.key, normalize_detail_url(obs.detail_url))
            if key not in latest:
                rows, _ = await self._current_of_owner(
                    conn, {**base, "site_key": key[0], "detail_url": key[1]}, metadata_id, siblings
                )
                latest[key] = (
                    (rows[0]["payload_sha256"], await self._has_stored_body(conn, rows[0])) if rows else ("", False)
                )
            prev_sha, has_body = latest[key]
            carries_body = any(not p.truncated and p.body for p in obs.pages)
            if prev_sha == sha and has_body:
                out.add(id(obs))
            latest[key] = (sha, (has_body if prev_sha == sha else False) or carries_body)
        return out

    @staticmethod
    async def _current_of_owner(
        conn: aiosqlite.Connection, key: Mapping[str, str], metadata_id: int | None, siblings: bool | None
    ) -> tuple[list[dict[str, Any]], list[int]]:
        """(fork) 同键当前行里, 这次写入该拿来比内容的行, 与内容变了时该取代的行 id.

        影片快照按归属分开: 别的片名下的行既不比也不取代. 本片还没有自己的行时拿没归属的行比, 内容变了连它一起取代;
        ``siblings`` 为真 (有同号片) 时没归属的行说不准是谁的, 带归属的写入不比也不取代它. 没带 ``metadata_id`` 的写入只看没归属的行.
        演员快照不分归属.
        """
        rows = await ao.current_rows(conn, SNAPSHOTS, key)
        if key["subject_kind"] != "movie":
            return rows, [int(r["id"]) for r in rows]
        own = [] if metadata_id is None else [r for r in rows if r["metadata_id"] == metadata_id]
        unowned = [] if siblings and metadata_id is not None else [r for r in rows if r["metadata_id"] is None]
        return own or unowned, [int(r["id"]) for r in (*own, *unowned)]

    @staticmethod
    async def _page_already_recorded(
        conn: aiosqlite.Connection, snapshot_id: int, page: CapturedPage, sha: str | None, origin_detail: str | None
    ) -> bool:
        """内容没变的那次观测里, 这个页面与这份快照同一页 (方法 + 网址) 的**最新一条**页面记录除抓取时间外完全相同 (``REPEATABLE_PAGE_ORIGINS`` 的来源才判).

        只与最新一条比: 来源版本 / 详情来回变 (V1 -> V2 -> V1) 时, 回到 V1 的那次要记, 否则这次观测与页面的关联丢了.
        相同才不再追加: 网址、状态码、类型、大小、正文哈希、来源种类 / 时间 / 版本 / 详情逐项一致. 没有正文哈希 (超限 / 没截到) 的页面照常记.
        """
        if page.origin_kind not in REPEATABLE_PAGE_ORIGINS or sha is None or page.truncated:
            return False
        async with conn.execute(
            f"SELECT final_url, http_status, content_type, page_sha256, size, origin_kind, origin_time, origin_version, "
            f"origin_detail FROM {PAGE_FETCHES} WHERE snapshot_id = ? AND method IS ? AND url = ? ORDER BY id DESC LIMIT 1",
            [snapshot_id, page.method, page.url],
        ) as cur:
            latest = await cur.fetchone()
        return latest is not None and tuple(latest) == (
            redact_url(page.final_url) if page.final_url else None,
            page.http_status,
            page.content_type,
            sha,
            len(page.body),
            page.origin_kind,
            _iso(page.origin_time) if page.origin_time else None,
            page.origin_version,
            origin_detail,
        )

    @staticmethod
    async def _has_stored_body(conn: aiosqlite.Connection, snapshot: Mapping[str, Any]) -> bool:
        """这条快照本身或它的任一 ``snapshot_seen`` 行记着存进原文库的正文哈希."""
        if snapshot["page_shas"]:
            return True
        async with conn.execute(
            f"SELECT 1 FROM {SNAPSHOT_SEEN} WHERE snapshot_id = ? AND page_shas IS NOT NULL AND page_shas <> '' LIMIT 1",
            [snapshot["id"]],
        ) as cur:
            return await cur.fetchone() is not None

    async def close(self) -> None:
        """关闭连接. 重复调用什么也不做; 关闭后再读写 (``connection()``) 抛 ``StoreClosedError``, 不会悄悄重新打开."""
        if self._closed:
            return
        try:
            try:
                await self.flush()
            except Exception as exc:  # (fork) 关闭照常, 但丢了要说
                logger.error("sources resource fetch flush on close failed", exc_info=True)
                failures.lost("resource_fetch", _FETCH_LOST, exc, count=max(len(self._pending), 1))
        finally:  # 被取消时也要关掉连接
            self._closed = True
            if self._conn is not None:
                conn, self._conn = self._conn, None
                await asyncio.shield(conn.close())
