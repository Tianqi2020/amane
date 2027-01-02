"""第一层的保留期清理: 唯一的删除路径. 可撤回: 先打回收包, 校验读回无误才从库里删.

规则 (``superseded_only``), 一行快照全部满足才清:

1. ``superseded_at`` 早于 (现在 - 保留期); 当前行 (没被取代的) 永不清. **``superseded_by = 0`` 的行也永不清** (回填产生: 链尾的
   归档行 "被取代为空", 它是这个站这部片仅有的最新一份, 没有后继可以顶它, 快照与下载记录都适用, ``purge_scope = all`` 也不例外). ``purge_scope = all`` 时当前行也可清
   (最后一次观测 -- 抓取或 ``snapshot_seen`` -- 早于保留期), 但下面两条照样生效.
2. 第二层 (``lineage.db``) 没在用: 当前行 (``superseded_by IS NULL``) 的 ``field_values.payload_sha256`` 与
   ``identity_site_verdicts.payload_sha256`` 引用到的哈希对应的快照不清. 用 ``file:...?mode=ro`` 普通只读连接读 (不加 immutable);
   **读不到或查询失败整次中止 (``PurgeAborted``), 不降级成只看时间**.
3. 测试模式开着 (含关了但账本里还有可撤回记录) 时不清 (``PurgeRefused``; 预览 ``blocked="test_mode"``). 清重复页面记录不受此限: 删的是内容完全相同的行, 与库里的文件和撤回无关.

一并清的: 这些快照自己的 ``snapshot_seen`` 与 ``page_fetches``; 之后不再被任何 ``page_fetches`` / ``snapshots.page_shas`` /
``snapshot_seen.page_shas`` 引用的原文 (``raw-pages.db``). ``fetch_attempts`` 本身不清.
(fork) ``fetch_attempts.page_shas`` 本身不算引用: 尝试取过的页面每页都有一条 ``page_fetches`` (``attempt_id``), 认页面记录; 尝试行不改,
清掉页面记录后它还列着哈希, 若照它算, 多次尝试共用的正文分几轮清完页面记录后就永远删不掉.
(fork) 「搜不到」留下的搜索页: 有自己的保留期 ``sources.miss_page_retention_days`` (默认 30 天, 0 = 不单独设, 沿用上面的保留期且不单独自动清).
条件全部满足才清: 页面是「搜不到」(``outcome = miss``) 尝试的**搜索页** (``is_search_url``) 记录; 那次尝试早于这一类的分界时刻; 同一对象同一站之后又有
更新的「搜不到」, 且那次**用同一个网址**取到并存下了正文的页面 (最新的一份永不清); 不是保留期内刚还原的. 同一次尝试里的详情页记录照旧保留,
``fetch_attempts`` 行 (含 ``page_shas``) 一个字不改. 设置不为 0 时这一类每天自动清一次 (``purge_miss_pages``, 不看 ``auto_purge``,
只删这类页面记录和随之无人引用的原文, 不碰快照、下载记录和别的孤儿原文; ``purge_log.scope = miss_pages``), 同样先打回收包、测试模式下不清.
``resource_fetches`` 同理按 (网址, 方法): 每个网址最新的一条 GET、最新的一条 HEAD 和最新的一条 PEEK (读尺寸, 当前行) 永不清 (``purge_scope = all`` 也不例外), 其余被取代、且取代时间早于保留期的旧行
进回收包一并清 (``purge_log.resource_fetches`` 记条数; 它不引用原文, 第二层也不引用它, 所以没有「在用」判断).
``purged_snapshots`` 每份被清的快照一行, ``purge_log`` 每次动作一行 (``purge`` / ``dedupe`` / ``restore`` / ``expire``), 都只追加.

回收包 ``data/archive/purged-<UTC 时间>.tar.zst`` (tar 外层 zstd, Python 3.14 标准库):

- ``manifest.json``: ``{format, schema_version, created_at, cutoff, scope, counts, rows: {表: [文件...]}, pages_index}``;
- ``rows/<表>-<序号>.jsonl``: 被清的行, 一行一个对象, 含原 ``id`` 与全部列; BLOB (``snapshots.payload``) 写成 ``{"$b64": "..."}``;
- ``pages/index.jsonl`` 与 ``pages/<sha256>.zst``: 被清的原文, 压缩态原样.

顺序: 持来源库写入锁 -> 算清单 -> 写 ``.part`` 包 -> 重新打开校验 (行数、行 id、每份原文逐个流式算哈希) -> 再读一次第二层
(清理期间出现新引用就整次中止) -> ``.part`` 落盘 (fsync) -> 改名成正式包 -> 一个事务里写 ``purge_log`` / ``purged_snapshots`` 并删行
(用 ``asyncio.shield`` 包住, 被取消也等它提交或回滚完) -> 删孤儿原文. 打包或校验失败什么也不删 (并删掉残留的 ``.part``).

**回收包的安全规则**: 改名成正式包之后, 任何异常都不删包; 只有回滚后确认 ``purge_log`` 里没有这个包名, 才删它 (``_discard_unlogged_package``).
数据已删而包没了 / 坏了, 是这个模块绝不允许的状态.

取舍: 打包 (读行、压缩、写盘、校验) 在写入锁里做, 清理期间 ``record_observations`` 会等锁. 不挪出锁, 是因为清单与删行之间不能有别的写入
改变「当前行 / 取代关系」, 否则包里的内容与实际删掉的会对不上; 代价是清理期间刮削的第一层写入排队 (只是等, 不丢).

还原把包里的行按原 id 插回 (``INSERT OR IGNORE``, 冲突的跳过并报告), 原文放回, 记一行 ``restore``; 逐个成员处理, 不把整个包读进内存.
插回的快照若原先是当前行 (``purge_scope = all`` 清过) 而同键现在已有当前行, 它还原成「被现在的当前行取代」的行, 同键永远只有一条当前行.
到期 (回收包超过 ``trash.retention_days``) 由维护任务真正删包, 记一行 ``expire``; ``retention_days = 0`` 不按时间到期.

残留对账: ``purge_log`` 里没有记录的 ``purged-*.tar.zst`` 只列出 (``list_unrecorded_packages``), 不自动删; 超过 24 小时的 ``.part``
(从没提交过, 数据还在库里) 由维护任务删并写日志; 原文库里没有任何行引用的孤儿原文不直接删, 并进下一次清理的清单跟着打包.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import sqlite3
import tarfile
from collections.abc import Awaitable, Callable, Coroutine, Generator, Iterable, Iterator, Sequence
from compression import zstd
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import structlog
from pydantic import BaseModel, Field

from .. import (
    failures,  # (fork)
    operator_context,  # (fork)
    task_issues,  # (fork)
)
from ..config.manager import SourcesPurgeScope
from ..lineage import append_only as ao
from ..utils.hashing import file_sha256
from . import purge_dedupe
from .purge_dedupe import PageDedupeExpectation, PageDedupeReport
from .safeopen import sqlite_uri
from .store import (
    FETCH_ATTEMPTS,
    PAGE_FETCHES,
    PURGE_LOG,
    PURGED_SNAPSHOTS,
    RESOURCE_FETCHES,
    SNAPSHOT_SEEN,
    SNAPSHOTS,
)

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
ACTION_DEDUPE = "dedupe"
"""清重复页面记录 (``sources/purge_dedupe.py``): 回收包、还原、到期与 ``purge`` 同一套."""
_PACKAGED_ACTIONS = (ACTION_PURGE, ACTION_DEDUPE)
"""留下回收包的动作 (能还原、会到期)."""
DECIDED_USER = "user"
DECIDED_AUTO = "auto"
BLOCKED_TEST_MODE = "test_mode"
SCOPE_MISS_PAGES = "miss_pages"
"""(fork) ``purge_log.scope``: 只清「搜不到」旧搜索页的那种清理."""

ROW_TABLES = (SNAPSHOTS, SNAPSHOT_SEEN, PAGE_FETCHES, RESOURCE_FETCHES)
"""进回收包的表 (按依赖顺序: 还原时先快照, 后指向它的行)."""

_IN_CHUNK = 400
_ROWS_PER_FILE = 2000
_PAGE_BATCH = 50
"""打包 / 还原时一批放几份原文 (压缩态, 单份至多约 5 MB), 控制内存."""
_ORPHAN_SCAN_BATCH = 5000
_STALE_PART_AGE = timedelta(hours=24)
_SAMPLE_LIMIT = 10
_SKIPPED_ID_LIMIT = 50
_AUTO_INTERVAL = timedelta(hours=24)
_PACKAGE_NAME = re.compile(r"^purged-[0-9A-Za-z_.-]+\.tar\.zst$")


class PurgeError(RuntimeError):
    """清理 / 还原不能继续 (基类)."""


class PurgeAborted(PurgeError):
    """依赖的东西读不到或校验没过, 整次中止, 没有删任何数据 (第二层读不到、回收包没打成 / 校验失败 / 包被改过)."""


class PurgePackageGone(PurgeAborted):
    """清理记录指向的回收包文件不在了."""


class PurgePathInvalid(PurgeAborted):
    """清理记录里的回收包路径不合法 (不是 ``purged-*.tar.zst`` 的纯文件名)."""


class PurgePackageCorrupt(PurgeAborted):
    """回收包读不出来或与清理时记下的哈希 / 清单对不上 (被改过或损坏)."""


class PurgeRefused(PurgeError):
    """按规则不让做 (测试模式开着、包已还原过 / 已到期)."""


class PurgeMismatch(PurgeRefused):
    """确认请求带的预览信息 (分界时刻、范围、快照数) 与后端重算的对不上: 预览之后数据或设置变了, 请重新预览."""


class PurgeNotFound(PurgeError):
    """没有这条清理记录."""


class PurgeSample(BaseModel):
    site_key: str
    subject_kind: str
    subject_key: str
    superseded_at: str | None = None


class PurgeExpectation(BaseModel):
    """确认清理时带回预览得到的数字, 后端按同一个分界时刻重算, 对不上就拒绝 (``PurgeMismatch``)."""

    cutoff: str = Field(description="预览返回的 ``cutoff``")
    scope: SourcesPurgeScope = Field(description="预览返回的 ``scope``")
    snapshots: int = Field(ge=0, description="预览返回的 ``snapshots``")
    resource_fetches: int = Field(ge=0, description="预览返回的 ``resource_fetches``")
    ids_digest: str = Field(
        description="预览返回的 ``ids_digest``: 待删快照 id、下载记录 id 与旧「搜不到」搜索页记录 id 集合的 sha256; 确认时按同一分界时刻重算再比一次, 对不上 409 (条数一样但换了一批行也能发现)"
    )
    retention_days: int = Field(
        ge=1, description="预览返回的 ``retention_days``: 清理记录里记预览时的保留期, 与分界时刻一致"
    )


class PurgeReport(BaseModel):
    """预览与执行共用的结果. 预览 (``dry_run``) 时 ``purge_id`` / ``archive_path`` 为空, 没改任何数据."""

    dry_run: bool
    cutoff: str
    retention_days: int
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
    ids_digest: str | None = Field(
        default=None,
        description="待删快照 id、下载记录 id 与旧「搜不到」搜索页记录 id 集合的 sha256 (预览给出, 确认请求带回; 确认时重算对不上就 409)",
    )
    pages_leftover: int = Field(default=0, description="行已删但原文没删成的条数 (原文留在原文库, 回收包里也有)")
    orphan_pages: int = Field(
        default=0, description="``pages`` 里没有被任何记录引用的孤儿原文条数 (崩溃遗留, 跟着这次一并打包)"
    )


class PurgePackage(BaseModel):
    """一次清理留下的回收包及其状态."""

    id: int
    created_at: str
    action: Literal["purge", "dedupe"] = Field(default="purge", description="purge 保留期清理 / dedupe 清重复页面记录")
    status: Literal["available", "restored", "expired", "missing"] = Field(
        description="available 可还原 / restored 已还原 / expired 已到期删除 / missing 包文件不在了"
    )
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
    resource_fetches: int = 0
    skipped: int = Field(default=0, description="行 id 已存在而跳过的条数 (含原文已在库里的)")
    skipped_ids: dict[str, list[int]] = Field(default_factory=dict, description="跳过的行 id, 每张表最多列 50 个")
    skipped_missing_snapshot: int = Field(
        default=0, description="``skipped`` 里因所属快照已不在而没插回的页面记录数 (只出现在重复页面记录的包)"
    )
    superseded_on_restore: list[int] = Field(
        default_factory=list,
        description="还原时同键已有当前行, 因而还原成「被现在的当前行取代」的快照 id (原先是当前行, 见 ``purge_scope = all``)",
    )


class ExpireReport(BaseModel):
    expired: int = 0
    failed: list[str] = Field(default_factory=list)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def is_search_url(url: str) -> bool:
    """(fork) 搜索 / 查询接口的网址 (详情页一律不算)."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/").lower()
    return "search" in path or path.endswith("/wayback/available") or (path.endswith("/works") and "q=" in parts.query)


def cutoff_for(now: datetime, retention_days: int) -> datetime:
    """保留期的分界时刻: ``now`` 往前 ``retention_days`` 天."""
    return now - timedelta(days=retention_days)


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
    uri = sqlite_uri(path, "ro")  # (fork) Q412: UNC 数据目录不能用 ``as_uri()``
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


async def delete_by_ids(conn: aiosqlite.Connection, tables: Iterable[tuple[str, Sequence[int]]]) -> None:
    """按行 id 分批删 (不提交, 事务归调用方)."""
    for table, ids in tables:
        for chunk in _chunks(ids):
            await conn.execute(f"DELETE FROM {ao._ident(table)} WHERE id IN ({_marks(len(chunk))})", list(chunk))


class _Plan:
    def __init__(self) -> None:
        self.snapshot_ids: list[int] = []
        self.snapshot_shas: set[str] = set()
        self.seen_ids: list[int] = []
        self.page_fetch_ids: list[int] = []
        self.miss_page_ids: list[int] = []  # (fork) ``page_fetch_ids`` 里旧「搜不到」搜索页那部分
        self.resource_fetch_ids: list[int] = []
        self.page_shas: list[str] = []
        self.orphan_pages = 0
        self.page_bytes = 0
        self.snapshot_bytes = 0
        self.kept_in_use = 0
        self.kept_in_use_hashes = 0
        self.samples: list[PurgeSample] = []

    @property
    def total_bytes(self) -> int:
        return self.snapshot_bytes + self.page_bytes

    def ids_digest(self) -> str:
        """待删快照 id、下载记录 id 与旧搜索页记录 id 集合 (排序后) 的 sha256: 确认请求靠它发现「条数没变、行换了一批」."""
        blob = json.dumps(
            {
                "snapshots": sorted(self.snapshot_ids),
                "resource_fetches": sorted(self.resource_fetch_ids),
                "miss_pages": sorted(self.miss_page_ids),  # (fork) 它们不随快照走, 单独核对
            },
            separators=(",", ":"),
        )
        return hashlib.sha256(blob.encode("ascii")).hexdigest()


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
        self._last_miss_auto: datetime | None = None  # (fork)
        self._inflight: set[str] = set()
        """正在打包 / 提交的包文件名 (``.part`` 之前的正式名): 对账时不当成残留."""

    def _lineage(self) -> Path:
        source = self._lineage_path
        return source if isinstance(source, Path) else source()

    def _archive(self) -> Path:
        source = self._archive_dir
        return source if isinstance(source, Path) else source()

    # ---- 清单 ----

    async def _referenced_among(
        self,
        conn: aiosqlite.Connection,
        shas: Sequence[str],
        *,
        doomed_snapshots: str,
        doomed_seen: str,
        doomed_page_fetches: str,
    ) -> set[str]:
        """``shas`` 里仍被「不在清单里的」行引用的那些 (``page_fetches`` / 快照 / ``snapshot_seen``). 全部用 SQL (``json_each``) 在库里算,
        不把整张表读进内存; ``doomed_*`` 是清单里各表行 id 的 JSON 数组."""
        params = {
            "c": json.dumps(list(shas)),
            "pf": doomed_page_fetches,
            "sn": doomed_snapshots,
            "se": doomed_seen,
        }
        queries = (
            (
                f"SELECT DISTINCT page_sha256 FROM {PAGE_FETCHES} WHERE page_sha256 IN (SELECT value FROM json_each(:c)) "
                "AND id NOT IN (SELECT value FROM json_each(:pf))",
                ("c", "pf"),
            ),
            (
                f"SELECT DISTINCT j.value FROM {SNAPSHOTS} s, json_each(s.page_shas) j WHERE s.page_shas IS NOT NULL "
                "AND s.id NOT IN (SELECT value FROM json_each(:sn)) AND j.value IN (SELECT value FROM json_each(:c))",
                ("c", "sn"),
            ),
            (
                f"SELECT DISTINCT j.value FROM {SNAPSHOT_SEEN} s, json_each(s.page_shas) j WHERE s.page_shas IS NOT NULL "
                "AND s.id NOT IN (SELECT value FROM json_each(:se)) AND j.value IN (SELECT value FROM json_each(:c))",
                ("c", "se"),
            ),
        )
        found: set[str] = set()
        for sql, names in queries:
            async with conn.execute(sql, {name: params[name] for name in names}) as cur:
                found.update(str(r[0]) for r in await cur.fetchall() if r[0])
        return found

    async def _stale_search_pages(self, conn: aiosqlite.Connection, *, cutoff: datetime) -> list[tuple[int, str]]:
        """(fork) 被更新的「搜不到」顶掉、且早于 ``cutoff`` 的旧搜索页: ``[(页面记录 id, 原文哈希)]``.

        顶掉它的必须是同一对象同一站、用**同一个网址**取到并存下了正文的更新的「搜不到」; 只有别的网址、没有页面或正文没存下的新尝试不算."""
        cut = _iso(cutoff)
        search_fetches: list[tuple[int, str]] = []
        async with conn.execute(
            f"SELECT p.id, p.url, p.page_sha256 FROM {PAGE_FETCHES} p "
            f"JOIN {FETCH_ATTEMPTS} a ON a.id = p.attempt_id "
            "WHERE p.snapshot_id IS NULL AND a.outcome = 'miss' AND a.fetched_at < ? "
            "AND (p.restored_at IS NULL OR p.restored_at < ?) AND EXISTS ("  # 还原回来的同样豁免
            f"SELECT 1 FROM {FETCH_ATTEMPTS} b JOIN {PAGE_FETCHES} q ON q.attempt_id = b.id "
            "WHERE b.subject_kind = a.subject_kind AND b.subject_key = a.subject_key "
            "AND b.site_key = a.site_key AND b.outcome = 'miss' AND (b.fetched_at, b.id) > (a.fetched_at, a.id) "
            "AND q.url = p.url AND q.page_sha256 IS NOT NULL AND q.body_stored IS NOT 0) "
            "ORDER BY p.id",
            [cut, cut],
        ) as cur:
            for pf_id, url, sha in await cur.fetchall():
                if is_search_url(url or ""):
                    search_fetches.append((int(pf_id), sha or ""))
        return search_fetches

    async def _plan_miss_pages(self, conn: aiosqlite.Connection, *, cutoff: datetime) -> _Plan:
        """(fork) 只含「搜不到」旧搜索页的清单. 不读第二层 (它只引用快照), 不带别的孤儿原文."""
        plan = _Plan()
        fetches = await self._stale_search_pages(conn, cutoff=cutoff)
        if fetches:
            plan.miss_page_ids = [pf_id for pf_id, _ in fetches]
            plan.page_fetch_ids = list(plan.miss_page_ids)
            await self._plan_pages(conn, plan, {sha for _, sha in fetches if sha}, sweep_orphans=False)
        return plan

    async def _plan(
        self,
        conn: aiosqlite.Connection,
        *,
        cutoff: datetime,
        scope: SourcesPurgeScope,
        with_pages: bool = True,
        miss_cutoff: datetime | None = None,  # (fork) 「搜不到」搜索页自己的分界时刻; None 沿用 ``cutoff``
    ) -> _Plan:
        referenced = await asyncio.to_thread(_read_lineage_shas, self._lineage())
        cut = _iso(cutoff)
        sql = (
            f"SELECT id, payload_sha256, site_key, subject_kind, subject_key, superseded_at, LENGTH(payload) FROM {SNAPSHOTS} "
            "WHERE ((superseded_at IS NOT NULL AND superseded_by IS NOT 0 AND superseded_at < ?)"
        )
        params: list[Any] = [cut]
        if scope is SourcesPurgeScope.ALL:
            sql += (
                " OR (superseded_at IS NULL AND superseded_by IS NULL AND MAX(fetched_at, COALESCE("
                f"(SELECT MAX(seen_at) FROM {SNAPSHOT_SEEN} WHERE snapshot_id = {SNAPSHOTS}.id), '')) < ?)"
            )
            params.append(cut)
        # 还原出来的行在保留期内豁免 (``restored_at`` 不早于分界), 否则刚还原就又被清
        sql += ") AND (restored_at IS NULL OR restored_at < ?) ORDER BY id"
        params.append(cut)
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
            plan.snapshot_shas.add(sha)
            plan.snapshot_bytes += int(size or 0)
            if len(plan.samples) < _SAMPLE_LIMIT:
                plan.samples.append(
                    PurgeSample(site_key=site_key, subject_kind=kind, subject_key=subject, superseded_at=superseded_at)
                )
        plan.kept_in_use_hashes = len(kept_hashes)
        # 下载记录: 只清被取代 (不是每个网址最新一条) 且取代时间早于分界的行; 当前行永不清.
        async with conn.execute(
            f"SELECT id FROM {RESOURCE_FETCHES} WHERE superseded_at IS NOT NULL AND superseded_by IS NOT 0 "
            "AND superseded_at < ? AND (restored_at IS NULL OR restored_at < ?) ORDER BY id",
            [cut, cut],
        ) as cur:
            plan.resource_fetch_ids = [int(r[0]) for r in await cur.fetchall()]
        # (fork) 被更新的「搜不到」顶掉的旧搜索页
        search_fetches = await self._stale_search_pages(conn, cutoff=miss_cutoff or cutoff)
        if not plan.snapshot_ids and not search_fetches:
            return plan
        plan.miss_page_ids = [pf_id for pf_id, _ in search_fetches]
        plan.page_fetch_ids.extend(plan.miss_page_ids)
        candidate_shas: set[str] = {sha for _, sha in search_fetches if sha}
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
        if not with_pages:  # 原文库文件还没建过 (预览不建它): 没有原文可清
            return plan
        await self._plan_pages(conn, plan, candidate_shas, sweep_orphans=True)
        return plan

    async def _plan_pages(
        self,
        conn: aiosqlite.Connection,
        plan: _Plan,
        candidate_shas: set[str],
        *,
        sweep_orphans: bool,
    ) -> None:
        """按清单里的行算出可一并清的原文, 写进 ``plan``."""
        doomed = {
            "doomed_snapshots": json.dumps(plan.snapshot_ids),
            "doomed_seen": json.dumps(plan.seen_ids),
            "doomed_page_fetches": json.dumps(plan.page_fetch_ids),
        }
        # 清单里的行引用的原文: 不再被清单外的任何行引用才一并清
        orphans: set[str] = set()
        for chunk in _chunks_of(sorted(candidate_shas), _ORPHAN_SCAN_BATCH):
            still = await self._referenced_among(conn, chunk, **doomed)
            orphans.update(sha for sha in chunk if sha not in still)
        # 孤儿原文 (崩溃遗留: 原文存下了, 行没写成): 不单独删, 并进这一次的清单跟着打包. 持着写入锁时没有「刚存好、行还没写」的原文.
        extra: set[str] = set()
        after: str | None = None
        while sweep_orphans:  # (fork)
            batch = await self._pages.list_shas(after, _ORPHAN_SCAN_BATCH)
            if not batch:
                break
            after = batch[-1]
            fresh = [sha for sha in batch if sha not in candidate_shas]
            if fresh:
                still = await self._referenced_among(conn, fresh, **doomed)
                extra.update(sha for sha in fresh if sha not in still)
        wanted = sorted(orphans | extra)
        sizes = await self._pages.stored_sizes(wanted)
        plan.page_shas = [sha for sha in wanted if sha in sizes]
        plan.orphan_pages = sum(1 for sha in plan.page_shas if sha in extra)
        plan.page_bytes = sum(sizes[sha] for sha in plan.page_shas)

    def _report(
        self,
        plan: _Plan,
        *,
        dry_run: bool,
        cutoff: datetime,
        days: int,
        scope: SourcesPurgeScope,
        blocked: str | None,
    ) -> PurgeReport:
        return PurgeReport(
            dry_run=dry_run,
            cutoff=_iso(cutoff),
            retention_days=days,
            scope=scope,
            blocked=blocked,
            snapshots=len(plan.snapshot_ids),
            seen=len(plan.seen_ids),
            page_fetches=len(plan.page_fetch_ids),
            pages=len(plan.page_shas),
            resource_fetches=len(plan.resource_fetch_ids),
            bytes=plan.total_bytes,
            ids_digest=plan.ids_digest(),
            kept_in_use=plan.kept_in_use,
            kept_in_use_hashes=plan.kept_in_use_hashes,
            samples=plan.samples,
            orphan_pages=plan.orphan_pages,
        )

    def _files_exist(self) -> tuple[bool, bool]:
        """``(来源库文件在不在, 原文库文件在不在)``."""
        return Path(self._store.path).is_file(), Path(self._pages.path).is_file()

    async def preview(self, *, retention_days: int, scope: SourcesPurgeScope, miss_page_days: int = 0) -> PurgeReport:
        """只读预览 (``dry_run``): 会清几行、几字节、哪些因第二层在用而保留; 不改任何数据, 不写包.

        来源库文件还不存在 (从没写过) 时直接给 0, 不建文件也不跑迁移; 原文库文件不存在时只是没有原文可清, 预览也不建它.
        """
        now = self._clock()
        cutoff = cutoff_for(now, retention_days)
        blocked = BLOCKED_TEST_MODE if await self._test_mode_active() else None
        sources_exists, pages_exist = await asyncio.to_thread(self._files_exist)
        if not sources_exists:
            return self._report(_Plan(), dry_run=True, cutoff=cutoff, days=retention_days, scope=scope, blocked=blocked)
        conn = await self._store.connection()
        plan = await self._plan(
            conn,
            cutoff=cutoff,
            scope=scope,
            with_pages=pages_exist,
            miss_cutoff=cutoff_for(now, miss_page_days) if miss_page_days > 0 else None,
        )
        return self._report(plan, dry_run=True, cutoff=cutoff, days=retention_days, scope=scope, blocked=blocked)

    # ---- 清理 ----

    @staticmethod
    def _confirmed_cutoff(expect: PurgeExpectation, computed: datetime, scope: SourcesPurgeScope) -> datetime:
        """确认请求按预览时的分界时刻执行 (「现在」往前推的分界时刻每秒都在变, 不能重算后比对); 不能比现在设置算出的更晚."""
        try:
            confirmed = datetime.fromisoformat(expect.cutoff)
        except ValueError as exc:
            raise PurgeMismatch(f"确认请求里的分界时刻不合法: {expect.cutoff}") from exc
        if confirmed.tzinfo is None:
            confirmed = confirmed.replace(tzinfo=UTC)
        if expect.scope is not scope:
            raise PurgeMismatch("清理范围与预览时不一样 (设置在预览之后改过), 请重新预览")
        if confirmed > computed:
            raise PurgeMismatch("预览的分界时刻比现在的保留期设置更晚 (设置在预览之后改过), 请重新预览")
        return confirmed

    async def purge(
        self,
        *,
        retention_days: int,
        scope: SourcesPurgeScope,
        dry_run: bool = False,
        decided_by: str = DECIDED_USER,
        expect: PurgeExpectation | None = None,
        miss_page_days: int = 0,  # (fork)
    ) -> PurgeReport:
        """清理; ``expect`` 给出时 (接口的确认请求) 按预览的分界时刻重算, 范围或快照数对不上抛 ``PurgeMismatch``, 什么也不删."""
        decided_by = operator_context.or_current(decided_by)  # (fork)
        if dry_run:
            return await self.preview(retention_days=retention_days, scope=scope, miss_page_days=miss_page_days)
        if await self._test_mode_active():
            raise PurgeRefused("测试模式开着, 不清理来源库历史")
        conn = await self._store.connection()
        # 打包 (读行、压缩、写盘、校验) 也在写入锁里做, 不挪出去: 清单与删行之间不能有别的写入改「当前行 / 取代关系」,
        # 否则包里的与实际删的对不上. 代价是清理期间第一层的写入排队等锁 (只是等, 不丢).
        async with self._store.write_lock:
            # 锁内再看一遍: 取锁期间测试模式可能刚被打开
            if await self._test_mode_active():
                raise PurgeRefused("测试模式开着, 不清理来源库历史")
            now = self._clock()
            cutoff = cutoff_for(now, retention_days)
            if expect is not None:
                cutoff = self._confirmed_cutoff(expect, cutoff, scope)
            miss_cutoff = None  # (fork) 确认请求按预览时的「现在」(分界时刻 + 保留期) 推算
            if miss_page_days > 0:
                previewed = cutoff + timedelta(days=expect.retention_days) if expect is not None else now
                miss_cutoff = cutoff_for(previewed, miss_page_days)
            plan = await self._plan(conn, cutoff=cutoff, scope=scope, miss_cutoff=miss_cutoff)
            if expect is not None and (
                len(plan.snapshot_ids) != expect.snapshots or len(plan.resource_fetch_ids) != expect.resource_fetches
            ):
                raise PurgeMismatch(
                    f"预览之后数据变了 (预览 {expect.snapshots} 份快照、{expect.resource_fetches} 条下载记录, "
                    f"现在重算是 {len(plan.snapshot_ids)} 份、{len(plan.resource_fetch_ids)} 条), "
                    "没有删任何数据, 请重新预览"
                )
            if expect is not None and plan.ids_digest() != expect.ids_digest:
                raise PurgeMismatch("预览之后待删的行换了一批 (条数相同、行不同), 没有删任何数据, 请重新预览")
            # 清理记录里的保留期记预览时的值 (分界时刻就是按它算的), 不记确认时设置里的当前值
            days = expect.retention_days if expect is not None else retention_days
            report = self._report(plan, dry_run=False, cutoff=cutoff, days=days, scope=scope, blocked=None)
            if not (plan.snapshot_ids or plan.resource_fetch_ids or plan.page_fetch_ids):  # (fork) 可能只清旧搜索页
                return report
            await self._execute(conn, plan, report, now=now, cutoff=cutoff, scope=scope, decided_by=decided_by)
        logger.info(
            "sources purged",
            purge_id=report.purge_id,
            snapshots=report.snapshots,
            page_fetches=report.page_fetches,  # (fork)
            resource_fetches=report.resource_fetches,
            pages=report.pages,
            bytes=report.bytes,
            archive=report.archive_path,
            decided_by=decided_by,
        )
        return report

    async def _execute(
        self,
        conn: aiosqlite.Connection,
        plan: _Plan,
        report: PurgeReport,
        *,
        now: datetime,
        cutoff: datetime,
        scope: SourcesPurgeScope | str,
        decided_by: str,
    ) -> None:
        """持着写入锁时调用: 打回收包、删行、删原文, 结果记进 ``report``."""
        archive_dir = self._archive()
        try:
            await asyncio.to_thread(archive_dir.mkdir, parents=True, exist_ok=True)
        except OSError as exc:
            raise PurgeAborted(f"回收包目录建不了, 没有删任何数据: {exc}") from exc
        final = self._unique_package_path(archive_dir, now)
        part = final.with_name(final.name + ".part")
        self._inflight.add(final.name)
        try:
            purge_id = await self._package_and_delete(
                conn, plan, report, final, part, now=now, cutoff=cutoff, scope=scope, decided_by=decided_by
            )
        finally:
            self._inflight.discard(final.name)
        report.purge_id = purge_id
        report.archive_path = final.name
        try:
            await self._pages.delete(plan.page_shas)
        except Exception:
            report.pages_leftover = len(plan.page_shas)
            logger.error("sources purge: orphan pages not deleted", purge_id=purge_id, exc_info=True)

    # ---- (fork) 只清「搜不到」旧搜索页 ----

    async def purge_miss_pages(self, *, retention_days: int, decided_by: str = DECIDED_USER) -> PurgeReport:
        """只清早于 ``retention_days`` 天、且已被同一查询的更新结果顶掉的「搜不到」搜索页; 同样先打回收包, 别的都不动."""
        decided_by = operator_context.or_current(decided_by)
        if await self._test_mode_active():
            raise PurgeRefused("测试模式开着, 不清理来源库历史")
        conn = await self._store.connection()
        async with self._store.write_lock:
            if await self._test_mode_active():
                raise PurgeRefused("测试模式开着, 不清理来源库历史")
            now = self._clock()
            cutoff = cutoff_for(now, retention_days)
            exists = Path(self._pages.path).is_file()  # 原文库还没建过就没有原文可清, 不为此建库
            plan = await self._plan_miss_pages(conn, cutoff=cutoff) if exists else _Plan()
            report = self._report(
                plan,
                dry_run=False,
                cutoff=cutoff,
                days=retention_days,
                scope=SourcesPurgeScope.SUPERSEDED_ONLY,
                blocked=None,
            )
            if not plan.page_fetch_ids:
                return report
            await self._execute(
                conn, plan, report, now=now, cutoff=cutoff, scope=SCOPE_MISS_PAGES, decided_by=decided_by
            )
        logger.info(
            "sources miss search pages purged",
            purge_id=report.purge_id,
            page_fetches=report.page_fetches,
            pages=report.pages,
            bytes=report.bytes,
            retention_days=retention_days,
            archive=report.archive_path,
            decided_by=decided_by,
        )
        return report

    async def run_auto_miss_pages(self, *, retention_days: int) -> PurgeReport | None:
        """``retention_days`` > 0 时每天最多自动清一次旧搜索页 (与 ``auto_purge`` 无关). 测试模式下安静跳过; 失败只记日志."""
        if retention_days <= 0:
            return None
        now = self._clock()
        if self._last_miss_auto is not None and now - self._last_miss_auto < _AUTO_INTERVAL:
            return None
        try:
            # 测试模式是按规则不清, 不是失败: 不进 ``watch`` (否则开着几天就告警), 也不记时间 (关掉后下一轮就清)
            if not all(await asyncio.to_thread(self._files_exist)) or await self._test_mode_active():
                return None
            with failures.watch("sources_miss_purge", "旧的搜索页一直没清成"):
                conn = await self._store.connection()
                rows = await ao.history_rows(conn, PURGE_LOG, {"action": ACTION_PURGE, "decided_by": DECIDED_AUTO})
                done = [r for r in rows if r["scope"] == SCOPE_MISS_PAGES]
                last: datetime | None = datetime.fromisoformat(done[-1]["created_at"]) if done else None
                if last is not None and now - last < _AUTO_INTERVAL:
                    self._last_miss_auto = last
                    return None
                self._last_miss_auto = now
                return await self.purge_miss_pages(retention_days=retention_days, decided_by=DECIDED_AUTO)
        except PurgeError as exc:
            logger.warning("sources miss page purge skipped", reason=str(exc))
        except Exception:
            logger.error("sources miss page purge failed", exc_info=True)
        return None

    async def _package_and_delete(
        self,
        conn: aiosqlite.Connection,
        plan: _Plan,
        report: PurgeReport | PageDedupeReport,
        final: Path,
        part: Path,
        *,
        now: datetime,
        cutoff: datetime,
        scope: SourcesPurgeScope | str,
        decided_by: str,
        recheck: Callable[[], Awaitable[None]] | None = None,
        delete: Callable[[str], Coroutine[Any, Any, int]] | None = None,
    ) -> int:
        """打包 -> 校验 -> 落盘改名 -> 删行. 改名之前任何失败只删 ``.part``; 改名之后任何异常 (含取消) 都不删包, 除非回滚后确认
        ``purge_log`` 里没有它 (``_discard_unlogged_package``).

        ``recheck`` / ``delete`` 给出时替换「复核第二层」与「写记录、删行」两步 (清重复页面记录用), 其余步骤与保证不变."""
        renamed = False
        try:
            digest = await self._write_package(conn, plan, part, now=now, cutoff=cutoff, scope=scope)
            await self._verify_package(part, plan)
            await (recheck() if recheck else self._recheck_lineage(plan))
            try:
                await asyncio.to_thread(_fsync_file, part)
            except OSError as exc:
                raise PurgeAborted(f"回收包刷盘失败, 没有删任何数据: {exc}") from exc
            try:
                await asyncio.to_thread(part.replace, final)
            except OSError as exc:
                raise PurgeAborted(f"回收包改名失败, 没有删任何数据: {exc}") from exc
            renamed = True
            await asyncio.to_thread(_fsync_dir, final.parent)
            try:
                report.archive_bytes = await asyncio.to_thread(_package_size, final)
            except OSError:
                logger.warning("sources purge: package size unreadable", package=final.name, exc_info=True)
            if delete is not None:
                return await _shielded(delete(digest))
            assert isinstance(report, PurgeReport)
            return await _shielded(
                self._delete_rows(
                    conn, plan, report, final, digest, now=now, decided_by=decided_by, log_scope=str(scope)
                )
            )
        except BaseException:
            with suppress(OSError):
                part.unlink(missing_ok=True)
            if renamed:
                await self._discard_unlogged_package(conn, final)
            raise

    async def _recheck_lineage(self, plan: _Plan) -> None:
        """删行之前再读一次第二层: 清单里的快照在这期间被新引用了就整次中止 (简单可靠; 没删任何数据)."""
        fresh = await asyncio.to_thread(_read_lineage_shas, self._lineage())
        clash = plan.snapshot_shas & fresh
        if clash:
            raise PurgeAborted(
                f"清理期间第二层新引用了 {len(clash)} 份要清的快照, 本次中止 (没有删任何数据), 请稍后重试"
            )

    async def _discard_unlogged_package(self, conn: aiosqlite.Connection, package: Path) -> None:
        """改名之后出了异常: 只有 ``purge_log`` 里确实没有这个包名 (行没删成), 才删包; 查不了就留着 (包只多不少, 不会丢数据)."""
        try:
            logged = await ao.history_rows(conn, PURGE_LOG, {"archive_path": package.name})
        except Exception:
            logger.error("sources purge: cannot check purge_log, package kept", package=package.name, exc_info=True)
            return
        if logged:
            logger.error("sources purge: failed after commit, package kept", package=package.name)
            return
        with suppress(OSError):
            package.unlink(missing_ok=True)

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
        scope: SourcesPurgeScope | str,
    ) -> str:
        """写包到 ``part`` 并返回整个包文件的 sha256."""
        try:
            tar = await asyncio.to_thread(tarfile.open, part, "w:zst")
        except OSError as exc:
            raise PurgeAborted(f"回收包建不了, 没有删任何数据: {exc}") from exc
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
                (RESOURCE_FETCHES, plan.resource_fetch_ids),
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
            for chunk in _chunks_of(plan.page_shas, _PAGE_BATCH):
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
                    RESOURCE_FETCHES: len(plan.resource_fetch_ids),
                    "pages": len(index_lines),
                },
                "rows": members,
                "pages_index": "pages/index.jsonl",
            }
            await asyncio.to_thread(
                add, "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")
            )
        except OSError as exc:  # 写成员 (磁盘满 / 包被占用 ...) 失败: 中止, 什么都没删 (接口 503)
            raise PurgeAborted(f"回收包写入失败, 没有删任何数据: {exc}") from exc
        finally:
            try:
                await asyncio.to_thread(tar.close)
            except OSError as exc:  # 收尾写盘失败同样中止
                raise PurgeAborted(f"回收包收尾写盘失败, 没有删任何数据: {exc}") from exc
        try:
            return await asyncio.to_thread(file_sha256, part)
        except OSError as exc:
            raise PurgeAborted(f"回收包读回失败, 没有删任何数据: {exc}") from exc

    async def _verify_package(self, path: Path, plan: _Plan) -> None:
        """重新打开包, 流式核对行数、行 id 与每份原文的哈希; 与清单不一致就抛 ``PurgeAborted``."""
        try:
            summary = await asyncio.to_thread(_scan_package, path)
        except Exception as exc:
            raise PurgeAborted(f"回收包读回失败, 没有删任何数据: {exc}") from exc
        expected = {
            SNAPSHOTS: sorted(plan.snapshot_ids),
            SNAPSHOT_SEEN: sorted(plan.seen_ids),
            PAGE_FETCHES: sorted(plan.page_fetch_ids),
            RESOURCE_FETCHES: sorted(plan.resource_fetch_ids),
        }
        for table, ids in expected.items():
            if sorted(summary.row_ids[table]) != ids:
                raise PurgeAborted(f"回收包校验失败 ({table} 的行与清单不一致), 没有删任何数据")
        if sorted(summary.page_shas) != sorted(plan.page_shas):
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
        log_scope: str,
    ) -> int:
        try:
            purge_id = await ao.append_row(
                conn,
                PURGE_LOG,
                {
                    "action": ACTION_PURGE,
                    "ref_id": None,
                    "cutoff": report.cutoff,
                    "retention_days": report.retention_days,
                    "scope": log_scope,
                    "snapshots": report.snapshots,
                    "seen": report.seen,
                    "page_fetches": report.page_fetches,
                    "pages": report.pages,
                    "resource_fetches": report.resource_fetches,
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
            await delete_by_ids(
                conn,
                (
                    (PAGE_FETCHES, plan.page_fetch_ids),
                    (SNAPSHOT_SEEN, plan.seen_ids),
                    (SNAPSHOTS, plan.snapshot_ids),
                    (RESOURCE_FETCHES, plan.resource_fetch_ids),
                ),
            )
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        return purge_id

    # ---- 重复页面记录 (清单与核对见 ``purge_dedupe``) ----

    async def preview_page_duplicates(self) -> PageDedupeReport:
        """只读预览: 有多少重复页面记录、涉及几份快照、样例几条. 来源库文件还不存在时给 0, 不建库."""
        if not (await asyncio.to_thread(self._files_exist))[0]:
            return PageDedupeReport(dry_run=True, ids_digest=purge_dedupe.ids_digest([]))
        conn = await self._store.connection()
        ids, snapshots = await purge_dedupe.find_duplicates(conn)
        return PageDedupeReport(
            dry_run=True,
            page_fetches=len(ids),
            snapshots=snapshots,
            ids_digest=purge_dedupe.ids_digest(ids),
            samples=await purge_dedupe.sample_rows(conn, ids),
        )

    async def dedupe_pages(self, *, expect: PageDedupeExpectation, decided_by: str = DECIDED_USER) -> PageDedupeReport:
        """清掉重复页面记录 (整行进回收包, 可还原). 写入锁里重算清单, 与预览对不上抛 ``PurgeMismatch``; 要删的行过不了
        ``purge_dedupe.blocker`` 抛 ``PurgeAborted``. 两种情况都什么也不删. 原文库与快照不动. 测试模式开着也能清 (用户 2026-12-25 定)."""
        decided_by = operator_context.or_current(decided_by)  # (fork)
        conn = await self._store.connection()
        async with self._store.write_lock:
            ids, snapshots = await purge_dedupe.find_duplicates(conn)
            id_digest = purge_dedupe.ids_digest(ids)
            if len(ids) != expect.page_fetches or id_digest != expect.ids_digest:
                raise PurgeMismatch(
                    f"预览之后数据变了 (预览 {expect.page_fetches} 行, 现在重算是 {len(ids)} 行), 没有删任何数据, 请重新预览"
                )
            report = PageDedupeReport(
                dry_run=False,
                page_fetches=len(ids),
                snapshots=snapshots,
                ids_digest=id_digest,
                samples=await purge_dedupe.sample_rows(conn, ids),
            )
            if not ids:
                return report

            async def check() -> None:
                reason = await purge_dedupe.blocker(conn, ids)
                if reason:
                    raise PurgeAborted(f"本次中止, 没有删任何数据: {reason}")

            await check()  # 打包前先核对一遍: 过不了就不必写包
            plan = _Plan()
            plan.page_fetch_ids = ids
            now = self._clock()
            archive_dir = self._archive()
            try:
                await asyncio.to_thread(archive_dir.mkdir, parents=True, exist_ok=True)
            except OSError as exc:
                raise PurgeAborted(f"回收包目录建不了, 没有删任何数据: {exc}") from exc
            final = self._unique_package_path(archive_dir, now)
            self._inflight.add(final.name)
            try:
                report.purge_id = await self._package_and_delete(
                    conn,
                    plan,
                    report,
                    final,
                    final.with_name(final.name + ".part"),
                    now=now,
                    cutoff=now,
                    scope=ACTION_DEDUPE,
                    decided_by=decided_by,
                    recheck=check,
                    delete=lambda sha: self._delete_duplicates(conn, ids, final.name, sha, check, decided_by),
                )
            finally:
                self._inflight.discard(final.name)
            report.archive_path = final.name
        logger.info(
            "sources duplicate pages removed",
            purge_id=report.purge_id,
            page_fetches=report.page_fetches,
            archive=report.archive_path,
            decided_by=decided_by,
        )
        return report

    async def _delete_duplicates(
        self,
        conn: aiosqlite.Connection,
        ids: Sequence[int],
        package: str,
        digest: str,
        check: Callable[[], Awaitable[None]],
        decided_by: str,
    ) -> int:
        """一个事务: 写 ``purge_log`` -> 再核对一次 (写过记录后已持有 SQLite 写锁, 别的进程改不了) -> 删行."""
        try:
            purge_id = await ao.append_row(
                conn,
                PURGE_LOG,
                {"action": ACTION_DEDUPE, "page_fetches": len(ids), "archive_path": package, "archive_sha256": digest},
                source="purge",
                decided_by=decided_by,
                commit=False,
            )
            await check()
            await delete_by_ids(conn, ((PAGE_FETCHES, ids),))
            await conn.commit()
        except BaseException:
            await conn.rollback()
            raise
        return purge_id

    # ---- 回收包列表 / 还原 / 到期 ----

    async def list_purges(self, *, trash_retention_days: int) -> list[PurgePackage]:
        if not Path(self._store.path).is_file():  # 来源库文件还不存在 (从没写过): 没有记录, 不为列表建库
            return []
        conn = await self._store.connection()
        rows = await ao.history_rows(conn, PURGE_LOG)
        follow: dict[int, dict[str, dict[str, Any]]] = {}
        for row in rows:
            if row["action"] in (ACTION_RESTORE, ACTION_EXPIRE) and row["ref_id"] is not None:
                follow.setdefault(int(row["ref_id"]), {})[row["action"]] = row
        out: list[PurgePackage] = []
        archive_dir = self._archive()
        # (fork) Q413: 逐个回收包 stat 放线程, 一次做完
        sizes = await asyncio.to_thread(
            _existing_sizes,
            [archive_dir / r["archive_path"] for r in rows if r["action"] in _PACKAGED_ACTIONS and r["archive_path"]],
        )
        for row in rows:
            if row["action"] not in _PACKAGED_ACTIONS:
                continue
            after = follow.get(int(row["id"]), {})
            path = archive_dir / row["archive_path"] if row["archive_path"] else None
            exists = path is not None and path in sizes
            status: Literal["available", "restored", "expired", "missing"]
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
                    action=row["action"],
                    status=status,
                    archive_path=row["archive_path"],
                    archive_exists=exists,
                    archive_bytes=sizes.get(path) if path is not None else None,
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

    async def list_unrecorded_packages(self) -> list[str]:
        """回收包目录里 ``purge_log`` 没有记录的 ``purged-*.tar.zst`` (崩溃或手工放进去的). **只列出, 不删**: 它可能是唯一的一份数据."""
        names = await asyncio.to_thread(_package_names, self._archive())
        if not names:
            return []
        if not Path(self._store.path).is_file():  # 来源库还不存在: 一条记录也没有, 包都算没记录的; 不为列表建库
            return [n for n in names if n not in self._inflight]
        conn = await self._store.connection()
        logged = {r["archive_path"] for r in await ao.history_rows(conn, PURGE_LOG) if r["archive_path"]}
        return [n for n in names if n not in logged and n not in self._inflight]

    async def cleanup_stale_parts(self, *, older_than: timedelta = _STALE_PART_AGE) -> list[str]:
        """删掉超过 ``older_than`` (默认 24 小时) 的 ``.part``: 它从来没提交过 (数据还在库里), 留着只占盘. 每个删除写日志."""
        removed: list[str] = []
        async with self._store.write_lock:
            now = self._clock().timestamp()
            for path in await asyncio.to_thread(_part_files, self._archive()):
                if path.name.removesuffix(".part") in self._inflight:
                    continue
                try:
                    # (fork) Q413: stat / unlink 放线程, 不占事件循环
                    if not await asyncio.to_thread(_unlink_if_stale, path, now, older_than.total_seconds()):
                        continue
                except OSError as exc:
                    task_issues.warn("清过期的半截回收包", path.name, exc)  # (fork)
                    logger.warning("sources purge: stale part not removed", part=path.name, exc_info=True)
                    continue
                removed.append(path.name)
                logger.warning("sources purge: stale part removed", part=path.name)
        return removed

    async def restore(self, purge_id: int, *, decided_by: str = DECIDED_USER) -> RestoreReport:
        decided_by = operator_context.or_current(decided_by)  # (fork)
        conn = await self._store.connection()
        async with self._store.write_lock:
            rows = await ao.history_rows(conn, PURGE_LOG)
            entry = next((r for r in rows if r["id"] == purge_id and r["action"] in _PACKAGED_ACTIONS), None)
            if entry is None:
                raise PurgeNotFound(f"没有这条清理记录: {purge_id}")
            for row in rows:
                if row["ref_id"] == purge_id and row["action"] == ACTION_EXPIRE:
                    raise PurgeRefused("这个回收包已到期删除, 不能还原")
                if row["ref_id"] == purge_id and row["action"] == ACTION_RESTORE:
                    raise PurgeRefused("这个回收包已经还原过")
            name = entry["archive_path"]
            if not name or not _PACKAGE_NAME.match(name):
                raise PurgePathInvalid("清理记录里的回收包路径不合法")
            package = self._archive() / name
            if not await asyncio.to_thread(package.is_file):
                raise PurgePackageGone(f"回收包不在了: {name}")
            try:
                digest = await asyncio.to_thread(file_sha256, package)
            except OSError as exc:
                raise PurgePackageCorrupt(f"回收包读不出来, 没有还原任何东西: {exc}") from exc
            if entry["archive_sha256"] and digest != entry["archive_sha256"]:
                raise PurgePackageCorrupt("回收包与清理时记下的哈希不一致 (被改过或损坏), 没有还原任何东西")
            try:
                summary = await asyncio.to_thread(_scan_package, package)
            except Exception as exc:
                raise PurgePackageCorrupt(f"回收包读不出来, 没有还原任何东西: {exc}") from exc
            report = RestoreReport(purge_id=purge_id)
            stream = _iter_package(package, summary)
            try:
                try:
                    # 注意: 原文 (原文库) 在 _restore_stream 里是分批先提交的, 主库的行事务在后面才提交; 若中途失败主库回滚,
                    # 已放回原文库的原文会成为孤儿原文. 下次保留期清理会把孤儿原文带走; 代价只是 restore 报告里的 pages 数会偏高.
                    await self._restore_stream(
                        conn, stream, report, _iso(self._clock()), dedupe=entry["action"] == ACTION_DEDUPE
                    )
                    await ao.append_row(
                        conn,
                        PURGE_LOG,
                        {
                            "action": ACTION_RESTORE,
                            "ref_id": purge_id,
                            "cutoff": entry["cutoff"],
                            "retention_days": entry["retention_days"],
                            "retention_months": entry["retention_months"],
                            "scope": entry["scope"],
                            "snapshots": report.snapshots,
                            "seen": report.seen,
                            "page_fetches": report.page_fetches,
                            "pages": report.pages,
                            "resource_fetches": report.resource_fetches,
                            "bytes": 0,
                            "skipped": report.skipped,
                            "archive_path": name,
                            "archive_sha256": digest,
                        },
                        source="purge",
                        decided_by=decided_by,
                        note=_restore_note(report),
                        commit=False,
                    )
                    await conn.commit()
                except BaseException:
                    await conn.rollback()
                    raise
            finally:
                await asyncio.to_thread(stream.close)
        logger.info(
            "sources purge restored",
            purge_id=purge_id,
            snapshots=report.snapshots,
            pages=report.pages,
            skipped=report.skipped,
            superseded_on_restore=len(report.superseded_on_restore),
        )
        return report

    async def _restore_stream(
        self,
        conn: aiosqlite.Connection,
        stream: Iterator[_PackageItem],
        report: RestoreReport,
        restored_at: str,
        *,
        dedupe: bool = False,
    ) -> None:
        """逐个成员把包里的东西放回: 行进同一个未提交的事务, 原文分批放回原文库."""
        pending: list[dict[str, Any]] = []

        async def flush() -> None:
            if pending:
                inserted, skipped = await self._pages.restore_rows(pending)
                report.pages += inserted
                report.skipped += skipped
                pending.clear()

        while True:
            try:
                item = await asyncio.to_thread(_next_item, stream)
            except OSError as exc:  # 读包途中读不出来: 包坏了, 事务整体回滚, 什么都没还原 (接口 409)
                raise PurgePackageCorrupt(f"回收包读不出来, 没有还原任何东西: {exc}") from exc
            if item is None:
                break
            if item.page is not None:
                pending.append(item.page)
                if len(pending) >= _PAGE_BATCH:
                    await flush()
                continue
            if dedupe and item.rows:  # 去重包不带快照: 快照已经不在的页面记录不插回
                kept = await purge_dedupe.with_snapshot(conn, item.rows)
                report.skipped += len(item.rows) - len(kept)
                report.skipped_missing_snapshot += len(item.rows) - len(kept)
                item.rows = kept
            assert item.table is not None
            inserted_rows, skipped_ids = await self._insert_rows(conn, item.table, item.rows)
            if item.table in (SNAPSHOTS, RESOURCE_FETCHES, PAGE_FETCHES):
                # 还原出来的行记 ``restored_at``: 保留期内不再被清 (见 ``_plan``), 否则刚还原就又被同一规则清走
                for chunk in _chunks([int(r["id"]) for r in inserted_rows]):
                    await conn.execute(
                        f"UPDATE {item.table} SET restored_at = ? WHERE id IN ({_marks(len(chunk))})",
                        [restored_at, *chunk],
                    )
            if item.table == SNAPSHOTS:
                report.snapshots += len(inserted_rows)
                report.superseded_on_restore.extend(await self._yield_to_current(conn, inserted_rows))
            elif item.table == SNAPSHOT_SEEN:
                report.seen += len(inserted_rows)
            elif item.table == RESOURCE_FETCHES:
                report.resource_fetches += len(inserted_rows)
            else:
                report.page_fetches += len(inserted_rows)
            report.skipped += len(skipped_ids)
            if skipped_ids:
                known = report.skipped_ids.setdefault(item.table, [])
                known.extend(skipped_ids[: max(0, _SKIPPED_ID_LIMIT - len(known))])
        await flush()

    @staticmethod
    async def _yield_to_current(conn: aiosqlite.Connection, restored: Sequence[dict[str, Any]]) -> list[int]:
        """还原出来的快照原先是当前行 (``superseded_by IS NULL``, ``purge_scope = all`` 清过) 而同键现在已有当前行: 还原行改为被
        现在的当前行取代, 同键只留一条当前行. ``superseded_at`` 取两者抓取时间较晚者 (不早于自己的 ``fetched_at``). 返回被改的行 id."""
        changed: list[int] = []
        for row in restored:
            if row.get("superseded_by") is not None:
                continue
            key = {k: row.get(k) for k in ("subject_kind", "subject_key", "site_key", "detail_url")}
            others = [r for r in await ao.current_rows(conn, SNAPSHOTS, key) if r["id"] != row["id"]]
            if not others:
                continue
            winner = max(others, key=lambda r: (datetime.fromisoformat(r["fetched_at"]), r["id"]))
            stamp = max(datetime.fromisoformat(row["fetched_at"]), datetime.fromisoformat(winner["fetched_at"]))
            await conn.execute(
                f"UPDATE {SNAPSHOTS} SET superseded_at = ?, superseded_by = ? WHERE id = ?",
                [_iso(stamp), winner["id"], row["id"]],
            )
            changed.append(int(row["id"]))
        return changed

    @staticmethod
    async def _insert_rows(
        conn: aiosqlite.Connection, table: str, rows: Sequence[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[int]]:
        """插回行 (``INSERT OR IGNORE``): 返回 ``(实际插入的行 (已还原 BLOB), 因 id 已存在而跳过的 id)``."""
        async with conn.execute(f"PRAGMA table_info({ao._ident(table)})") as cur:
            known = {r[1] for r in await cur.fetchall()}
        inserted: list[dict[str, Any]] = []
        skipped: list[int] = []
        for raw in rows:
            row = {k: v for k, v in _unjson(raw).items() if k in known}
            columns = [ao._ident(c) for c in row]
            cur = await conn.execute(
                f"INSERT OR IGNORE INTO {table} ({', '.join(columns)}) VALUES ({_marks(len(columns))})",
                [row[c] for c in columns],
            )
            if cur.rowcount > 0:
                inserted.append(row)
            else:
                skipped.append(int(raw["id"]))
        return inserted, skipped

    async def expire(self, *, trash_retention_days: int) -> ExpireReport:
        """回收包超过 ``trash.retention_days`` 就删掉包文件并记 ``expire`` 行; 0 不按时间到期; 测试模式开着时不动."""
        report = ExpireReport()
        if trash_retention_days <= 0 or await self._test_mode_active():
            return report
        if not Path(self._store.path).is_file():  # 来源库文件不存在: 没有回收包记录, 不建库
            return report
        conn = await self._store.connection()
        now = self._clock()
        async with self._store.write_lock:
            rows = await ao.history_rows(conn, PURGE_LOG)
            done = {int(r["ref_id"]) for r in rows if r["action"] == ACTION_EXPIRE and r["ref_id"] is not None}
            for row in rows:
                if row["action"] not in _PACKAGED_ACTIONS or row["id"] in done:
                    continue
                created: datetime = datetime.fromisoformat(row["created_at"])
                if created + timedelta(days=trash_retention_days) > now:
                    continue
                name = row["archive_path"]
                try:
                    # 顺序是有意的: 先删包、后写 expire 记录. 删包失败 (抛异常) 时不会留下「已到期」的假记录 (那会让 restore 拒绝
                    # 一个其实还在的包); 反过来包删了而记录没写成, 下次再跑 unlink(missing_ok) 无害, 记录补上即可.
                    if name and _PACKAGE_NAME.match(name):
                        (self._archive() / name).unlink(missing_ok=True)
                    await ao.append_row(
                        conn,
                        PURGE_LOG,
                        {
                            "action": ACTION_EXPIRE,
                            "ref_id": int(row["id"]),
                            "cutoff": row["cutoff"],
                            "retention_days": row["retention_days"],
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

    async def run_auto(
        self, *, enabled: bool, retention_days: int, scope: SourcesPurgeScope, miss_page_days: int = 0
    ) -> PurgeReport | None:
        """自动清理: 开着才跑, 每天最多一次 (进程内记最近一次尝试, 并看 ``purge_log`` 里最近一次自动清理的时间). 失败只记日志."""
        if not enabled:
            return None
        now = self._clock()
        if self._last_auto is not None and now - self._last_auto < _AUTO_INTERVAL:
            return None
        try:
            # (fork) Q412: 打开库和读记录也在 try 里, 库打不开时同样只记日志
            with failures.watch("sources_auto_purge", "来源库自动清理一直没做成"):
                conn = await self._store.connection()
                rows = await ao.history_rows(conn, PURGE_LOG, {"action": ACTION_PURGE, "decided_by": DECIDED_AUTO})
                rows = [r for r in rows if r["scope"] != SCOPE_MISS_PAGES]  # (fork) 旧搜索页的清理另算
                last_created: datetime | None = datetime.fromisoformat(rows[-1]["created_at"]) if rows else None
                if last_created is not None and now - last_created < _AUTO_INTERVAL:
                    self._last_auto = last_created
                    return None
                self._last_auto = now
                return await self.purge(
                    retention_days=retention_days,
                    scope=scope,
                    decided_by=DECIDED_AUTO,
                    miss_page_days=miss_page_days,
                )
        except PurgeError as exc:
            logger.warning("sources auto purge skipped", reason=str(exc))
        except Exception:
            logger.error("sources auto purge failed", exc_info=True)
        return None


def _restore_note(report: RestoreReport) -> str | None:
    parts: list[str] = []
    if report.skipped > report.skipped_missing_snapshot:
        parts.append("冲突跳过: " + json.dumps(report.skipped_ids, ensure_ascii=False))
    if report.skipped_missing_snapshot:
        parts.append(f"快照已不在, 未插回页面记录 {report.skipped_missing_snapshot} 条")
    if report.superseded_on_restore:
        parts.append("同键已有当前行, 还原成被取代的快照 id: " + json.dumps(report.superseded_on_restore))
    return "; ".join(parts) or None


def _chunks_of[T](items: Sequence[T], size: int) -> Iterable[Sequence[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


async def _shielded(delete: Coroutine[Any, Any, int]) -> int:
    """「写记录、删行、提交」包进 ``asyncio.shield``: 提交可能已在 aiosqlite 线程里完成, 这时协程被取消不能让它半途而废.
    被取消时等它提交或回滚完再往外抛 (写入锁一直持着, 别的写入不会穿插进这条连接的事务)."""
    task = asyncio.ensure_future(delete)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _wait_quietly(task)
        raise


async def _wait_quietly[T](task: asyncio.Future[T]) -> None:
    """等 ``task`` 结束 (不管成败), 期间再被取消也继续等 (它正在提交 / 回滚, 半途放手会留下半截事务); 结果不取, 只标记已读."""
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            continue
    if not task.cancelled():
        task.exception()


def _existing_sizes(paths: Sequence[Path]) -> dict[Path, int]:
    """(fork) 其中在盘上的文件及其大小."""
    return {path: path.stat().st_size for path in paths if path.is_file()}


def _unlink_if_stale(path: Path, now: float, older_than_s: float) -> bool:
    """(fork) 修改时间比 ``now`` 早 ``older_than_s`` 秒以上就删掉, 返回是否删了."""
    if now - path.stat().st_mtime < older_than_s:
        return False
    path.unlink(missing_ok=True)
    return True


def _package_size(path: Path) -> int:
    return path.stat().st_size


def _fsync_file(path: Path) -> None:
    """把写好的文件刷到盘上 (改名之前); 同步, 放进线程里调."""
    with path.open("rb+") as handle:
        os.fsync(handle.fileno())


def _fsync_dir(path: Path) -> None:
    """改名之后刷目录项; Windows 打不开目录, 跳过 (NTFS 的改名本身是原子的元数据操作)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _package_names(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir() if p.is_file() and _PACKAGE_NAME.match(p.name))


def _part_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        p for p in directory.iterdir() if p.is_file() and p.name.startswith(PACKAGE_PREFIX) and p.name.endswith(".part")
    )


class _PackageSummary:
    """流式扫描一遍包得到的概要: 不含行内容与原文正文, 内存只随行数 / 原文条数线性增长 (各一个整数 / 哈希)."""

    def __init__(self) -> None:
        self.manifest: dict[str, Any] = {}
        self.row_ids: dict[str, list[int]] = {t: [] for t in ROW_TABLES}
        self.page_shas: list[str] = []
        self.page_index: dict[str, dict[str, Any]] = {}


class _PackageItem:
    """还原时从包里取出的一项: 一个行文件的全部行, 或一份原文."""

    __slots__ = ("page", "rows", "table")

    def __init__(
        self, *, table: str | None = None, rows: list[dict[str, Any]] | None = None, page: dict[str, Any] | None = None
    ) -> None:
        self.table = table
        self.rows = rows or []
        self.page = page


def _next_item(stream: Iterator[_PackageItem]) -> _PackageItem | None:
    return next(stream, None)


def _table_of(member_name: str) -> str:
    return member_name[len("rows/") :].rsplit("-", 1)[0]


def _stream_sha256_of_zst(handle: Any) -> str:
    digest = hashlib.sha256()
    with zstd.ZstdFile(handle) as unpacked:
        for block in iter(lambda: unpacked.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _scan_member(out: _PackageSummary, name: str, handle: IO[bytes]) -> None:
    """(fork) 读包里的一个成员, 结果记进 ``out``."""
    if name == "manifest.json":
        out.manifest = json.loads(handle.read().decode("utf-8"))
    elif name == "pages/index.jsonl":
        for line in handle:
            if line.strip():
                meta = json.loads(line)
                out.page_index[meta["sha256"]] = meta
    elif name.startswith("pages/") and name.endswith(".zst"):
        sha = name[len("pages/") : -len(".zst")]
        if _stream_sha256_of_zst(handle) != sha:
            raise ValueError(f"原文 {sha} 解压后哈希对不上")
        out.page_shas.append(sha)
    elif name.startswith("rows/") and name.endswith(".jsonl"):
        table = _table_of(name)
        if table in out.row_ids:
            out.row_ids[table].extend(int(json.loads(line)["id"]) for line in handle if line.strip())


def _check_counts(out: _PackageSummary) -> None:
    """(fork) manifest 里的计数与实际读到的一致."""
    if not out.manifest:
        raise ValueError("包里没有 manifest.json")
    counts = out.manifest.get("counts", {})
    for table in ROW_TABLES:
        if counts.get(table, 0) != len(out.row_ids[table]):  # 旧版回收包没有 resource_fetches 一项: 按 0 算
            raise ValueError(f"{table} 行数与 manifest 不符")
    if counts.get("pages") != len(out.page_shas) or counts.get("pages") != len(out.page_index):
        raise ValueError("原文条数与 manifest 不符")
    if set(out.page_shas) != set(out.page_index):
        raise ValueError("原文与 pages/index.jsonl 不符")


def _scan_package(path: Path) -> _PackageSummary:
    """逐个成员流式读一遍包并校验 (每份原文解压后的哈希等于文件名, manifest 里的计数等于实际读到的). 同步, 放进线程里调."""
    out = _PackageSummary()
    with tarfile.open(path, "r:zst") as tar:
        for member in tar:
            if not member.isfile():
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            _scan_member(out, member.name, handle)
    _check_counts(out)
    return out


def _iter_package(path: Path, summary: _PackageSummary) -> Generator[_PackageItem]:
    """第二遍读包, 逐个成员产出 (一个行文件 / 一份原文); 内存只留当前成员. 用完要 ``close()``."""
    with tarfile.open(path, "r:zst") as tar:
        for member in tar:
            if not member.isfile():
                continue
            name = member.name
            if name.startswith("rows/") and name.endswith(".jsonl"):
                table = _table_of(name)
                if table not in summary.row_ids:
                    continue
                handle = tar.extractfile(member)
                if handle is not None:
                    yield _PackageItem(table=table, rows=[json.loads(line) for line in handle if line.strip()])
            elif name.startswith("pages/") and name.endswith(".zst"):
                sha = name[len("pages/") : -len(".zst")]
                meta = summary.page_index.get(sha)
                handle = tar.extractfile(member)
                if meta is not None and handle is not None:
                    yield _PackageItem(page={**meta, "body_zst": handle.read()})
