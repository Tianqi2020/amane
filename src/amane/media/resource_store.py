"""URL 级下载缓存. 未被 Metadata 引用的条目由 CLEANUP 回收, 不做 LRU.

派生资源用合成 locator ``derived:{sha256(src)}:{op}:{args}``.
就地超分覆盖原文件, URL 不变, meta 打 ``sr`` 标记.
内部 URL ``/api/resources/{hash}`` 是对既有 Resource 的引用, 解析为本地文件而不发请求.
"""

import asyncio
import copy
import hashlib
import json
import os
import re
import shutil
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from urllib.parse import urlsplit
from uuid import uuid4

import structlog
from sqlalchemy import func, or_
from sqlalchemy import select as sa_select  # (fork)
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from .. import (
    failures,  # (fork)
    task_issues,  # (fork)
)
from ..db.models import Resource
from ..db.repos.base import acquire_write_lock
from ..db.shielded import new_session
from ..net.egress import EgressPolicy
from ..net.http import RemoteInfo, _replace_with_retry
from ..sources import resource_context as rc
from .content_check import (  # (fork) 坏文件不采用
    DEFECT_TRUNCATED,
    DEFECT_WEB_PAGE,
    ImageRejected,
    content_defect,
    gray_tail,
)
from .cover_watermark import carries_stamp, is_watermarked_url  # (fork) javdb 水印
from .fetch_backoff import Backoff, pending_backoff  # (fork) 404 / 连不上的网址隔一段时间再取
from .file_type import detect_media_type, is_image_mime
from .images import probe_size
from .placeholders import (
    REASON_UNCALIBRATED,
    REDOWNLOAD_MIN_SIDE_RATIO,
    PlaceholderLedger,
    ResourceKind,
    SizePolicy,
    extrafanart_kind,
    is_no_image_name,
    is_placeholder_sha256,
    is_source_gone,
    placeholder_sizes,
    size_calibrated,
)
from .placeholders import is_placeholder_url as _is_placeholder_url
from .rejections import (  # (fork) 拒收记录
    RETRY_DAYS,
    Rejection,
    RejectionLedger,
    placeholder_retry_days,
    retry_requested,
)
from .still_choice import EditionCompare  # (fork)
from .stills_round import (  # (fork) 下架片剧照兜底
    VERDICT_STAMPED,
    VERDICT_TRANSIENT,
    ExtrafanartReport,
    acquire_still_set,
    is_archive_key,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Iterable, Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine

    from ..net.http import WebClient

logger = structlog.get_logger()

#: 内存里最多记多少个「上游只给占位图」的网址 (见 ``ResourceStore.is_upstream_placeholder``).
_UPSTREAM_PLACEHOLDER_MEMORY = 4096
_PLACEHOLDER_MEMORY_FILE = "upstream_placeholders.json"
_PLACEHOLDER_FLUSH_SECONDS = 5.0
"""(fork) 占位记录变动后最多延迟这么久合并写盘一次."""

RESOURCE_URL_PREFIX = "/api/resources"

_REMEMBERED_REJECTIONS = frozenset({rc.OUTCOME_PLACEHOLDER_REJECTED, rc.OUTCOME_NOT_IMAGE})
"""(fork) 这几类「不采用」记下来 (``media/rejections``); 下载失败、404 之类不记."""

DISCARDED_DIRNAME = "discarded"
"""(fork) 数据目录下放弃置片文件的文件夹: ``discarded/resources/<分片>/<文件>`` 与 ``discarded/resources-sr/...``, 相对结构同原处.
挪进来的记录 (``Resource.file_path``、``meta["sr"]["file"]["path"]``、``meta["sr_legacy"]["file"]["path"]``) 改成相对数据目录、
以 ``discarded/`` 开头的路径; 原处的记录是相对 ``resources`` / ``resources-sr`` 的两级散列路径, 不会以它开头."""
DISCARDED_RESOURCES = f"{DISCARDED_DIRNAME}/resources"
DISCARDED_SR = f"{DISCARDED_DIRNAME}/resources-sr"


def is_discarded_rel(rel: str) -> bool:
    """记录里的相对路径是不是已挪进 ``discarded/``."""
    return rel.startswith(f"{DISCARDED_DIRNAME}/")


IMAGE_FETCH_EGRESS = EgressPolicy()
"""远端图片的下载目标不接受内网地址: URL 来自外站元数据, 内网地址即 SSRF 入口, 重定向逐跳复查.
图片代理端点与批量超分取回原图共用这一条出口检查."""

IMAGE_FETCH_MAX_BYTES = 32 * 1024 * 1024
"""图片正文上限. 超过即中止下载, 不把上游自称的长度当作可信边界."""

RESTORE_BACKOFF = timedelta(days=7)
"""取不回原图的旧资源, 隔多久再试."""
SIZE_TOLERANCE = 1
ASPECT_TOLERANCE = 0.01
"""写回原图前, 下载图与旧标记推得的原图尺寸允许的像素差."""
META_RESTORE_FAIL = "sr_restore_fail"
META_PLACE_PENDING = "sr_place_pending"
META_RECROP = "sr_recrop"
META_RECROP_FAILED = "sr_recrop_failed"
"""无法自动重建的派生资源 (手动裁切框等): 记原因, 之后不再重试、不再重复记备注."""
META_SR_LEGACY = "sr_legacy"
"""``meta["sr_legacy"]``: 早先就地覆盖原图的超分结果, 取回原图 / 重新裁切前另存一份 (``resources-sr/legacy/``),
``{"file": {path, size, width, height, sha256, mime}, "params": 旧 sr 标记, "archived_at": ISO}``. 只留存不对外提供,
随记录删除; 原图与超分成品各存一份 (Q148)."""
SR_LEGACY_SUBDIR = "legacy"
META_SR_EXTRA = "sr_legacy_extra"
"""(fork) ``meta["sr_legacy_extra"]``: 覆盖前盘上那份和已另存的那份都对不上记录时, 盘上这份另存的位置 (只留存)."""
SR_META_KEYS = ("sr", META_SR_LEGACY, META_SR_EXTRA)
"""``meta`` 里带 ``resources-sr`` 文件 (``["file"]["path"]``) 的键."""
META_LOCAL = "local"
"""``meta["local"]``: 本机文件状态 ``{"state": "present" | "missing" | "offloaded", "at": ISO, ...}``.
``missing`` 是文件不在盘上 (记录保留, 需要时按 URL 重下); ``offloaded`` 是主动只删本机文件 (如整理落盘后的预告片到期清理)."""
META_PLACED = "placed"
"""``meta["placed"]``: 已落盘到库里的位置 ``[{"path": 库内目标路径, "at": ISO}]``, 到期清理据此确认库里那份还在."""
META_HISTORY = "history"
"""``meta["history"]``: 重新下载前旧内容的哈希、大小、时间、远端信息与重下原因 (旧到新追加, 不覆盖)."""
META_REMOTE = "remote"
"""``meta["remote"]``: 最近一次对远端的所知 ``{"length", "etag", "last_modified", "final_url", "checked_at", "check"}``;
``check``: ``downloaded`` (下载时记下) / ``same`` (HEAD 核对一致) / ``unverifiable`` (HEAD 失败或没有可比的头, 现有文件原样保留) /
``source_gone`` (上游已下架或改派占位图, 现有文件原样保留, ``detail`` 记状态码 / 终址) /
``changed_unfetched`` (HEAD 说远端变了但重下没成: 下载失败、不是图片、拿到占位图或疑似占位图, 现有文件仍在用, ``pending`` 记哪项不同).
带 ``detail`` / ``pending`` 的核对结果之后被 ``same`` / ``unverifiable`` 覆盖时这两项一并清掉."""
CHECK_DOWNLOADED = "downloaded"
CHECK_SAME = "same"
CHECK_UNVERIFIABLE = "unverifiable"
CHECK_SOURCE_GONE = "source_gone"
CHECK_CHANGED_UNFETCHED = "changed_unfetched"
META_PLACEHOLDER = "placeholder"
"""``meta["placeholder"]``: 这一行存的内容是已知占位图 ``{"sha256", "detected_at", "checked_at"}``. 行与文件都保留 (只追加),
但 ``resolve`` / ``acquire`` 当它不存在 (候选链继续往下找); ``checked_at`` 是上次重试下载的时间, 按重刮核对间隔节流.
下载到正常图换掉它时这一项随旧值进 history 并移除."""
PLACEHOLDER_RETRY_HOURS = 24
META_BROKEN = "broken"
"""(fork) ``meta["placeholder"]["broken"]``: 存量体检认出的缺陷名 (``content_check``); 只对当时那份内容 (``sha256``) 有效, 重下到好文件即失效."""
META_STAMP = "stamp"
"""(fork) javdb 水印: 带水印来源 (``cover_watermark.is_watermarked_url``) 的行核对过没有水印时记 ``meta["stamp"] = {"score"}``, 不再重算;
核出带水印 (或判断不了) 时改记进 ``meta["placeholder"]`` (``{"stamp": 得分, "detected_at"}``), 与占位图一样当作没有这张图
(完整度、``resolve`` / ``acquire`` 都不认, 按占位行的核对间隔重下, 重下仍带水印就不采用)."""
"""调用方没给 ``recheck_hours`` 时, 占位行隔多久再试一次下载."""
REASON_PLACEHOLDER_REPLACED = "placeholder_replaced"
REASON_LOCAL_SIZE_MISMATCH = "local_size_mismatch"
REASON_REMOTE_CHANGED = "remote_changed"
REASON_LOCAL_MISSING = "local_missing"
REASON_LOCAL_OFFLOADED = "local_offloaded"
VIDEO_KIND: ResourceKind = "video"
LOCAL_PRESENT = "present"
LOCAL_MISSING = "missing"
LOCAL_OFFLOADED = "offloaded"
OFFLOAD_REASON_UNREFERENCED = "unreferenced"
USER_IMPORT_OP = "user_import"
"""``meta["op"]``: 用户手动导入的图 (本 fork). 第一层原件, 来源是用户本人: 不按占位判、不被任何清理删掉 (本机是唯一的一份)."""
USER_IMPORT_PREFIX = "user-import:"
ORPHAN_MIN_AGE_SECONDS = 30 * 60
"""``resources-sr`` 里修改时间不到这么久的文件一律不当孤儿 (可能是正在跑的超分刚写出、还没登记的成品)."""


class ResourceRef(NamedTuple):
    """(fork) 数据管理页对账用的几列 (见 ``ResourceStore.list_refs``)."""

    url: str
    file_path: str
    mime_type: str | None


@dataclass(frozen=True)
class RestoreFailure:
    """取回原图失败. ``permanent``: 确定性失败 (占位图、404/410、不是图片、尺寸不符), 记失败时间并退避;
    ``download``: 连接失败 / 超时等瞬时下载失败 (不退避, 连续多次熔断); 其余 (写回失败等本地问题) 两者皆否."""

    reason: str
    permanent: bool = False
    download: bool = False

    def __str__(self) -> str:
        return self.reason


EXTRAFANART_CONCURRENCY = 4


def unscaled_size(record: Resource, path: Path) -> tuple[int, int] | None:
    """判裁切用的尺寸. 原图与超分成品分开存, 盘上是原图就直接量; 只有早先就地覆盖的旧资源才按记录的倍率除回.

    只量盘上那份会让超分过的图在下次物化时按放大后的高度比较, 有缓存时阈值失效. 超分输出是
    精确整数倍, 除回与当初记下等价, 且对升级前就已超分的行同样成立.

    倍率缺失或非正、盘上读不出尺寸、除回得 0, 一律退回量盘上那份.
    """
    size = probe_size(path)
    if size is None:
        return None
    sr = (record.meta or {}).get("sr")
    if isinstance(sr, dict) and "file" in sr:
        return size  # 原图与成品分开存: 盘上就是超分前的尺寸
    scale = sr.get("scale") if isinstance(sr, dict) else None
    if not isinstance(scale, int) or scale <= 0:
        return size
    reduced = (size[0] // scale, size[1] // scale)
    return reduced if reduced[0] > 0 and reduced[1] > 0 else size


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _prune_empty_dirs(start: Path, stop: Path) -> None:
    """从 ``start`` 向上删掉已空的目录, 到 ``stop`` (不含) 为止; 遇到非空目录结束."""
    current = start
    while current != stop and stop in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _unregistered_files(root_dir: Path, root: Path, known: set[Path], min_age_seconds: float) -> list[tuple[Path, int]]:
    """(fork) 遍历 ``root_dir``, 返回够旧、不在 ``known`` 里的文件与字节数. 整树 ``os.walk``, 在线程里调用."""
    now = datetime.now(UTC).timestamp()
    candidates: list[tuple[Path, int]] = []
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames if not _is_link_or_junction(here / d)]
        for name in filenames:
            path = here / name
            try:
                if _is_link_or_junction(path):
                    continue
                real = path.resolve()
                if not real.is_relative_to(root) or real in known:
                    continue
                stat = real.stat()
                if now - stat.st_mtime < min_age_seconds:
                    continue
            except OSError:
                continue
            candidates.append((real, stat.st_size))
    return candidates


def is_user_import(record: Resource) -> bool:
    """用户手动导入的原件 (本 fork)."""
    return (record.meta or {}).get("op") == USER_IMPORT_OP


def _stamp_flagged(record: Resource) -> bool:
    """(fork) javdb 水印: 这行核出过带水印 (``META_STAMP``)."""
    placeholder = (record.meta or {}).get(META_PLACEHOLDER)
    return isinstance(placeholder, dict) and META_STAMP in placeholder


def _broken_flagged(record: Resource) -> bool:
    """(fork) 存量体检 (``media/image_upkeep``) 标过的坏文件: 网页当图片存下来的、截断的图."""
    mark = (record.meta or {}).get(META_PLACEHOLDER)
    return isinstance(mark, dict) and META_BROKEN in mark and mark.get("sha256") == record.content_hash


def _shared_flagged(record: Resource) -> bool:
    """(fork) 自动规则 ``shared_url`` (``media/placeholder_auto``) 标过的行: 它没有哈希裁决, 只认这个标记."""
    mark = (record.meta or {}).get(META_PLACEHOLDER)
    return isinstance(mark, dict) and mark.get("by") == "auto:shared_url" and mark.get("sha256") == record.content_hash


def _has_provenance(record: Resource) -> bool:
    """记录本身有保留价值: 带落盘位置 / 重下历史 / 另存的旧超分结果, 或本机文件已被清 / 已丢."""
    meta = record.meta or {}
    local = meta.get(META_LOCAL)
    state = local.get("state") if isinstance(local, dict) else None
    return bool(
        meta.get(META_PLACED)
        or meta.get(META_HISTORY)
        or meta.get(META_SR_LEGACY)
        or meta.get(META_SR_EXTRA)
        or state in (LOCAL_OFFLOADED, LOCAL_MISSING)
    )


def is_pathless_url(url: str) -> bool:
    """http(s) 网址没有路径 (空或只有 ``/``): 站点给了图床根地址或空 src, 不是文件. (fork)

    只看路径: ``https://host/?url=...`` 这类靠查询串取图的形态不支持, 也会被当作没有路径."""
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and parts.path in ("", "/")


def internal_url_hash(url: str) -> str | None:
    """内部 URL 的 hash; 非内部 URL 返回 None. 查询串与额外路径段一律剥离."""
    prefix = f"{RESOURCE_URL_PREFIX}/"
    if not url.startswith(prefix):
        return None
    token = url[len(prefix) :].split("?", 1)[0].split("/", 1)[0]
    return token or None


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:16]


URL_HASH_PATTERN = r"^[0-9a-f]{16}$"
"""资源 hash 的形状, 与 ``_url_hash`` 一致; 路由按它约束路径参数, 查询按它拒绝越出分片的输入."""

_URL_HASH_RE = re.compile(URL_HASH_PATTERN)


def derived_locator(src_url: str, op: str, args: str) -> str:
    # 同一 (src_url, op, args) 恒得同一 locator, 无需反推 url.
    inner = hashlib.sha256(src_url.encode()).hexdigest()
    return f"derived:{inner}:{op}:{args}"


def _guess_ext(url: str) -> str:
    path = url.split("?")[0]
    ext = Path(path).suffix.lower()
    if ext and len(ext) <= 5:
        return ext
    return ".bin"


@dataclass
class AcquireResult:
    success: bool
    path: Path | None = None
    used_url: str | None = None
    failed: list[str] | None = None


@dataclass
class ResourcePurge:
    """``purge_urls`` 的结果: 删除条数、释放字节数与失败项 (locator, 原因)."""

    removed: int = 0
    freed_bytes: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class _LockEntry:
    lock: asyncio.Lock
    waiters: int = 0


@dataclass(frozen=True)
class ResolvedSource:
    """处理入口的源解析结果: 底层 locator 与本地文件."""

    locator: str
    path: Path


class UpscaleOutcome(StrEnum):
    """``SKIPPED`` 表示盘上已是记录所指的那份字节, 调用方不应计作失败."""

    UPSCALED = "upscaled"
    SKIPPED = "skipped"
    FAILED = "failed"
    NO_ORIGINAL = "no_original"
    """记录带 ``sr`` 标记而没有留存原图 (标记早于原图留存): 要重新超分得先 ``restore_original``."""


def _import_problem(path: Path) -> str | None:
    """(fork) 用户给的图有什么问题 (``ImageRejected`` 的 code); 没有返回 ``None``."""
    defect = content_defect(path)
    if defect == DEFECT_WEB_PAGE:
        return "image_web_page"
    if defect == DEFECT_TRUNCATED:
        return "image_truncated"
    if defect is not None or not is_image_mime(detect_media_type(path)) or probe_size(path) is None:
        return "image_unrecognized"
    return "image_gray_tail" if gray_tail(path) else None


@dataclass(frozen=True)
class DownloadProblem:
    """(fork) 一个网址没取到的原因."""

    cause: str
    """``network`` (连不上 / 中断) / ``http`` (状态码) / ``gone`` (来源已没有) / ``broken`` (不是完好的图) / ``rejected`` (下到了但不采用)."""
    status: int | None = None
    transient: bool = False
    """过一会再试可能就好."""
    held_until: datetime | None = None
    """连不上, 到这个时间才再取 (``media/fetch_backoff.py``)."""


_LOCAL_FAILURES: ContextVar[list[str] | None] = ContextVar("resource_local_failures", default=None)


_REQUESTED: ContextVar[set[str] | None] = ContextVar("resource_requested", default=None)
"""(fork) 本任务里真发过请求的网址: 同一任务里再要同一张被退避挡住时, 保留真请求的失败原因 (它照常计一次自动重试)."""


class _SizeSeen(NamedTuple):
    sha256: str
    size: int
    dims: tuple[int, int] | None


_SIZE_REJECTED: ContextVar[dict[tuple[str, str | None], _SizeSeen] | None] = ContextVar(
    "resource_size_rejected", default=None
)
"""(fork, Q593) 本任务里按大小 / 尺寸 / 清单判成不采用的 (网址, 类别) → 内容哈希、大小、像素: 同一任务里再要这张图,
不管带不带大小判据都先拿这笔重新判, 仍不采用的不再下第二遍. 不跨任务 (判据与内容都可能变)."""


class _Judged(NamedTuple):
    check: str
    cause: str
    code: int | None
    stamped: bool
    sha256: str | None


_JUDGED: ContextVar[dict[str, _Judged] | None] = ContextVar("resource_judged", default=None)
"""(fork, Q593) 本任务里下过、判定与大小判据无关地不采用的网址 (占位图、水印图、坏文件、上游没有). 下载失败不记.
和 ``_SIZE_REJECTED`` 一样是刚判过的结果: ``retry_scope`` 与 ``recheck_hours=0`` 只让持久记录作废, 不让它作废."""


def track_local_failures() -> list[str]:
    """(fork) 从现在起把本上下文 (含它起的子任务) 里写盘 / 写库没写成的网址记进返回的列表."""
    failures: list[str] = []
    _LOCAL_FAILURES.set(failures)
    _REQUESTED.set(set())
    _SIZE_REJECTED.set({})  # (fork, Q593)
    _JUDGED.set({})  # (fork, Q593)
    return failures


_PROBLEMS_KEPT = 4000


def _problem_of(check: str, info: Mapping[str, object], status: int | None) -> tuple[str, int | None, bool]:
    """(fork) ``_acquire_locked.rejected`` 的参数换成 ``_note_problem`` 的."""
    failed = info.get("download") == "failed"
    status = status if status is not None else cast("int | None", info.get("status"))
    if check == CHECK_SOURCE_GONE:
        return "gone", status, False
    if "defect" in info:
        return "broken", status, failed
    if not failed:
        return "rejected", status, False
    if status is None or status < 400:
        return "network", None, True
    return "http", status, status == 429 or status >= 500


class ResourceStore:
    def __init__(self, engine: AsyncEngine, base_dir: Path, *, write_lock: asyncio.Lock | None = None):
        self._engine = engine
        # 下载时判为上游占位图的网址 (界面代理据此直接回「没有图」, 不再每次去上游取, Q201), 有上限.
        # 网址 -> 记下时的墙钟时间 ``time.time()``; 过了 ``PLACEHOLDER_RETRY_HOURS`` 作废 (上游可能已换成正式图).
        # 落盘到数据目录 ``upstream_placeholders.json``: 只放内存时, 每次重启 (开发版常重启) 都会清空,
        # 重启后的第一次打开详情页又去上游取一遍 (Q201 复发).
        self._upstream_placeholders: OrderedDict[str, float] = OrderedDict()
        self._placeholder_memory_path = base_dir.parent / _PLACEHOLDER_MEMORY_FILE
        self._rejections = RejectionLedger(base_dir.parent)  # (fork) 下到了但不采用的网址
        self._problems: dict[str, DownloadProblem] = {}  # (fork) 本进程里每个网址最近一次没取到的原因
        # (fork, Q510) 本进程里从 ``.internal`` 放回库的网址 -> 放回时刻. 删掉过行号最大的行之后新行会复用行号, 单靠行号认不出.
        self._adopted_at: dict[str, datetime] = {}
        self._placeholder_dirty = False  # (fork) 占位记录有未落盘的变动
        self._placeholder_flush_handle: asyncio.TimerHandle | None = None
        self._write_lock = write_lock if write_lock is not None else asyncio.Lock()
        self._base_dir = base_dir
        self._guards: dict[str, _LockEntry] = {}
        self._guards_lock = asyncio.Lock()
        base_dir.mkdir(parents=True, exist_ok=True)
        self._ledger = PlaceholderLedger(base_dir.parent)
        self._ledger.sweep()  # (fork) 启动时清掉待审清单里按网址就认得出的预览缩略图 / 「无图」项
        self._load_placeholder_memory()

    def _session(self) -> AsyncSession:
        return new_session(self._engine)

    @asynccontextmanager
    async def _write_session(self) -> AsyncGenerator[AsyncSession]:
        async with self._write_lock, self._session() as session:
            # 排队等待期间必须保留正式路径, 包括其他连接占有 SQLite 写锁的情况.
            await acquire_write_lock(session)
            yield session

    @asynccontextmanager
    async def _serialized(self, locator: str) -> AsyncGenerator[None]:
        """按 locator 串行内容写入; 无人在用时回收条目, 长跑的进程不积累锁."""
        async with self._guards_lock:
            entry = self._guards.get(locator)
            if entry is None:
                entry = _LockEntry(asyncio.Lock())
                self._guards[locator] = entry
            entry.waiters += 1
        try:
            async with entry.lock:
                yield
        finally:
            async with self._guards_lock:
                entry.waiters -= 1
                if entry.waiters == 0:
                    del self._guards[locator]

    def _compute_path(self, url: str, ext: str | None = None) -> Path:
        h = _url_hash(url)
        suffix = ext if ext is not None else _guess_ext(url)
        if suffix and not suffix.startswith("."):
            suffix = f".{suffix}"
        return self._base_dir / h[:2] / f"{h}{suffix}"

    def _relative_path(self, full_path: Path) -> str:
        # 必须用 POSIX 分隔符; 否则 Windows 反斜杠路径与 GLOB '{h[:2]}/{h}.*' 匹配不到.
        return full_path.relative_to(self._base_dir).as_posix()

    # ---- (fork) 弃置片的文件: 允许读写的根与打包 / 还原用的查询 ----

    def tree_root(self, tree: str) -> Path | None:
        """``resources`` / ``resources-sr`` 两棵缓存树的根目录."""
        return {"resources": self._base_dir, "resources-sr": self.sr_dir}.get(tree)

    def contains(self, path: Path) -> bool:
        """``path`` (解析后, 含 ``..``、盘符、链接) 是否在缓存目录之内: 两棵原树与 ``discarded/`` 里对应的两棵."""
        try:
            real = path.resolve()
            roots = (self._base_dir, self.sr_dir, self.data_dir / DISCARDED_RESOURCES, self.data_dir / DISCARDED_SR)
            return any(real != root.resolve() and real.is_relative_to(root.resolve()) for root in roots)
        except OSError, ValueError:
            return False

    def within_tree(self, tree: str, rel: str) -> bool:
        """``rel`` 是 ``tree`` 这棵缓存树里的相对路径 (不是绝对路径、不越出这棵树、不是 ``discarded/``)."""
        root = self.tree_root(tree)
        if root is None or not rel or Path(rel).is_absolute() or Path(rel).drive or is_discarded_rel(rel):
            return False
        try:
            real, base = (root / rel).resolve(), root.resolve()
        except OSError, ValueError:
            return False
        return real != base and real.is_relative_to(base)

    def safe_row_paths(self, file_path: str, meta: object) -> bool:
        """一条外来资源行 (``.internal`` 清单) 里的路径是否都在各自的缓存树内."""
        if not self.within_tree("resources", file_path):
            return False
        for key in SR_META_KEYS:
            block = meta.get(key) if isinstance(meta, dict) else None
            info = block.get("file") if isinstance(block, dict) else None
            path = info.get("path") if isinstance(info, dict) else None
            if path is not None and not (isinstance(path, str) and self.within_tree("resources-sr", path)):
                return False
        return True

    async def list_discarded_rows(self) -> list[Resource]:
        """文件路径在 ``discarded/`` 里的资源行 (启动对账用, 不扫全表)."""
        async with self._session() as session:
            stmt = select(Resource).where(col(Resource.file_path).op("GLOB")(f"{DISCARDED_DIRNAME}/*"))
            return list((await session.exec(stmt)).all())

    async def adopt_row(self, values: dict[str, Any]) -> bool:
        """从 ``.internal`` 清单把一条资源记录放回库里; 网址已有记录则不动 (返回假)."""
        url = str(values["url"])
        known = ("url", "file_path", "content_hash", "size", "mime_type", "meta", "downloaded_at")
        clean = {key: values[key] for key in known if key in values}  # 包是外来数据: 别的字段一律不收
        if not self.safe_row_paths(str(clean.get("file_path") or ""), clean.get("meta")):
            logger.warning("adopted resource skipped: path escapes the cache directories", url=url)
            return False
        async with self._serialized(url), self._write_session() as session:
            if (await session.exec(select(Resource).where(Resource.url == url))).first() is not None:
                return False
            session.add(Resource.model_validate(clean))
            await session.commit()
            self._adopted_at[url] = datetime.now(UTC)  # (fork, Q510)
            return True

    def adopted_after(self, url: str, when: datetime) -> bool:
        """(fork, Q510) 这个网址的行是不是 ``when`` 之后才放回库里的 (只记本进程里放回的)."""
        at = self._adopted_at.get(url)
        return at is not None and at > when

    async def max_row_id(self) -> int:
        """(fork, Q510) 资源表现在最大的行号; 空表是 0."""
        async with self._session() as session:
            stmt = sa_select(func.max(col(Resource.id)))
            found = (await (await session.connection()).execute(stmt)).scalar()
        return int(found or 0)

    def full_path(self, resource: Resource) -> Path:
        rel = resource.file_path
        return (self.data_dir if is_discarded_rel(rel) else self._base_dir) / rel

    @property
    def data_dir(self) -> Path:
        return self._base_dir.parent

    @property
    def ledger(self) -> PlaceholderLedger:
        """疑似占位待审清单与用户裁决 (数据目录下, 见 ``placeholders`` 模块)."""
        return self._ledger

    def _row_is_placeholder(self, record: Resource) -> bool:
        """行里存的内容是已知占位图 (内置表, 或用户确认过的哈希). 用户手动导入的图不判 (本 fork)."""
        if is_user_import(record):
            return False
        return (
            is_placeholder_sha256(record.content_hash, self._ledger.confirmed_placeholder())
            or is_no_image_name(
                record.url
            )  # (fork) 网址文件名是「无图」(img_no / noimage ...) 的也当占位图, 缓存命中不再提供
            or (_stamp_flagged(record) and is_watermarked_url(record.url))  # (fork) javdb 水印
            or _broken_flagged(record)  # (fork) 体检认出的坏文件
            or _shared_flagged(record)  # (fork) 多个番号共用同一网址, 与完整度同一口径
        )

    async def _mark_placeholder_locked(self, record: Resource) -> None:
        """给占位行打 ``meta["placeholder"]`` (只追加: 不删行、不删文件); 已打过不再写."""
        if isinstance((record.meta or {}).get(META_PLACEHOLDER), dict):
            return
        logger.warning("resource row holds a known placeholder image", url=record.url, sha256=record.content_hash)
        now = datetime.now(UTC).isoformat()
        await self._patch_meta_locked(
            record.url, {META_PLACEHOLDER: {"sha256": record.content_hash, "detected_at": now}}, ()
        )

    async def resolve(self, url: str) -> Path | None:
        record = await self.get_by_url(url)
        if record is None:
            return None
        if not self._row_is_placeholder(record):
            full_path = self.full_path(record)
            if full_path.exists():
                return full_path
        async with self._serialized(url):
            return await self._resolve_locked(url)

    async def _resolve_locked(self, url: str) -> Path | None:
        """记录在且文件在才命中. 占位图的行 (内容哈希命中占位表) 当作没有这张图: 打上标记, 返回 ``None``."""
        record = await self.get_by_url(url)
        if record is None:
            return None
        if self._row_is_placeholder(record):
            await self._mark_placeholder_locked(record)
            return None
        return await self._existing_path_locked(record)

    async def _existing_path_locked(self, record: Resource) -> Path | None:
        full_path = self.full_path(record)
        if full_path.exists():
            return full_path
        # 文件不在不等于记录没用: URL 与哈希、下载时间留着, 之后按 URL 重下并更新同一行 (见 ``_acquire_locked``).
        logger.warning("resource file missing, record kept", url=record.url, path=str(full_path))
        await self._note_local_state(record, LOCAL_MISSING)
        return None

    async def _note_local_state(self, record: Resource, state: str, **extra: object) -> None:
        """记下本机文件状态; 已是 ``offloaded`` 的不降为 ``missing`` (主动清理的原因比「丢了」更有信息); 状态没变不写库."""
        current = (record.meta or {}).get(META_LOCAL)
        current_state = current.get("state") if isinstance(current, dict) else None
        if current_state == state or (state == LOCAL_MISSING and current_state == LOCAL_OFFLOADED):
            return
        await self._patch_meta_locked(
            record.url, {META_LOCAL: {"state": state, "at": datetime.now(UTC).isoformat(), **extra}}, ()
        )

    async def acquire(
        self,
        url: str,
        client: WebClient,
        *,
        egress: EgressPolicy | None = None,
        max_bytes: int | None = None,
        image_only: bool = False,
        recheck_hours: float | None = None,
        kind: ResourceKind | None = None,
        size_policy: SizePolicy | None = None,
        verdict_out: list[str] | None = None,  # (fork) 下架片剧照兜底
    ) -> Path | None:
        """``egress`` / ``max_bytes`` 原样交给下载通道: URL 来自第三方数据时由调用方给出策略.
        ``image_only`` 只约束本次下载: 内容不是图片时丢弃下载结果, 不写入记录; 缓存命中照常返回.

        缓存命中还要过本地完整性: 盘上大小与记录不符判为损坏, 按 URL 重下 (旧值进 ``history``).
        ``recheck_hours`` 给定 (重刮流程传入) 时, 图片距上次核对远端超过这么多小时再发一次 HEAD 比对, 有变化才重下;
        ``None`` 不核对远端. ``kind="video"`` 声明这是视频 (记录的 mime 同样可判): 视频不发 HEAD, 也不按大小判占位.

        占位图 (见 ``placeholders``): 下载的内容哈希命中占位表, 或重定向终址命中占位标记, 一律不采用 (首次不写记录, 重下不替换);
        已存的行内容哈希命中占位表时当作没有这张图 (返回 ``None``, 行与文件保留并打 ``meta["placeholder"]``).
        ``size_policy`` 给定时 (调用方从设置构造, 见 ``size_policy_from_config``): ``kind`` 为图片类别
        (cover / poster / fanart / actor / other) 的新文件小于该类别的下限、或重下时小于旧文件的比例阈值, 判为疑似占位:
        同样不采用, 并记进待审清单 (``ledger``), 等用户裁决. 不给则不按大小判 (只认哈希与终址).
        """
        # 内部 URL 是对既有 Resource 的引用: 直接解析本地文件, 不下载也不写记录.
        internal = internal_url_hash(url)
        if internal is not None:
            found = await self.get_by_url_hash(internal)
            return found[1] if found else None

        # (fork) 只有图床根地址的网址 (``https://c0.jdbstatic.com/``) 不指向任何文件, 不发请求 (Q206).
        if is_pathless_url(url):
            logger.warning("resource url has no path, skipped", url=url)
            return None

        # 同一 URL 的内容写入串行: 一起到达的调用都判缓存未命中, 若各自下载并改名到同一路径,
        # 后写会覆盖先写 (含先写方刚做完的就地超分), 而先写方的记录仍然作数.
        async with self._serialized(url):
            try:
                return await self._acquire_locked(
                    url,
                    client,
                    egress=egress,
                    max_bytes=max_bytes,
                    image_only=image_only,
                    recheck_hours=recheck_hours,
                    kind=kind,
                    size_policy=size_policy,
                    verdict_out=verdict_out,  # (fork) 下架片剧照兜底
                )
            except (
                OSError,
                SQLAlchemyError,
            ) as exc:  # (fork) 写盘 / 写库出错只算这一张暂时失败, 不连累整部片的图片步骤
                self._note_local_failure(url, exc)
                if verdict_out is not None:
                    verdict_out.extend((CHECK_CHANGED_UNFETCHED, VERDICT_TRANSIENT))
                return await self._file_on_hand(url)

    def _note_local_failure(self, url: str, exc: BaseException) -> None:
        logger.warning("resource could not be written locally", url=url, error=str(exc))
        self._note_problem(url, "local", transient=True)
        if (failures := _LOCAL_FAILURES.get()) is not None:
            failures.append(url)

    async def _file_on_hand(self, url: str) -> Path | None:
        """(fork) 写入失败后库里原来那份还能用就照用."""
        try:
            record = await self.get_by_url(url)
        except SQLAlchemyError:
            return None
        if record is None or self._row_is_placeholder(record):
            return None
        path = self.full_path(record)
        return path if self._matches_record(path, record) else None

    def problem(self, url: str) -> DownloadProblem | None:
        """(fork) ``url`` 最近一次没取到的原因; 取到过或没试过为 ``None``."""
        return self._problems.get(url)

    def not_adopted(self, url: str) -> bool:
        """(fork) ``url`` 取过而判定不采用 (水印图、占位图等) 或来源已没有: 本进程里最近一次的答复, 没有时看仍有效的拒收记录.
        「来源没有」指 404 / 410: 这张退出封套候选, 网址仍在快照里, 以后下到了会回来.
        一时没下到的 (连不上、5xx、429、截断) 不算."""
        if (problem := self._problems.get(url)) is not None:
            return problem.cause in ("rejected", "gone")
        item = self._rejections.lookup(url)
        return item is not None and not (item.sha256 is not None and item.sha256 in self._ledger.confirmed_normal())

    async def is_placeholder_address(self, url: str) -> bool:
        """(fork, Q573) 这个网址给的是占位图: 看网址就认得出, 或本机下它时认出过 (库里存的行、拒收记录、占位记录)."""
        if _is_placeholder_url(url):
            return True
        if (record := await self.get_by_url(url)) is not None:
            flagged = META_PLACEHOLDER in (record.meta or {})
            # 用户把这个哈希反判成正常图之后, 行上残留的标记不再作数
            flagged = flagged and record.content_hash not in self._ledger.confirmed_normal()
            return self._row_is_placeholder(record) or flagged
        return url in self._upstream_placeholders or self._rejections.was_placeholder(url)

    def _note_problem(
        self,
        url: str,
        cause: str,
        status: int | None = None,
        *,
        transient: bool = False,
        held_until: datetime | None = None,
    ) -> None:
        self._problems.pop(url, None)
        self._problems[url] = DownloadProblem(cause, status, transient, held_until)
        while len(self._problems) > _PROBLEMS_KEPT:
            del self._problems[next(iter(self._problems))]

    async def _acquire_locked(
        self,
        url: str,
        client: WebClient,
        *,
        egress: EgressPolicy | None,
        max_bytes: int | None,
        image_only: bool,
        recheck_hours: float | None = None,
        kind: ResourceKind | None = None,
        size_policy: SizePolicy | None = None,
        verdict_out: list[str] | None = None,  # (fork) 下架片剧照兜底
    ) -> Path | None:
        # 缓存命中: 记录 + 文件存在, 再过本地大小与 (图片) 远端核对. 不看哈希: 超分是就地覆盖, 哈希每次都会变.
        # 唯一看哈希的是占位图: 命中占位表的行当作没有 (按核对间隔重试下载, 上游换成正常图才替换).
        before = self._problems.pop(url, None)  # (fork)
        record = await self.get_by_url(url)
        cached: Path | None = None
        placeholder_row = False
        # (fork) 按旧规则打过水印标记、现在不算带水印来源的行 (演员头像): 摘掉标记照缓存用, 不再重下
        if record is not None and _stamp_flagged(record) and not is_watermarked_url(record.url):
            await self._patch_meta_locked(url, {}, (META_PLACEHOLDER,))
            record = await self.get_by_url(url)
        if record is not None:
            if self._row_is_placeholder(record):
                await self._mark_placeholder_locked(record)
                placeholder_row = True
                record = await self.get_by_url(url) or record
                if not self._placeholder_retry_due(record, recheck_hours):
                    self._note_problem(url, "gone")  # (fork)
                    if verdict_out is not None:
                        verdict_out.append(CHECK_SOURCE_GONE)  # (fork) 已知占位图的行: 与刚下到占位图同义
                        if _stamp_flagged(record):
                            verdict_out.append(VERDICT_STAMPED)
                    return None
            else:
                cached = await self._existing_path_locked(record)
                if cached is not None and await self._stamp_row_locked(record, cached):  # (fork) javdb 水印
                    if verdict_out is not None:
                        verdict_out.extend((CHECK_CHANGED_UNFETCHED, VERDICT_STAMPED))
                    return None
        reason: str | None = None
        detail: dict[str, object] | None = None
        if cached is not None and record is not None:
            reason, detail = await self._check_cached(
                url, cached, record, client, egress=egress, recheck_hours=recheck_hours, kind=kind
            )
            if reason is None:
                return cached
        # 本地文件丢了 / 损坏而要重下: 上次重下拿到占位图或 404 的, 按核对间隔节流, 不是每次取图都去撞一遍上游.
        local_problem = (
            record is not None
            and not placeholder_row
            and not self._is_video(record, kind)  # 预告片的记录不因远端应答而改 (见 ``known_offloaded``)
            and (cached is None or reason == REASON_LOCAL_SIZE_MISMATCH)
        )
        if local_problem and record is not None and self._rejected_recently(record, recheck_hours):
            logger.info("resource re-download throttled after upstream rejection", url=url)
            last = (record.meta or {}).get(META_REMOTE, {})  # (fork)
            failed = (last.get("detail") or {}).get("download") == "failed"
            self._note_problem(url, "network" if failed else "gone", transient=failed)
            if verdict_out is not None:  # (fork) 下架片剧照兜底
                stored = (record.meta or {}).get(META_REMOTE, {})
                verdict_out.append(str(stored.get("check", CHECK_CHANGED_UNFETCHED)))
                if (stored.get("detail") or {}).get(
                    "download"
                ) == "failed":  # (fork) 上次是瞬时失败: 同样标记, 不误判成已下架
                    verdict_out.append(VERDICT_TRANSIENT)
            return None
        # (fork) 首次就拿到占位图时没有资源行, 库里没有节流记录: 内存占位表 (24 小时过期) 命中就不再去撞上游 (Q205).
        # 已有占位行的走上面按核对间隔的节流, 不在此处拦, 以免挡住重刮要求的重试.
        if not placeholder_row and self.is_upstream_placeholder(url, recheck_hours=recheck_hours):
            logger.info("resource known upstream placeholder, not downloading again", url=url)
            self._note_problem(url, "gone")  # (fork)
            if verdict_out is not None:
                verdict_out.append(
                    CHECK_SOURCE_GONE
                )  # (fork) 与已有占位行的分支同义: 剧照兜底按「已下架」判, 不当瞬时失败
            return cached if reason == REASON_REMOTE_CHANGED else None
        # (fork) 上次下到了但判定不采用 (占位图、水印图等): 沿用结论, 不再下载. 远端变了的 (内容可能换了) 照常下.
        if (
            cached is None
            and reason != REASON_REMOTE_CHANGED
            and recheck_hours != 0  # 0: 调用方要求现在就核对
            and (known := self._known_rejection(url)) is not None
        ):
            logger.debug("resource rejected before, not downloading again", url=url, reason=known.reason)
            self._note_problem(url, "gone" if known.check == CHECK_SOURCE_GONE else "rejected")  # (fork)
            if verdict_out is not None:
                verdict_out.append(known.check)
                if known.stamped:
                    verdict_out.append(VERDICT_STAMPED)
            return None
        # 重下失败时: 本地损坏的文件不能当作命中; 只是远端变了, 现有文件仍可用.
        fallback = cached if reason == REASON_REMOTE_CHANGED else None
        # (fork, Q593) 下到过的图要拿来比的旧文件大小 (比例判据用)
        old_size = (
            record.size if record is not None and not placeholder_row and not self.has_legacy_marker(record) else None
        )
        if (
            judged := (_JUDGED.get() or {}).get(url)
        ) is not None and judged.sha256 not in self._ledger.confirmed_normal():
            logger.debug("resource judged earlier in this task, not downloading again", url=url)
            self._note_problem(url, judged.cause, judged.code)
            if verdict_out is not None:
                verdict_out.append(judged.check)
                if judged.stamped:
                    verdict_out.append(VERDICT_STAMPED)
            return fallback
        if (seen := (_SIZE_REJECTED.get() or {}).get((url, kind))) is not None and self._rejects_seen(
            url, kind, seen, size_policy, record, old_size
        ):
            logger.debug("resource judged by size earlier in this task, not downloading again", url=url)
            self._note_problem(url, "rejected")
            if verdict_out is not None:
                verdict_out.append(CHECK_CHANGED_UNFETCHED)
            return fallback
        seen_dims: tuple[int, int] | None = None  # (fork, Q593) 下到的图的像素, 下载后填
        # (fork) 上次答复没有 / 连不上 (预告片只看没有) 且还没到再试的时间: 不发请求, 结论与这次下载失败一样 (换来源 / 兜底照走).
        # 用户要求重新取图 (``retry_scope``) 或现在就核对 (``recheck_hours=0``) 不拦. 存档副本另有自己的负缓存.
        if (wait := await self._held_back(url, record, kind, recheck_hours)) is not None:
            gone = wait.cause == "gone"
            if url in (_REQUESTED.get() or ()) and before is not None:  # 本任务真请求过: 原因照旧
                self._problems[url] = before
            else:
                self._note_problem(
                    url,
                    "gone" if gone else "network",
                    wait.status,
                    transient=not gone,
                    held_until=None if gone else wait.until,
                )
            if verdict_out is not None:
                verdict_out.extend((CHECK_SOURCE_GONE,) if gone else (CHECK_CHANGED_UNFETCHED, VERDICT_TRANSIENT))
            return fallback

        async def rejected(
            check: str,
            info: dict[str, object],
            outcome: str,
            *,
            status: int | None = None,
            content_type: str | None = None,
            size: int | None = None,
            sha256: str | None = None,
        ) -> Path | None:
            """这次下载不采用: 现有文件与记录原样保留, 记下核对时间, 同一网址按核对间隔节流 (不每次重下).
            ``outcome`` 等是给第一层 ``resource_fetches`` 的观测 (不影响判定)."""
            if verdict_out is not None:
                verdict_out.append(check)  # (fork)
                # (fork) 下架片剧照兜底: 瞬时失败 (不是上游答复的「没有」) 另作标记
                if info.get("download") == "failed":
                    verdict_out.append(VERDICT_TRANSIENT)
            if outcome == rc.OUTCOME_PLACEHOLDER_REJECTED:
                self._note_upstream_placeholder(url)
            # (fork, Q593) 按大小 / 尺寸 / 清单拒的: 本任务里记一下
            by_size = info.get("suspect") not in (None, META_STAMP) and not info.get("download")
            if by_size and sha256 is not None and size is not None and (memo := _SIZE_REJECTED.get()) is not None:
                memo[(url, kind)] = _SizeSeen(sha256, size, seen_dims)
            cause, code, transient = _problem_of(check, info, status)  # (fork)
            self._note_problem(url, cause, code, transient=transient)
            # (fork, Q593) 其余判出来的结论 (不是下载失败, 也不是瞬时的) 本任务里同样记一下
            if not by_size and not transient and not info.get("download") and (judged_now := _JUDGED.get()) is not None:
                stamped = info.get("suspect") == META_STAMP
                judged_now[url] = _Judged(check, cause, code, stamped, sha256)
            # (fork) 只按大小怀疑的 (min_bytes / ratio) 随设置与下一份内容而变, 不记; 水印疑似记
            remembered = outcome in _REMEMBERED_REJECTIONS or info.get("suspect") == META_STAMP
            if remembered and not info.get("download"):
                self._rejections.note(
                    url,
                    check,
                    str(info.get("suspect") or info.get("defect") or outcome),
                    stamped=info.get("suspect") == META_STAMP,
                    sha256=sha256,
                    placeholder=outcome == rc.OUTCOME_PLACEHOLDER_REJECTED and kind != "actor",
                )
            await rc.note_resource_fetch(
                url,
                outcome,
                kind=kind,
                http_status=status,
                content_type=content_type,
                size=size,
                sha256=sha256,
                detail={"check": check, **info},
            )
            # (fork) 刚记下的这次连不上起了再试间隔: 自动重试排到它之后
            waits = transient and code is None and not self._own_retry_rules(url, record, kind)
            if waits and (next_try := pending_backoff(await rc.fetch_history(url))) is not None:
                self._note_problem(url, cause, code, transient=True, held_until=next_try.until)
            await self._note_rejected(
                url,
                placeholder_row=placeholder_row,
                remote_changed=reason == REASON_REMOTE_CHANGED,
                local_problem=local_problem,
                check=check,
                info=info,
                pending=detail,
            )
            return fallback

        dest = self._compute_path(url)
        dest.parent.mkdir(parents=True, exist_ok=True)

        # 下载. 失败可能是站点拦下指纹 (403/406, 见 net/http.py 的轮换), 也可能是上游本来就没有图;
        # 两种失败都不写资源记录, 这里给出资源层的告警, 与上游的请求级日志区分开.
        #
        # 下载只写临时文件, 取得写入资格后才替换正式路径.
        # 临时文件保留原扩展名: download 的实现可能按扩展名决定写出的格式.
        tmp = dest.with_name(f"{dest.stem}.{uuid4().hex}.part{dest.suffix}")
        # 上游改派占位图时下载通道在应答头到达后即放弃, 不读正文: 终址取自这次 GET, 不另发 HEAD 探测.
        placeholder: list[str] = []
        statuses: list[int] = []
        failed_why: list[str] = []  # (fork)
        info_out: list[RemoteInfo] = []

        def reject_placeholder(final_url: str) -> bool:
            if _is_placeholder_url(final_url):
                placeholder.append(final_url)
                return True
            return False

        if (requested := _REQUESTED.get()) is not None:  # (fork)
            requested.add(url)
        try:
            if not await client.download(
                url,
                tmp,
                egress=egress,
                max_bytes=max_bytes,
                reject_final_url=reject_placeholder,
                status_out=statuses,
                failure_out=failed_why,
                info_out=info_out,
            ):
                if placeholder:
                    logger.warning("resource is upstream placeholder", url=url, final_url=placeholder[0])
                    return await rejected(
                        CHECK_SOURCE_GONE,
                        {"final_url": placeholder[0]},
                        rc.OUTCOME_PLACEHOLDER_REJECTED,
                        status=statuses[-1] if statuses else None,
                    )
                logger.warning("resource download failed", url=url, host=urlsplit(url).hostname)
                gone = next((c for c in statuses if is_source_gone(url, c, None)), None)
                if gone is not None:
                    return await rejected(CHECK_SOURCE_GONE, {"status": gone}, rc.OUTCOME_HTTP_ERROR, status=gone)
                return await rejected(
                    CHECK_CHANGED_UNFETCHED,
                    {
                        "download": "failed",
                        "status": statuses[-1] if statuses else None,
                        **({"failure": failed_why[-1]} if failed_why else {}),  # (fork) 退避按它区分连不上
                    },
                    rc.OUTCOME_HTTP_ERROR,
                    status=statuses[-1] if statuses else None,
                )
            mime = detect_media_type(tmp)
            # (fork) 调用方说明了要图片 / 视频时, 网页、播放列表、截断的图不采用
            defect = await asyncio.to_thread(content_defect, tmp) if kind is not None or image_only else None
            if defect is not None:
                logger.warning("downloaded file is broken, not adopted", url=url, defect=defect)
                # 网页多半是站点临时给的 (限流 / 维护 / 确认页): 与截断一样按瞬时失败, 不记拒收
                failed_download = {"download": "failed"} if defect in (DEFECT_TRUNCATED, DEFECT_WEB_PAGE) else {}
                return await rejected(
                    CHECK_CHANGED_UNFETCHED,
                    {"defect": defect, **failed_download},
                    rc.OUTCOME_NOT_IMAGE,
                    content_type=mime,
                )
            if image_only and not is_image_mime(mime):
                logger.warning("resource is not an image", url=url, mime=mime)
                return await rejected(CHECK_CHANGED_UNFETCHED, {"mime": mime}, rc.OUTCOME_NOT_IMAGE, content_type=mime)
            remote = self._remote_meta(info_out[0], CHECK_DOWNLOADED) if info_out else None
            new_hash = self._hash_file(tmp)
            new_size = tmp.stat().st_size
            seen_status = info_out[0].status if info_out else None
            seen_type = (info_out[0].content_type if info_out else None) or mime
            # 哈希是占位图的主判据: 占位图可能出现在任意网址 (含原网址直接回 200 的 printing.jpg).
            if is_placeholder_sha256(new_hash, self._ledger.confirmed_placeholder()):
                logger.warning("resource content is a known placeholder image", url=url, sha256=new_hash)
                return await rejected(
                    CHECK_SOURCE_GONE,
                    {"placeholder_sha256": new_hash},
                    rc.OUTCOME_PLACEHOLDER_REJECTED,
                    status=seen_status,
                    content_type=seen_type,
                    size=new_size,
                    sha256=new_hash,
                )
            # 大小兜底: 只对图片; 视频 (预告片) 不按大小判.
            uncalibrated: dict[str, object] | None = None
            if is_image_mime(mime) and kind != VIDEO_KIND:
                seen_dims = probe_size(tmp)  # (fork)
                if (
                    is_watermarked_url(url) and (stamp := await asyncio.to_thread(carries_stamp, tmp))[0]
                ):  # (fork) javdb 水印: 带水印或判断不了都不采用
                    logger.warning("image carries the source watermark, not adopted", url=url, score=stamp[1])
                    if verdict_out is not None:
                        verdict_out.append(VERDICT_STAMPED)
                    return await rejected(
                        CHECK_CHANGED_UNFETCHED,
                        {"suspect": META_STAMP, "score": stamp[1]},
                        rc.OUTCOME_SUSPECT_REJECTED,
                        status=seen_status,
                        content_type=seen_type,
                        size=new_size,
                        sha256=new_hash,
                    )
                if (small := self._too_small_fanart(seen_dims, kind, size_policy)) is not None:  # (fork) 剧照小图过滤
                    logger.warning("fanart too small, not adopted", url=url, dimensions=small)
                    return await rejected(
                        CHECK_CHANGED_UNFETCHED,
                        {"suspect": "small_dimensions", "dimensions": list(small), "size": new_size},
                        rc.OUTCOME_SUSPECT_REJECTED,
                        status=seen_status,
                        content_type=seen_type,
                        size=new_size,
                        sha256=new_hash,
                    )
                suspect, unsure = self._size_suspect(url, kind, new_size, seen_dims, size_policy, record, old_size)
                if unsure and new_hash not in self._ledger.confirmed_normal():
                    uncalibrated = {"kind": kind, "size": new_size}
                if size_policy is None and self._ledger.is_suspect(url, new_hash):
                    # 没带大小判据的入口 (图片代理、``resolve_source`` 等) 遇到清单里同网址同哈希、还没判为正常的疑似项, 同样不采用.
                    # (带了判据的以判据为准: 用户把下限调低后, 同一张图就该能被采用.)
                    logger.warning("resource is a listed suspect placeholder, not adopted", url=url, sha256=new_hash)
                    return await rejected(
                        CHECK_CHANGED_UNFETCHED,
                        {"suspect": "listed", "size": new_size},
                        rc.OUTCOME_SUSPECT_REJECTED,
                        status=seen_status,
                        content_type=seen_type,
                        size=new_size,
                        sha256=new_hash,
                    )
                if suspect is not None and new_hash not in self._ledger.confirmed_normal():
                    logger.warning(
                        "resource looks like a placeholder (small), not adopted",
                        url=url,
                        kind=kind,
                        size=new_size,
                        old_size=old_size,
                        why=suspect,
                    )
                    self._note_suspect(url, kind, new_size, new_hash, suspect, old_size)
                    return await rejected(
                        CHECK_CHANGED_UNFETCHED,
                        {"suspect": suspect, "size": new_size},
                        rc.OUTCOME_SUSPECT_REJECTED,
                        status=seen_status,
                        content_type=seen_type,
                        size=new_size,
                        sha256=new_hash,
                    )
            unchanged = False
            had_row = False
            prior_hash: str | None = None
            async with self._write_session() as session:
                # 同 URL 已有记录 (文件丢了 / 被主动清掉) 时更新原行并把旧内容记进 history, 不插新行 (url 唯一).
                row = (await session.exec(select(Resource).where(Resource.url == url))).first()
                had_row = row is not None
                prior_hash = row.content_hash if row is not None else None
                if row is None:
                    row = Resource(
                        url=url,
                        file_path=self._relative_path(dest),
                        content_hash=new_hash,
                        size=new_size,
                        mime_type=mime,
                        meta={META_REMOTE: remote} if remote else {},
                    )
                else:
                    unchanged = row.content_hash == new_hash
                    if unchanged and remote and reason == REASON_REMOTE_CHANGED and detail:
                        # 内容没变而 HEAD 与库里所知不同 (HEAD 的长度 / 校验值与 GET 对不上): 把 HEAD 看到的并进 remote,
                        # 下个周期的 HEAD 才会与之一致, 不然每个周期都重下一次.
                        for key, change in detail.items():
                            if isinstance(change, dict) and "now" in change:
                                remote[key] = change["now"]
                    row.meta = self._meta_after_redownload(
                        row,
                        new_hash,
                        reason=REASON_PLACEHOLDER_REPLACED if placeholder_row else reason,
                        detail=detail,
                        remote=remote,
                        content_unchanged=unchanged,
                    )
                    row.file_path = self._relative_path(dest)
                    row.content_hash = new_hash
                    row.size = new_size
                    row.mime_type = mime
                    row.downloaded_at = datetime.now(UTC)
                session.add(row)
                await session.flush()
                await _replace_with_retry(tmp, dest)
                await session.commit()
            if self._upstream_placeholders.pop(url, None) is not None:  # 拿到了正常内容, 以前记下的占位作废
                self._mark_placeholder_dirty()
            self._rejections.forget(url)  # (fork)
            # 第一层观测 (旁路, 失败只记 error): 首次采用 ok; 已有记录的重下按内容有没有变分开记.
            await rc.note_resource_fetch(
                url,
                rc.OUTCOME_OK
                if not had_row
                else (rc.OUTCOME_CONTENT_UNCHANGED if unchanged else rc.OUTCOME_REDOWNLOADED),
                kind=kind,
                http_status=seen_status,
                content_type=seen_type,
                size=new_size,
                sha256=new_hash,
                prior_sha256=prior_hash if had_row else None,
                detail=(
                    {"reason": REASON_PLACEHOLDER_REPLACED if placeholder_row else (reason or "local_missing")}
                    if had_row
                    else None
                ),
            )
            if uncalibrated is not None:
                logger.warning("small image from uncalibrated host adopted, listed for review", url=url, **uncalibrated)
                self._note_suspect(url, kind, new_size, new_hash, REASON_UNCALIBRATED, None)
            else:
                self._forget_suspect(url)  # 同一网址后来被正常采用: 清单里的旧疑似项作废
            if (reason == REASON_REMOTE_CHANGED or placeholder_row) and not unchanged:
                await self._mark_dependents_stale(url)
            return dest
        finally:
            tmp.unlink(missing_ok=True)

    async def _stamp_row_locked(self, record: Resource, path: Path) -> bool:
        """(fork) javdb 水印: 带水印来源的行第一次命中缓存时核一次水印 (``META_STAMP``); 返回这行是不是带水印 (之后当作没有)."""
        if not is_watermarked_url(record.url) or is_user_import(record) or META_STAMP in (record.meta or {}):
            return False
        stamped, score = await asyncio.to_thread(carries_stamp, path)
        now = datetime.now(UTC).isoformat()
        if stamped:
            logger.warning("cached image carries the source watermark, no longer served", url=record.url, score=score)
            await self._patch_meta_locked(record.url, {META_PLACEHOLDER: {META_STAMP: score, "detected_at": now}}, ())
        else:
            await self._patch_meta_locked(record.url, {META_STAMP: {"score": score, "checked_at": now}}, ())
        return stamped

    def _size_suspect(
        self,
        url: str,
        kind: ResourceKind | None,
        size: int,
        dims: tuple[int, int] | None,
        size_policy: SizePolicy | None,
        record: Resource | None,
        old_size: int | None,
    ) -> tuple[str | None, bool]:
        """(fork) 按大小判据判新下到的图: (疑似原因, 是不是未校准主机上的小图, 照常采用但请用户裁决)."""
        if size_policy is None:
            return None, False
        suspect = size_policy.suspect_reason(kind, size, old_size)
        if suspect is None and old_size and record is not None:
            suspect = self._resolution_drop(dims, record, size_policy)  # (fork)
        if suspect == "min_bytes" and not size_calibrated(
            url, kind, self._ledger.calibrated_hosts()
        ):  # (fork) 按数据校准
            # 默认下限只在实测校准过的主机上拒绝小图; 其他主机照常采用 (比例判据仍有效), 只请用户裁决.
            suspect = size_policy.suspect_reason(kind, size, old_size, check_floor=False)
            if suspect is None and old_size and record is not None:
                suspect = self._resolution_drop(dims, record, size_policy)  # (fork)
            return suspect, suspect is None
        return suspect, False

    def _rejects_seen(
        self,
        url: str,
        kind: ResourceKind | None,
        seen: _SizeSeen,
        size_policy: SizePolicy | None,
        record: Resource | None,
        old_size: int | None,
    ) -> bool:
        """(fork, Q593) 本任务里下到过的这张图, 按这次的判据还是不采用吗 (结论与重下一遍一样)."""
        if self._too_small_fanart(seen.dims, kind, size_policy) is not None:
            return True
        if size_policy is None:
            return self._ledger.is_suspect(url, seen.sha256)
        suspect, _ = self._size_suspect(url, kind, seen.size, seen.dims, size_policy, record, old_size)
        return suspect is not None and seen.sha256 not in self._ledger.confirmed_normal()

    def _resolution_drop(self, got: tuple[int, int] | None, record: Resource, size_policy: SizePolicy) -> str | None:
        """(fork) 新下到的图长边比库里原图明显小: 返回 ``"ratio"``. 任一边读不出尺寸不判; 超分过的按超分前比."""
        if size_policy.min_ratio <= 0:
            return None
        old = unscaled_size(record, self.full_path(record))
        if old is None or got is None:
            return None
        return "ratio" if max(got) < max(old) * REDOWNLOAD_MIN_SIDE_RATIO else None

    @staticmethod
    def _too_small_fanart(
        size: tuple[int, int] | None, kind: ResourceKind | None, size_policy: SizePolicy | None
    ) -> tuple[int, int] | None:
        """(fork) 剧照 (``fanart`` 类) 长边不足 ``size_policy.fanart_min_long_side`` 时给出实际尺寸; 读不出尺寸或不用判返回 ``None``."""
        if size_policy is None or kind != "fanart" or size_policy.fanart_min_long_side <= 0:
            return None
        if size is None or max(size) >= size_policy.fanart_min_long_side:
            return None
        return size

    def _note_suspect(
        self, url: str, kind: str | None, size: int, sha256: str, reason: str, old_size: int | None = None
    ) -> None:
        """记进待审清单. 清单写不进去 (文件被占用 / 坏了又没能保留) 只告警: 不能影响「这次采不采用」的结论."""
        try:
            with failures.watch("placeholder_note", "疑似占位图记不进待审清单"):
                self._ledger.add_suspect(url, kind, size, sha256, reason, old_size)
        except OSError as e:
            logger.warning("cannot record suspect placeholder", url=url, error=f"{type(e).__name__}: {e}")

    def _forget_suspect(self, url: str) -> None:
        try:
            with failures.watch("placeholder_forget", "占位图待审清单里的过时项删不掉"):
                self._ledger.discard_suspect(url)
        except OSError as e:
            logger.warning("cannot drop stale suspect placeholder", url=url, error=f"{type(e).__name__}: {e}")

    def _own_retry_rules(self, url: str, record: Resource | None, kind: ResourceKind | None) -> bool:
        """(fork) 预告片与存档副本的「连不上」不按图片的再试间隔走."""
        if is_archive_key(url) or kind == VIDEO_KIND or urlsplit(url).path.lower().endswith(".mp4"):
            return True
        return record is not None and self._is_video(record, kind)

    async def _held_back(
        self, url: str, record: Resource | None, kind: ResourceKind | None, recheck_hours: float | None
    ) -> Backoff | None:
        """(fork) 这个网址现在还不该再取 (``media/fetch_backoff.py``). 预告片只按「上游没有」(404 / 410) 隔开, 存档副本不归这里管."""
        if recheck_hours == 0 or retry_requested() or is_archive_key(url):
            return None
        days = RETRY_DAYS if kind == "actor" else placeholder_retry_days()  # 「上游没有」与占位图同一间隔
        wait = pending_backoff(await rc.fetch_history(url), again=timedelta(days=days))
        if wait is not None and wait.cause != "gone" and self._own_retry_rules(url, record, kind):
            return None
        if wait is not None:
            logger.debug("resource failed before, not retrying yet", url=url, until=wait.until.isoformat())
        return wait

    @staticmethod
    def _rejected_recently(record: Resource, recheck_hours: float | None) -> bool:
        """上次重下被拒 (上游已下架 / 占位图 / 疑似占位) 的时间还在核对间隔内. ``recheck_hours`` 缺省按 ``PLACEHOLDER_RETRY_HOURS``, 0 不节流."""
        remote = (record.meta or {}).get(META_REMOTE)
        if not isinstance(remote, dict) or remote.get("check") not in {CHECK_SOURCE_GONE, CHECK_CHANGED_UNFETCHED}:
            return False
        if not remote.get("checked_at"):
            return False
        return not ResourceStore._recheck_due(
            remote, PLACEHOLDER_RETRY_HOURS if recheck_hours is None else recheck_hours
        )

    async def _mark_dependents_stale(self, src_url: str) -> None:
        """封面等原图被重下 (内容变了): 以它为源裁出的海报还是旧图裁的, 标「待重裁」(``acquire_derived`` 见标记即重做)."""
        for dep in await self.derived_dependents(src_url):
            await self.patch_meta(dep.url, set_={META_RECROP: True})

    @staticmethod
    def _placeholder_retry_due(record: Resource, recheck_hours: float | None) -> bool:
        ph = (record.meta or {}).get(META_PLACEHOLDER)
        # (fork) 打过标记还没重试过的水印图, 从标记时刻算起 (盘上就是那份内容, 重下只会得到同样的结论)
        checked = (
            (ph.get("checked_at") or (ph.get("detected_at") if META_STAMP in ph else None))
            if isinstance(ph, dict)
            else None
        )
        if not checked:
            return True
        if recheck_hours is None:  # (fork) 用缓存时: 拒收结论沿用 30 天
            days = RETRY_DAYS if isinstance(ph, dict) and META_STAMP in ph else placeholder_retry_days()
            recheck_hours = 0 if retry_requested() else days * 24
        return ResourceStore._recheck_due({"checked_at": checked}, recheck_hours)

    def _load_placeholder_memory(self) -> None:
        """(fork) 读回上次运行记下的占位网址 (过期的丢掉). 文件缺失 / 损坏都当空表: 只是少一层节流, 不影响正确性."""
        try:
            raw = json.loads(self._placeholder_memory_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            logger.warning("cannot read upstream placeholder memory", error=f"{type(e).__name__}: {e}")
            return
        if not isinstance(raw, dict):
            return
        now = time.time()
        fresh = sorted(
            (float(t), u)
            for u, t in raw.items()
            if isinstance(u, str) and isinstance(t, int | float) and 0 <= now - t < PLACEHOLDER_RETRY_HOURS * 3600
        )
        for t, u in fresh[-_UPSTREAM_PLACEHOLDER_MEMORY:]:
            self._upstream_placeholders[u] = t

    def _mark_placeholder_dirty(self) -> None:
        """(fork) 占位记录有变动: 打脏标记, 延迟 ``_PLACEHOLDER_FLUSH_SECONDS`` 合并写盘一次 (批量刮削时每张占位图都全量写会很频繁).
        没有运行中的事件循环 (同步调用 / 测试) 时立即写."""
        self._placeholder_dirty = True
        if self._placeholder_flush_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.flush_placeholder_memory()
            return
        self._placeholder_flush_handle = loop.call_later(_PLACEHOLDER_FLUSH_SECONDS, self.flush_placeholder_memory)

    def flush_placeholder_memory(self) -> None:
        """(fork) 把未落盘的占位记录写盘 (进程关闭时也调一次, 不丢去抖期内的变动)."""
        self._rejections.flush()
        if self._placeholder_flush_handle is not None:
            self._placeholder_flush_handle.cancel()
            self._placeholder_flush_handle = None
        if not self._placeholder_dirty:
            return
        self._placeholder_dirty = False
        self._save_placeholder_memory()

    def _save_placeholder_memory(self) -> None:
        """(fork) 原子写 (临时文件 + 替换) 占位记录."""
        tmp = self._placeholder_memory_path.with_name(f"{_PLACEHOLDER_MEMORY_FILE}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(self._upstream_placeholders, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._placeholder_memory_path)
        except OSError as e:  # 落盘失败只记日志, 内存里的照常生效
            logger.warning("cannot save upstream placeholder memory", error=f"{type(e).__name__}: {e}")
            with suppress(OSError):
                tmp.unlink(missing_ok=True)

    def _known_rejection(self, url: str) -> Rejection | None:
        """(fork) 这个网址仍然有效的拒收记录; 用户要求重新取图、或已把这份内容判成正常图时当作没有."""
        if retry_requested():
            return None
        item = self._rejections.lookup(url)
        if item is not None and item.sha256 is not None and item.sha256 in self._ledger.confirmed_normal():
            return None
        return item

    def _note_upstream_placeholder(self, url: str) -> None:
        self._upstream_placeholders[url] = time.time()
        self._upstream_placeholders.move_to_end(url)
        while len(self._upstream_placeholders) > _UPSTREAM_PLACEHOLDER_MEMORY:
            self._upstream_placeholders.popitem(last=False)
        self._mark_placeholder_dirty()

    def is_upstream_placeholder(self, url: str, *, recheck_hours: float | None = None) -> bool:
        """近 ``PLACEHOLDER_RETRY_HOURS`` 内下载这个网址时上游只给了占位图 (NOW PRINTING 等).

        ``recheck_hours`` (取图时传调用方的核对间隔, 重刮会给更短的) 给定时窗口取两者较小, 0 表示不拦 (记录保留).

        过期的记录删掉: DMM 的占位图是临时的, 上市前后换成正式图, 正式版连续跑很久也要能再去取.
        """
        noted = self._upstream_placeholders.get(url)
        if noted is None:
            return False
        window = PLACEHOLDER_RETRY_HOURS if recheck_hours is None else min(PLACEHOLDER_RETRY_HOURS, recheck_hours)
        if window <= 0:
            return False
        if time.time() - noted >= window * 3600:
            if window >= PLACEHOLDER_RETRY_HOURS:
                del self._upstream_placeholders[url]
                self._mark_placeholder_dirty()
            return False
        return True

    async def _note_rejected(
        self,
        url: str,
        *,
        placeholder_row: bool,
        remote_changed: bool,
        local_problem: bool = False,
        check: str,
        info: dict[str, object],
        pending: dict[str, object] | None,
    ) -> None:
        """下载结果不采用时记下时间: 占位行记重试时间; 远端变了而没换成的, 记进 ``remote`` (``checked_at`` / ``check`` / ``detail`` /
        ``pending``). 首次下载没有行, 无处可记 (疑似占位另有待审清单)."""
        now = datetime.now(UTC).isoformat()
        record = await self.get_by_url(url)
        if record is None:
            return
        meta = record.meta or {}
        if placeholder_row:
            ph = meta.get(META_PLACEHOLDER)
            await self._patch_meta_locked(
                url, {META_PLACEHOLDER: {**(ph if isinstance(ph, dict) else {}), "checked_at": now}}, ()
            )
        elif remote_changed or (local_problem and (check == CHECK_SOURCE_GONE or "suspect" in info)):
            # 本地文件丢了 / 损坏后重下, 拿到占位图 / 404 / 疑似占位图: 同样记时间, 下次按核对间隔再试 (见 ``_rejected_recently``).
            remote = meta.get(META_REMOTE)
            merged = {**(remote if isinstance(remote, dict) else {}), "checked_at": now, "check": check, "detail": info}
            if pending:
                merged["pending"] = pending
            await self._patch_meta_locked(url, {META_REMOTE: merged}, ())

    @staticmethod
    def _remote_meta(info: RemoteInfo, check: str, *, now: datetime | None = None) -> dict:
        return {
            "length": info.length,
            "etag": info.etag,
            "last_modified": info.last_modified,
            "final_url": info.final_url,
            "checked_at": (now or datetime.now(UTC)).isoformat(),
            "check": check,
        }

    def is_video(self, record: Resource) -> bool:
        """(fork) 这一行是不是视频 (按记录的 mime 或网址后缀)."""
        return self._is_video(record, None) or record.url.split("?", 1)[0].lower().endswith(".mp4")

    @staticmethod
    def _is_video(record: Resource, kind: ResourceKind | None) -> bool:
        return kind == VIDEO_KIND or (record.mime_type or "").startswith("video/")

    async def known_offloaded(self, url: str, *, kind: ResourceKind | None = None) -> bool:
        """视频 (``kind="video"`` 或记录的 mime 为 ``video/*``) 的本机文件是被主动清掉的 (``local.state == offloaded``)
        且盘上确实没有: 网址相同就不必再下 (整理要放预告片时才重下, 见 ``acquire``). 意外丢失 (``missing``) 与没有记录都不算.
        预告片的远端失效 (404 等) 永远不会让已有记录被删或改状态: 这里和 ``acquire`` 都不因远端应答动记录."""
        record = await self.get_by_url(url)
        if record is None or not self._is_video(record, kind):
            return False
        local = (record.meta or {}).get(META_LOCAL)
        if not (isinstance(local, dict) and local.get("state") == LOCAL_OFFLOADED):
            return False
        return not self.full_path(record).exists()

    async def _note_remote_check(self, url: str, check: str, *, now: datetime | None = None, **extra: object) -> None:
        """在 ``meta["remote"]`` 上记一次核对 (保留其余项): 时间、结果, 以及 ``extra`` 里的细节 (值为 ``None`` 的项清掉)."""
        record = await self.get_by_url(url)
        if record is None:
            return
        remote = (record.meta or {}).get(META_REMOTE)
        merged = {
            k: v for k, v in (remote if isinstance(remote, dict) else {}).items() if k not in {"detail", "pending"}
        }
        merged.update({"checked_at": (now or datetime.now(UTC)).isoformat(), "check": check})
        merged.update({k: v for k, v in extra.items() if v is not None})
        await self._patch_meta_locked(url, {META_REMOTE: merged}, ())

    async def _check_cached(
        self,
        url: str,
        path: Path,
        record: Resource,
        client: WebClient,
        *,
        egress: EgressPolicy | None,
        recheck_hours: float | None,
        kind: ResourceKind | None,
    ) -> tuple[str | None, dict[str, object] | None]:
        """缓存命中后的完整性判定: ``(None, None)`` 照用现有文件, 否则 ``(重下原因, 细节)``.

        带早先就地覆盖旧标记的行不碰 (留给 restore 路径, 否则两边各下一次). 只用 ``has_legacy_marker``: 它不读盘.
        远端核对 (HEAD) 的几种结果: 一致 → ``same``; 取不到 / 没有可比的头 / 非「已下架」的错误码 → ``unverifiable``;
        已下架 (404 / 410, 或 S3 风格主机的 403 xml) 或终址是占位图 → ``source_gone``; 以上三种都保留现有文件、写核对时间;
        只有长度 / ETag / Last-Modified 实际不同才重下.
        """
        if self.has_legacy_marker(record) or is_archive_key(url):  # (fork) 存档副本的键是合成地址, 不发通用核对请求
            return None, None
        try:
            actual = path.stat().st_size
        except OSError:
            return None, None
        if actual == 0 and not self._is_video(record, kind):  # (Q235) 空文件按损坏处理, 重下
            logger.warning("resource file is empty, downloading again", url=url)
            return REASON_LOCAL_SIZE_MISMATCH, {"on_disk": 0, "recorded": record.size}
        if record.size is not None and actual != record.size:
            logger.warning(
                "resource local size mismatch, downloading again", url=url, on_disk=actual, recorded=record.size
            )
            return REASON_LOCAL_SIZE_MISMATCH, {"on_disk": actual, "recorded": record.size}
        if recheck_hours is None or self._is_video(record, kind):
            return None, None
        remote = (record.meta or {}).get(META_REMOTE)
        remote = remote if isinstance(remote, dict) else {}
        if not self._recheck_due(remote, recheck_hours):
            return None, None
        info = await self._probe(url, client, egress)

        async def head(outcome: str, detail: dict[str, object] | None = None) -> None:
            """HEAD 核对也是对外站的观测: 记进第一层 (``method = HEAD``), 不影响下面的判定."""
            await rc.note_resource_fetch(
                url,
                outcome,
                method="HEAD",
                kind=kind,
                http_status=info.status if info is not None else None,
                content_type=info.content_type if info is not None else None,
                size=info.length if info is not None else None,
                detail={
                    "local_sha256": record.content_hash,
                    **({"skipped": "head_unsupported"} if info is not None and info.skipped else {}),  # (fork) Q221
                    **(detail or {}),
                },
            )

        if info is not None:
            if is_source_gone(url, info.status, info.content_type) or (
                info.final_url and _is_placeholder_url(info.final_url)
            ):
                logger.info(
                    "resource gone upstream, keeping local file", url=url, status=info.status, final=info.final_url
                )
                await head(rc.HEAD_SOURCE_GONE, {"final_url": info.final_url})
                await self._note_remote_check(
                    url,
                    CHECK_SOURCE_GONE,
                    detail={"status": info.status, "content_type": info.content_type, "final_url": info.final_url},
                )
                return None, None
            if info.status is not None and info.status >= 400:
                await head(rc.HEAD_UNVERIFIABLE)
                await self._note_remote_check(url, CHECK_UNVERIFIABLE, detail={"status": info.status})
                return None, None
        changed = self._remote_diff(record, remote, info) if info is not None else None
        if changed:
            if info is not None and info.length in (
                placeholder_sizes(url) | self._ledger.confirmed_placeholder_sizes()
            ):
                # HEAD 拿不到内容: 长度恰等于该主机某张已知占位图的大小, 宁可不换.
                await head(rc.HEAD_SOURCE_GONE, {"length": info.length})
                await self._note_remote_check(url, CHECK_SOURCE_GONE, detail={"length": info.length})
                return None, None
            logger.info("resource changed upstream, downloading again", url=url, changed=sorted(changed))
            await head(rc.HEAD_CHANGED, {"changed": changed})
            return REASON_REMOTE_CHANGED, changed
        compared = info is not None and bool(
            info.length is not None
            or (info.etag and remote.get("etag"))
            or (info.last_modified and remote.get("last_modified"))
        )
        check = CHECK_SAME if compared else CHECK_UNVERIFIABLE
        await head(rc.HEAD_UNCHANGED if compared else rc.HEAD_UNVERIFIABLE)
        merged = {k: v for k, v in remote.items() if k not in {"detail", "pending"}}
        merged.update({"checked_at": datetime.now(UTC).isoformat(), "check": check})
        if compared and info is not None:
            # 旧行没有的项趁这次补上, 下次就能比对.
            for key, value in (("length", info.length), ("etag", info.etag), ("last_modified", info.last_modified)):
                if merged.get(key) is None and value is not None:
                    merged[key] = value
            merged["final_url"] = info.final_url or merged.get("final_url")
        await self._patch_meta_locked(url, {META_REMOTE: merged}, ())
        return None, None

    @staticmethod
    def _recheck_due(remote: dict, hours: float) -> bool:
        if hours <= 0:
            return True
        try:
            last = datetime.fromisoformat(str(remote.get("checked_at")))
        except ValueError:
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return datetime.now(UTC) - last >= timedelta(hours=hours)

    @staticmethod
    async def _probe(url: str, client: WebClient, egress: EgressPolicy | None) -> RemoteInfo | None:
        try:
            return await client.head_info(url, egress=egress)
        except Exception as e:  # 核对只是锦上添花: 任何失败都按「无法核对」处理, 不能让它拖垮取图; 但要留痕, 不静默吞掉
            logger.warning("resource head probe error", url=url, error=f"{type(e).__name__}: {e}", exc_info=True)
            return None

    @staticmethod
    def _same_etag(a: str, b: str) -> bool:
        """弱比较: 去掉 ``W/`` 前缀 (有的上游对 HEAD 与 GET 回的强弱不同) 再比."""
        return a.removeprefix("W/").strip() == b.removeprefix("W/").strip()

    @staticmethod
    def _same_last_modified(a: str, b: str) -> bool:
        """按时刻比 (同一时刻的不同写法算相同); 解析失败退回比字符串."""
        try:
            return ResourceStore._utc(parsedate_to_datetime(a)) == ResourceStore._utc(parsedate_to_datetime(b))
        except TypeError, ValueError:
            return a == b

    @staticmethod
    def _utc(moment: datetime) -> datetime:
        """不带时区的时刻 (``-0000`` 或没写时区) 按 UTC 比, 免得与带时区的比较抛 ``TypeError`` 而退回比字符串."""
        return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment

    @staticmethod
    def _remote_diff(record: Resource, remote: dict, info: RemoteInfo) -> dict[str, object]:
        """HEAD 结果与库里所知不同的项 ``{项: {"was", "now"}}``; 一致或没有可比的返回空."""
        changed: dict[str, object] = {}
        if info.length is not None:
            known = remote.get("length")
            known = known if isinstance(known, int) else record.size  # 旧行没有 remote: 与落盘大小比
            if info.length != known:
                changed["length"] = {"was": known, "now": info.length}
        if info.etag and remote.get("etag") and not ResourceStore._same_etag(info.etag, remote["etag"]):
            changed["etag"] = {"was": remote["etag"], "now": info.etag}
        if (
            info.last_modified
            and remote.get("last_modified")
            and not ResourceStore._same_last_modified(info.last_modified, remote["last_modified"])
        ):
            changed["last_modified"] = {"was": remote["last_modified"], "now": info.last_modified}
        return changed

    @staticmethod
    def _meta_after_redownload(
        row: Resource,
        new_hash: str,
        *,
        reason: str | None = None,
        detail: dict[str, object] | None = None,
        remote: dict | None = None,
        content_unchanged: bool = False,
    ) -> dict:
        """重新下载后的 ``meta``: 旧哈希 / 大小 / 下载时间 / 远端信息 / 落盘记录与重下原因追加进 ``history``,
        超分标记等只对旧字节有意义的键去掉 (``sr_legacy`` 不在其中: 它标着盘上遗留的旧超分文件, 去掉会让它被当孤儿清掉),
        ``local`` 改回 present. 例外: 新下的字节与成品记的原图哈希 (``src_sha256``) 相同时, 成品仍是由这份原图做出的,
        ``sr`` 保留 (成品文件还在 ``sr_dir``, 不必重做超分). 新字节与某条带落盘记录的旧内容相同时 (预告片本地损坏重下),
        库里那份还是这份内容, ``placed`` 保留, 之后仍按到期清理处理.

        ``reason`` 缺省时按旧的本机状态写 ``local_offloaded`` / ``local_missing``. ``content_unchanged``: 重下后哈希与旧的相同,
        history 条目记 ``content_unchanged: true`` (HEAD 说变了而内容没变)."""
        old = dict(row.meta or {})
        history = [h for h in old.get(META_HISTORY, []) if isinstance(h, dict)]
        downloaded = row.downloaded_at
        if downloaded is not None and downloaded.tzinfo is None:
            downloaded = downloaded.replace(tzinfo=UTC)
        if reason is None:
            local = old.get(META_LOCAL)
            state = local.get("state") if isinstance(local, dict) else None
            reason = REASON_LOCAL_OFFLOADED if state == LOCAL_OFFLOADED else REASON_LOCAL_MISSING
        entry: dict = {
            "content_hash": row.content_hash,
            "size": row.size,
            "downloaded_at": downloaded.isoformat() if downloaded is not None else None,
            "replaced_at": datetime.now(UTC).isoformat(),
            "reason": reason,
        }
        if detail:
            entry["detail"] = detail
        if content_unchanged:
            entry["content_unchanged"] = True
        if old.get(META_REMOTE):
            entry["remote"] = old[META_REMOTE]
        if old.get(META_PLACED):
            entry["placed"] = old[META_PLACED]
        if old.get(META_PLACEHOLDER):
            entry["placeholder"] = old[META_PLACEHOLDER]
        history.append(entry)
        meta = {
            k: v
            for k, v in old.items()
            if k
            not in {
                "sr",
                META_RESTORE_FAIL,
                META_PLACE_PENDING,
                META_PLACED,
                META_HISTORY,
                META_LOCAL,
                META_REMOTE,
                META_PLACEHOLDER,
            }
        }
        sr = old.get("sr")
        if isinstance(sr, dict) and isinstance(sr.get("file"), dict) and sr.get("src_sha256") == new_hash:
            meta["sr"] = sr
        if remote:
            meta[META_REMOTE] = remote
        for past in reversed(history):
            if past.get("placed") and past.get("content_hash") == new_hash:
                meta[META_PLACED] = past["placed"]
                break
        meta[META_HISTORY] = history
        meta[META_LOCAL] = {"state": LOCAL_PRESENT, "at": datetime.now(UTC).isoformat()}
        return meta

    async def resolve_source(self, url: str, client: WebClient) -> ResolvedSource | None:
        """处理入口的源解析: 内部 URL 定位既有 Resource, 外部仅接受 http(s), 其余返回 None."""
        internal = internal_url_hash(url)
        if internal is not None:
            found = await self.get_by_url_hash(internal)
            if found is None:
                return None
            return ResolvedSource(locator=found[0].url, path=found[1])

        if not url.startswith(("http://", "https://")):
            return None
        path = await self.acquire(url, client)
        if path is None:
            return None
        return ResolvedSource(locator=url, path=path)

    async def get_by_url(self, url: str) -> Resource | None:
        async with self._session() as session:
            result = await session.exec(select(Resource).where(Resource.url == url))
            return result.first()

    async def list_all(self, page: int = 2000) -> list[Resource]:
        """(fork) 按 id 分批读, 批与批之间让出事件循环: 一次建出几十万个行对象会占住主线程十秒以上."""
        out: list[Resource] = []
        after = -1
        while True:
            stmt = select(Resource).where(col(Resource.id) > after).order_by(col(Resource.id)).limit(page)
            async with self._session() as session:
                rows = list((await session.exec(stmt)).all())
            out.extend(rows)
            if len(rows) < page:
                return out
            after = int(rows[-1].id or 0)

    async def list_legacy(self) -> list[Resource]:
        """(fork) 带旧就地覆盖标记的行 (与 ``has_legacy_marker`` 同一判定), 在数据库里筛完再建对象."""
        stmt = select(Resource).where(
            func.json_type(Resource.meta, "$.sr") == "object", func.json_type(Resource.meta, "$.sr.file").is_(None)
        )
        async with self._session() as session:
            return list((await session.exec(stmt)).all())

    async def list_refs(self, page: int = 5000) -> list[ResourceRef]:
        """(fork) 全部资源行的网址、相对路径、类型. 只取这几列并按 id 分批, 批与批之间让出事件循环."""
        out: list[ResourceRef] = []
        after = -1
        while True:
            stmt = (
                sa_select(col(Resource.id), col(Resource.url), col(Resource.file_path), col(Resource.mime_type))
                .where(col(Resource.id) > after)
                .order_by(col(Resource.id))
                .limit(page)
            )
            async with self._session() as session:
                rows = (await (await session.connection()).execute(stmt)).all()
            out.extend(ResourceRef(row[1], row[2], row[3]) for row in rows)
            if len(rows) < page:
                return out
            after = int(rows[-1][0] or 0)

    async def rows_for(self, urls: Iterable[str]) -> dict[str, Resource]:
        """(fork) 这些网址里已经登记、且不是占位 / 坏文件的资源行."""
        wanted = list(dict.fromkeys(urls))
        out: dict[str, Resource] = {}
        async with self._session() as session:
            for start in range(0, len(wanted), 500):
                stmt = select(Resource).where(col(Resource.url).in_(wanted[start : start + 500]))
                out.update((row.url, row) for row in (await session.exec(stmt)).all())
        return {url: row for url, row in out.items() if not self._row_is_placeholder(row)}

    async def unusable_urls(self, urls: Iterable[str]) -> set[str]:
        """(fork) 这些网址里登记了、但内容是占位图 / 坏文件的 (``acquire`` 当它没有这张图)."""
        wanted = list(dict.fromkeys(urls))
        out: set[str] = set()
        async with self._session() as session:
            for start in range(0, len(wanted), 500):
                stmt = select(Resource).where(col(Resource.url).in_(wanted[start : start + 500]))
                out.update(row.url for row in (await session.exec(stmt)).all() if self._row_is_placeholder(row))
        return out

    async def registered_paths(self, paths: Iterable[str]) -> set[str]:
        """(fork) 这些相对路径里资源表登记着的."""
        wanted = list(paths)
        out: set[str] = set()
        async with self._session() as session:
            for start in range(0, len(wanted), 500):
                stmt = select(Resource.file_path).where(col(Resource.file_path).in_(wanted[start : start + 500]))
                out.update((await session.exec(stmt)).all())
        return out

    async def scan_rows(
        self, after_id: int, limit: int
    ) -> list[tuple[int, str, int | None, str | None, Any, Any, Any]]:
        """(fork) 占位图扫描用的几列: ``(id, 网址, 大小, 内容哈希, 占位标记, 标记的 by, 派生图的源网址)``."""
        meta = col(Resource.meta)
        stmt = (
            sa_select(
                col(Resource.id),
                col(Resource.url),
                col(Resource.size),
                col(Resource.content_hash),
                func.json_extract(meta, f"$.{META_PLACEHOLDER}"),
                func.json_extract(meta, f"$.{META_PLACEHOLDER}.by"),
                func.json_extract(meta, "$.src"),
            )
            .where(col(Resource.id) > after_id)
            .order_by(col(Resource.id))
            .limit(limit)
        )
        async with self._session() as session:
            rows = (await (await session.connection()).execute(stmt)).all()
            return [(int(row[0] or 0), row[1], row[2], row[3], row[4], row[5], row[6]) for row in rows]

    async def rows_after(self, row_id: int, limit: int) -> list[Resource]:
        """(fork) 按 id 分批取资源行 (存量体检)."""
        async with self._session() as session:
            stmt = select(Resource).where(col(Resource.id) > row_id).order_by(col(Resource.id)).limit(limit)
            return list((await session.exec(stmt)).all())

    async def get_by_url_hash(self, url_hash: str) -> tuple[Resource, Path] | None:
        """按 hash 定位资源; 文件名即 ``_url_hash(url)``, 无需在 DB 存 hash 列.

        形状不符的输入直接当作不存在: GLOB 的 ``*`` / ``?`` / ``[`` 与大小写都会让匹配越出该 hash 的
        分片, 命中别的资源的文件.
        """
        if _URL_HASH_RE.fullmatch(url_hash) is None:
            return None
        async with self._session() as session:
            # GLOB 区分大小写且前缀是字面量, 命中 ix_resources_file_path 的范围查找; LIKE 不区分大小写,
            # 普通 B-tree 索引用不上.
            pattern = f"{url_hash[:2]}/{url_hash}.*"
            # (fork) 已挪进 discarded/ 的行也要找得到 (弃置片的封面仍可在详情页看)
            moved_pattern = f"{DISCARDED_RESOURCES}/{url_hash[:2]}/{url_hash}.*"
            result = await session.exec(
                select(Resource).where(
                    or_(col(Resource.file_path).op("GLOB")(pattern), col(Resource.file_path).op("GLOB")(moved_pattern))
                )
            )
            record = result.first()
            if record is None:
                return None
            full_path = self.full_path(record)
            if not full_path.exists():
                return None
            return record, full_path

    async def row_for_ref(self, ref: str) -> Resource | None:
        """(fork) 影片 / 演员记录里的图片引用 -> 资源行: 内部地址 ``/api/resources/{hash}`` 按 hash 找 (不要求文件在盘上), 其余按 URL."""
        token = internal_url_hash(ref)
        if token is None:
            return await self.get_by_url(ref)
        if _URL_HASH_RE.fullmatch(token) is None:
            return None
        async with self._session() as session:
            result = await session.exec(
                select(Resource).where(
                    or_(
                        col(Resource.file_path).op("GLOB")(f"{token[:2]}/{token}.*"),
                        col(Resource.file_path).op("GLOB")(f"{DISCARDED_RESOURCES}/{token[:2]}/{token}.*"),
                    )
                )
            )
            return result.first()

    @staticmethod
    def url_hash(url: str) -> str:
        return _url_hash(url)

    async def import_user_image(self, data: bytes, *, filename: str, kind: str) -> Resource:
        """存入用户手动导入的图 (本 fork), 返回记录; 内部 URL 用 ``RESOURCE_URL_PREFIX/{url_hash(record.url)}``.

        locator 是 ``user-import:{sha256}``: 同一份字节导入多次只存一份, 导入时间与原文件名记首次的.
        不是完好的图片时抛 ``ImageRejected``, 什么都不存."""
        sha = hashlib.sha256(data).hexdigest()
        locator = f"{USER_IMPORT_PREFIX}{sha}"
        async with self._serialized(locator):
            tmp_dir = self._base_dir / "_import"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tmp = tmp_dir / f"{uuid4().hex}.part"
            try:
                tmp.write_bytes(data)
                if (code := await asyncio.to_thread(_import_problem, tmp)) is not None:
                    raise ImageRejected(code)
                existing = await self.get_by_url(locator)
                if existing is not None and self._matches_record(self.full_path(existing), existing):
                    return existing
                mime = detect_media_type(tmp)
                ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(mime or "", ".jpg")
                dest = self._compute_path(locator, ext=ext)
                dest.parent.mkdir(parents=True, exist_ok=True)
                record = existing if existing is not None else Resource(url=locator, file_path="")
                record.file_path = self._relative_path(dest)
                record.size = len(data)
                record.mime_type = mime
                record.content_hash = sha
                meta = dict(existing.meta or {}) if existing is not None else {}
                meta.setdefault("op", USER_IMPORT_OP)
                meta.setdefault("filename", filename)
                meta.setdefault("kind", kind)
                meta.setdefault("imported_at", datetime.now(UTC).isoformat())
                record.meta = meta
                async with self._write_session() as session:
                    session.add(record)
                    await session.flush()
                    await _replace_with_retry(tmp, dest)
                    await session.commit()
                return record
            finally:
                tmp.unlink(missing_ok=True)

    async def acquire_derived(
        self,
        src_url: str,
        op: str,
        args: str,
        producer: Callable[[Path], Awaitable[bool]],
        *,
        ext: str = ".jpg",
    ) -> Resource | None:
        # 同 (src_url, op, args) 命中已有记录且磁盘仍是记录的那份字节则直出. producer 失败返回 None.
        try:
            return await self._acquire_derived(src_url, op, args, producer, ext=ext)
        except (OSError, SQLAlchemyError) as exc:  # (fork) 同 ``acquire``: 写不成只算这一张暂时失败
            self._note_local_failure(derived_locator(src_url, op, args), exc)
            return None

    async def _acquire_derived(
        self, src_url: str, op: str, args: str, producer: Callable[[Path], Awaitable[bool]], *, ext: str
    ) -> Resource | None:
        locator = derived_locator(src_url, op, args)
        dest = self._compute_path(locator, ext=ext)
        async with self._serialized(locator):
            existing = await self.get_by_url(locator)
            # 源图被重下 (内容变了) 时记了「待重裁」: 不能再把旧图裁的成品当命中.
            if (
                existing is not None
                and not (existing.meta or {}).get(META_RECROP)
                and self._matches_record(self.full_path(existing), existing)
            ):
                return existing

            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f"{dest.stem}.{uuid4().hex}.part{dest.suffix}")
            try:
                if not await producer(tmp) or not tmp.exists():
                    logger.warning("derived producer failed", src=src_url, op=op, args=args)
                    return None

                file_path = self._relative_path(dest)
                record = existing if existing is not None else Resource(url=locator, file_path=file_path)
                record.file_path = file_path
                record.size = tmp.stat().st_size
                record.mime_type = detect_media_type(tmp)
                record.content_hash = self._hash_file(tmp)
                kept = (existing.meta or {}) if existing is not None else {}
                record.meta = {"op": op, "src": src_url, "args": args}
                # 另存的旧就地超分结果跟着记录走, 重裁不能把它丢了 (丢了文件就成孤儿被清掉)
                record.meta |= {key: kept[key] for key in (META_SR_LEGACY, META_SR_EXTRA) if kept.get(key)}
                async with self._write_session() as session:
                    session.add(record)
                    await session.flush()
                    await _replace_with_retry(tmp, dest)
                    await session.commit()
                return record
            finally:
                tmp.unlink(missing_ok=True)

    async def upscale_in_place(
        self,
        resource: Resource,
        sr_args: dict,
        producer: Callable[[Path, Path], Awaitable[bool]],
        *,
        force: bool = False,
    ) -> UpscaleOutcome:
        """超分, 成品另存 (``sr_dir``), Resource 的文件始终是来源原图, 重新超分永远从原图出发.

        成品的路径、尺寸、哈希与所用参数记在 ``meta["sr"]``, 并记下做它时原图的哈希 (``src_sha256``);
        原图之后被换掉 (重新下载) 时成品即失效, 按未超分处理.
        默认跳过已有有效成品的资源, ``force`` 时照原图重做. 早先就地覆盖原图的旧资源 (标记没有成品路径)
        盘上已无原图: 默认跳过, ``force`` 返回 ``NO_ORIGINAL``, 由调用方先 ``restore_original``.
        """
        async with self._serialized(resource.url):
            # 调用方的 Resource 可能已过期 (并发调用刚改过), 标记与哈希一律按锁内重读的行判定.
            async with self._session() as session:
                result = await session.exec(select(Resource).where(Resource.url == resource.url))
                record = result.first()
            if record is None:
                return UpscaleOutcome.SKIPPED
            src = self.full_path(record)
            if not src.exists():
                logger.warning("upscale source missing", url=record.url, path=str(src))
                return UpscaleOutcome.SKIPPED
            if self.is_legacy_upscaled(record):
                return UpscaleOutcome.NO_ORIGINAL if force else UpscaleOutcome.SKIPPED
            if self.is_upscaled(record) and not force:
                return UpscaleOutcome.SKIPPED

            fmt = str(sr_args.get("output_format", "jpg"))
            target = self._sr_target(record, fmt)
            target.parent.mkdir(parents=True, exist_ok=True)
            # 临时文件按调用命名: 同一路径的并发超分不共用半截文件.
            tmp = target.with_name(f"{target.stem}.{uuid4().hex}.sr_tmp{target.suffix}")
            try:
                try:
                    ok = await producer(src, tmp)
                except Exception as exc:
                    logger.warning("upscale in place error", url=record.url, error=str(exc))
                    return UpscaleOutcome.FAILED
                if not ok or not tmp.exists():
                    logger.warning("upscale producer failed", url=record.url)
                    return UpscaleOutcome.FAILED

                old = self.sr_path(record)
                info = self._sr_file_info(tmp, target)
                new_meta = {**(record.meta or {}), "sr": {**sr_args, "src_sha256": record.content_hash, "file": info}}
                async with self._write_session() as session:
                    result = await session.exec(select(Resource).where(Resource.url == record.url))
                    row = result.first()
                    if row is None:
                        return UpscaleOutcome.SKIPPED
                    row.meta = new_meta
                    session.add(row)
                    await session.flush()
                    try:
                        await _replace_with_retry(tmp, target)
                    except OSError as exc:
                        logger.warning("upscale in place error", url=record.url, error=str(exc))
                        return UpscaleOutcome.FAILED
                    await session.commit()
                if old is not None and old != target:
                    with suppress(OSError):
                        old.unlink(missing_ok=True)  # 输出格式换了: 旧格式的成品不再被记录引用
                return UpscaleOutcome.UPSCALED
            finally:
                with suppress(OSError):
                    tmp.unlink(missing_ok=True)

    @property
    def sr_dir(self) -> Path:
        """超分成品的存放处: 与 ``resources`` 同级的 ``resources-sr``, 在数据目录内, 不进媒体库."""
        return self._base_dir.with_name(f"{self._base_dir.name}-sr")

    def _sr_locate(self, rel: str) -> tuple[Path, Path]:
        """成品记录里的相对路径 -> (文件路径, 它必须落在其内的根目录); 挪进 ``discarded/`` 的相对数据目录, 其余相对 ``sr_dir``."""
        if is_discarded_rel(rel):
            return self.data_dir / rel, self.data_dir / DISCARDED_SR
        return self.sr_dir / rel, self.sr_dir

    def _sr_target(self, record: Resource, fmt: str) -> Path:
        h = _url_hash(record.url)
        return self.sr_dir / h[:2] / f"{h}.{fmt}"

    def _sr_file_info(self, produced: Path, target: Path) -> dict:
        size = probe_size(produced)
        return {
            "path": target.relative_to(self.sr_dir).as_posix(),
            "size": produced.stat().st_size,
            "width": size[0] if size else None,
            "height": size[1] if size else None,
            "sha256": self._hash_file(produced),
            "mime": detect_media_type(produced),
        }

    def sr_path(self, record: Resource) -> Path | None:
        """有效的超分成品: 登记过、文件在盘上且大小对得上、并且是由现在这份原图做出的."""
        sr = (record.meta or {}).get("sr")
        info = sr.get("file") if isinstance(sr, dict) else None
        if not isinstance(sr, dict) or not isinstance(info, dict) or not isinstance(info.get("path"), str):
            return None
        if sr.get("src_sha256") != record.content_hash:
            return None
        path, root = self._sr_locate(info["path"])
        try:
            # 记录里的相对路径不可信: 解析后必须仍在成品根目录内 (含 ``..``、符号链接 / 联接逃逸).
            if not path.resolve().is_relative_to(root.resolve()):
                return None
            return path if path.stat().st_size == info.get("size") else None
        except OSError:
            return None

    def _sr_any_path(self, record: Resource) -> Path | None:
        """记录登记的成品路径 (不论是否有效), 只认落在 ``sr_dir`` 内的."""
        sr = (record.meta or {}).get("sr")
        info = sr.get("file") if isinstance(sr, dict) else None
        rel = info.get("path") if isinstance(info, dict) else None
        if not isinstance(rel, str):
            return None
        path, base = self._sr_locate(rel)
        root = base.resolve()
        path = path.resolve()
        return path if path.is_relative_to(root) else None

    def _sr_legacy_path(self, record: Resource, key: str = META_SR_LEGACY) -> Path | None:
        """另存的旧就地超分结果 (``meta["sr_legacy"]`` / ``sr_legacy_extra``), 只认落在 ``sr_dir`` 内的."""
        legacy = (record.meta or {}).get(key)
        info = legacy.get("file") if isinstance(legacy, dict) else None
        rel = info.get("path") if isinstance(info, dict) else None
        if not isinstance(rel, str):
            return None
        path, base = self._sr_locate(rel)
        root = base.resolve()
        path = path.resolve()
        return path if path.is_relative_to(root) else None

    def registered_products(self, record: Resource) -> list[Path]:
        """记录登记的全部 ``sr_dir`` 文件: 超分成品与另存的旧就地超分结果."""
        found = (
            self._sr_any_path(record),
            self._sr_legacy_path(record),
            self._sr_legacy_path(record, META_SR_EXTRA),
        )
        return [p for p in found if p is not None]

    def _archive_legacy_product(self, record: Resource, current: Path, incoming: Path) -> dict:
        """旧就地超分资源: 盘上那份 (超分结果) 写回原图 / 重新裁切前复制进 ``resources-sr/legacy/``.

        盘上字节与记录对不上时同样另存, 记 ``verified: False`` (不确定是不是当初那份超分结果, 但覆盖前留一份);
        但另存的位置已有文件时沿用它、不覆盖 (上次换上原图后没来得及提交就被杀: 盘上是原图, 已有那份才是超分结果).
        返回要写进 ``meta`` 的键; 盘上没有文件或不带旧标记时为空. 已有另存的不重复做.
        沿用已有那份时, 盘上这份若和记录、已有那份、马上要写上去的内容 (``incoming``) 都不同, 另存到
        ``sr_legacy_extra``, 不让它没备份就被覆盖.
        先写临时文件再改名; 复制失败抛 ``OSError``, 调用方据此不覆盖盘上那份.
        调用方先把返回值登记进记录并提交 (``_register_legacy``), 再动盘上原文件: 没登记的另存件会被孤儿清理删掉.
        """
        existing = (record.meta or {}).get(META_SR_LEGACY)
        registered = self._sr_legacy_path(record) if isinstance(existing, dict) else None
        if registered is not None:
            return self._keep_unmatched(record, current, incoming, registered)
        if not self.has_legacy_marker(record) or not current.is_file():
            return {}
        verified = self._matches_record(current, record)
        h = _url_hash(record.url)
        target = self.sr_dir / SR_LEGACY_SUBDIR / h[:2] / f"{h}{current.suffix or '.jpg'}"
        extra: dict = {}
        if not verified and target.is_file():
            verified = self._matches_record(target, record)
            extra = self._keep_unmatched(record, current, incoming, target)
        else:
            self._copy_replace(current, target)
        return {
            **extra,
            META_SR_LEGACY: {
                "file": self._sr_file_info(target, target),
                "params": dict((record.meta or {}).get("sr") or {}),
                "archived_at": datetime.now(UTC).isoformat(),
                "verified": verified,
            },
        }

    def _keep_unmatched(self, record: Resource, current: Path, incoming: Path, backup: Path) -> dict:
        """(fork) 沿用 ``backup`` 时盘上那份的去处 (见 ``_archive_legacy_product``)."""
        if not self.has_legacy_marker(record) or not current.is_file() or self._matches_record(current, record):
            return {}
        extra = (record.meta or {}).get(META_SR_EXTRA)
        if isinstance(extra, dict) and (kept := self._sr_legacy_path(record, META_SR_EXTRA)) and kept.is_file():
            return {}  # 已另存过一份: 中途被杀重跑时盘上是写了一半流程的产物, 不再换掉那份
        digest = self._hash_file(current)
        if any(other.is_file() and digest == self._hash_file(other) for other in (backup, incoming)):
            return {}
        h = _url_hash(record.url)
        target = self.sr_dir / SR_LEGACY_SUBDIR / h[:2] / f"{h}.{digest[:12]}{current.suffix or '.jpg'}"
        self._copy_replace(current, target)
        return {
            META_SR_EXTRA: {"file": self._sr_file_info(target, target), "archived_at": datetime.now(UTC).isoformat()}
        }

    @staticmethod
    def _copy_replace(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.stem}.{uuid4().hex}.sr_tmp{target.suffix}")
        try:
            shutil.copyfile(source, tmp)
            tmp.replace(target)
        finally:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)

    async def _register_legacy(self, url: str, archived: dict) -> bool:
        """(fork) 另存件先单独提交进记录, 之后才覆盖盘上原文件: 中途被杀也有记录指着它. 记录不在了返回假."""
        return not archived or await self._patch_meta_locked(url, archived, ())

    def is_upscaled(self, record: Resource) -> bool:
        """有有效的超分成品."""
        return self.sr_path(record) is not None

    def is_legacy_upscaled(self, record: Resource) -> bool:
        """早先版本就地覆盖原图的旧资源: 有 ``sr`` 标记、没有成品路径, 盘上那份就是超分结果, 原图已不在."""
        sr = (record.meta or {}).get("sr")
        return isinstance(sr, dict) and "file" not in sr and self._matches_record(self.full_path(record), record)

    def served(self, record: Resource) -> tuple[Path, str | None]:
        """对外提供 (展示、整理落盘) 的那份文件与它的内容哈希: 有有效成品用成品, 否则是原图."""
        product = self.sr_path(record)
        if product is None:
            return self.full_path(record), record.content_hash
        return product, record.meta["sr"]["file"].get("sha256")

    async def preferred(self, url: str, path: Path) -> Path:
        """``acquire`` 得到的原图 ``path`` 换成它的超分成品 (有效时); 没有记录或成品时原样返回."""
        token = internal_url_hash(url)
        if token is not None:
            found = await self.get_by_url_hash(token)
            record = found[0] if found else None
        else:
            record = await self.get_by_url(url)
        return self.served(record)[0] if record is not None else path

    def has_legacy_marker(self, record: Resource) -> bool:
        """带早先就地覆盖留下的旧标记: 有 ``sr``、没有成品路径 (不看盘上字节是否仍对得上记录)."""
        sr = (record.meta or {}).get("sr")
        return isinstance(sr, dict) and "file" not in sr

    @staticmethod
    def restore_due(record: Resource, *, now: datetime | None = None) -> bool:
        """上次取回原图失败已过退避期 (或从没失败过)."""
        fail = (record.meta or {}).get(META_RESTORE_FAIL)
        if not isinstance(fail, dict):
            return True
        try:
            last = datetime.fromisoformat(str(fail.get("at")))
        except ValueError:
            return True
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        return (now or datetime.now(UTC)) - last >= RESTORE_BACKOFF

    async def patch_meta(self, url: str, *, set_: dict | None = None, remove: Iterable[str] = ()) -> bool:
        """改一行的 ``meta`` 键 (不动文件); 无此行返回假."""
        async with self._serialized(url):
            return await self._patch_meta_locked(url, set_, remove)

    async def _patch_meta_locked(self, url: str, set_: dict | None, remove: Iterable[str]) -> bool:
        async with self._write_session() as session:
            row = (await session.exec(select(Resource).where(Resource.url == url))).first()
            if row is None:
                return False
            meta = {k: v for k, v in (row.meta or {}).items() if k not in set(remove)}
            meta.update(set_ or {})
            row.meta = meta
            session.add(row)
            await session.commit()
            return True

    async def restore_original(
        self, resource: Resource, client: WebClient, *, now: datetime | None = None
    ) -> RestoreFailure | None:
        """早先就地覆盖了原图的旧资源: 从 ``Resource.url`` 重新下载原图写回原位, 记录改回「未超分」.

        成功返回 None, 否则返回失败 (盘上现有那份不动). 只有确定性失败 (``RestoreFailure.permanent``: 占位图、404/410、
        不是图片、尺寸不符) 才在 ``meta`` 记一次失败 (次数与时间, 见 ``restore_due``), 连接失败、超时、写回失败不退避.
        下载沿用图片代理的出口检查 (不接受内网地址) 与正文大小上限. 派生资源 (裁切产物) 没有可下载的来源,
        不处理 (见 ``rebuild_derived``).
        写回前核对下载图与旧标记推得的原图: 长宽比一致 (±1%) 且不小于期望尺寸 (盘上字节与记录对不上时不推期望尺寸).
        """
        url = resource.url
        if is_archive_key(url):  # (fork) 存档副本的键是合成地址, 没有可通用请求的来源, 也不会带旧超分标记
            return None
        if not url.startswith(("http://", "https://")):
            return RestoreFailure("派生资源没有可重新下载的来源", permanent=True)
        async with self._serialized(url):
            failure = await self._restore_locked(url, client)
            if failure is not None and failure.permanent:
                await self._note_restore_failure(url, now=now)
            return failure

    async def _note_restore_failure(self, url: str, *, now: datetime | None = None) -> None:
        """记下取回原图的确定性失败; 时间用调用方的时钟 (与 ``restore_due`` 判退避同一个时钟)."""
        async with self._session() as session:
            row = (await session.exec(select(Resource).where(Resource.url == url))).first()
        if row is None:
            return
        previous = (row.meta or {}).get(META_RESTORE_FAIL)
        count = previous.get("count", 0) if isinstance(previous, dict) else 0
        await self._patch_meta_locked(
            url, {META_RESTORE_FAIL: {"count": int(count) + 1, "at": (now or datetime.now(UTC)).isoformat()}}, ()
        )

    @staticmethod
    def _size_matches(got: tuple[int, int] | None, expected: tuple[int, int]) -> bool:
        """长宽比一致 (±1%) 且各边不小于期望尺寸 (容 1 像素)."""
        if got is None or got[1] <= 0 or expected[1] <= 0:
            return False
        if got[0] < expected[0] - SIZE_TOLERANCE or got[1] < expected[1] - SIZE_TOLERANCE:
            return False
        return abs(got[0] / got[1] - expected[0] / expected[1]) <= ASPECT_TOLERANCE * (expected[0] / expected[1])

    async def _restore_locked(self, url: str, client: WebClient) -> RestoreFailure | None:
        async with self._session() as session:
            record = (await session.exec(select(Resource).where(Resource.url == url))).first()
        if record is None:
            return RestoreFailure("资源记录已不存在")
        if not self.has_legacy_marker(record):
            return None
        dest = self.full_path(record)
        # 只有盘上字节仍是记录里那份, 才能按旧标记的倍率推出原图尺寸; 对不上就不做尺寸校验.
        expected = unscaled_size(record, dest) if self._matches_record(dest, record) else None
        part = dest.with_name(f"{dest.stem}.{uuid4().hex}.part{dest.suffix}")
        placeholder: list[str] = []
        statuses: list[int] = []
        info_out: list[RemoteInfo] = []

        def reject_placeholder(final_url: str) -> bool:
            if _is_placeholder_url(final_url):
                placeholder.append(final_url)
                return True
            return False

        # 记录的 kind 沿用这个网址最近一条 GET 观测的 (取回原图时已不知道当初是海报还是预告); 没有就按记录判视频
        observed_kind = await rc.inherited_kind(url) or (VIDEO_KIND if self._is_video(record, None) else None)

        async def failed(
            failure: RestoreFailure,
            outcome: str,
            *,
            status: int | None = None,
            content_type: str | None = None,
            size: int | None = None,
            sha256: str | None = None,
            detail: dict[str, object] | None = None,
        ) -> RestoreFailure:
            """取回原图在外站一侧的失败也是观测: 记进第一层 (不影响判定)."""
            await rc.note_resource_fetch(
                url,
                outcome,
                kind=observed_kind,
                http_status=status,
                content_type=content_type,
                size=size,
                sha256=sha256,
                prior_sha256=record.content_hash,
                detail={"restore": True, "reason": str(failure), **(detail or {})},
            )
            return failure

        try:
            if not await client.download(
                url,
                part,
                egress=IMAGE_FETCH_EGRESS,
                max_bytes=IMAGE_FETCH_MAX_BYTES,
                reject_final_url=reject_placeholder,
                status_out=statuses,
                info_out=info_out,
            ):
                status = statuses[-1] if statuses else None
                if placeholder:
                    return await failed(
                        RestoreFailure("上游已把该图换成占位图", permanent=True),
                        rc.OUTCOME_PLACEHOLDER_REJECTED,
                        status=status,
                        detail={"final_url": placeholder[0]},
                    )
                if any(code in (404, 410) for code in statuses):
                    return await failed(
                        RestoreFailure(f"上游已没有该图 (HTTP {statuses[-1]})", permanent=True),
                        rc.OUTCOME_HTTP_ERROR,
                        status=status,
                    )
                return await failed(RestoreFailure("重新下载失败", download=True), rc.OUTCOME_HTTP_ERROR, status=status)
            mime = detect_media_type(part)
            got_status = info_out[0].status if info_out else None
            got_type = (info_out[0].content_type if info_out else None) or mime
            got_size = part.stat().st_size
            if not is_image_mime(mime):
                return await failed(
                    RestoreFailure("下载到的不是图片", permanent=True),
                    rc.OUTCOME_NOT_IMAGE,
                    status=got_status,
                    content_type=got_type,
                    size=got_size,
                )
            got_hash = self._hash_file(part)
            if is_placeholder_sha256(got_hash, self._ledger.confirmed_placeholder()):
                return await failed(
                    RestoreFailure("上游已把该图换成占位图", permanent=True),
                    rc.OUTCOME_PLACEHOLDER_REJECTED,
                    status=got_status,
                    content_type=got_type,
                    size=got_size,
                    sha256=got_hash,
                )
            got = probe_size(part)
            if expected is not None and not self._size_matches(got, expected):
                return await failed(
                    RestoreFailure(f"尺寸与原图不符 (下载 {got}, 应为 {expected})", permanent=True),
                    rc.OUTCOME_SIZE_MISMATCH,
                    status=got_status,
                    content_type=got_type,
                    size=got_size,
                    sha256=got_hash,
                    detail={"got": got, "expected": expected},
                )
            try:
                archived = self._archive_legacy_product(record, dest, part)  # 写回原图前另存超分结果 (Q148)
            except OSError as exc:
                return RestoreFailure(f"另存旧超分结果失败: {exc}")
            if not await self._register_legacy(url, archived):  # (fork)
                return RestoreFailure("资源记录已不存在")
            async with self._write_session() as session:
                row = (await session.exec(select(Resource).where(Resource.url == url))).first()
                if row is None:
                    return RestoreFailure("资源记录已不存在")
                row.size = part.stat().st_size
                row.content_hash = self._hash_file(part)
                row.mime_type = mime
                row.meta = {
                    k: v for k, v in (row.meta or {}).items() if k not in {"sr", META_RESTORE_FAIL, META_PLACE_PENDING}
                }
                session.add(row)
                await session.flush()
                try:
                    await _replace_with_retry(part, dest)
                except OSError as exc:
                    return RestoreFailure(f"写回原图失败: {exc}")
                await session.commit()
            await rc.note_resource_fetch(
                url,
                rc.OUTCOME_RESTORED,
                kind=observed_kind,
                http_status=got_status,
                content_type=got_type,
                size=got_size,
                sha256=got_hash,
                prior_sha256=record.content_hash,
                detail={"restore": True},
            )
            return None
        finally:
            with suppress(OSError):
                part.unlink(missing_ok=True)

    async def derived_dependents(self, src_url: str) -> list[Resource]:
        """以 ``src_url`` 为源的裁切派生资源."""
        # (fork) locator 以源网址的哈希开头 (``derived_locator``), 按 url 索引取这一段, 不读整张表
        prefix = derived_locator(src_url, "crop", "")
        stmt = select(Resource).where(col(Resource.url) >= prefix, col(Resource.url) < f"{prefix[:-1]};")
        async with self._session() as session:
            rows = list((await session.exec(stmt)).all())
        return [
            r for r in rows if isinstance(r.meta, dict) and r.meta.get("op") == "crop" and r.meta.get("src") == src_url
        ]

    async def rebuild_derived(self, url: str, producer: Callable[[Path], Awaitable[bool]]) -> str | None:
        """就地重做一条派生资源: locator / 文件路径 / 内部 URL 都不变 (读取路径不会 404), 只换内容与哈希,
        并清掉超分标记与成品. 成功返回 None, 否则返回原因, 盘上现有那份不动."""
        async with self._serialized(url):
            async with self._session() as session:
                record = (await session.exec(select(Resource).where(Resource.url == url))).first()
            if record is None:
                return "资源记录已不存在"
            dest = self.full_path(record)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(f"{dest.stem}.{uuid4().hex}.part{dest.suffix}")
            try:
                if not await producer(tmp) or not tmp.exists():
                    return "重新裁切失败"
                old_product = self._sr_any_path(record)
                try:
                    archived = self._archive_legacy_product(record, dest, tmp)  # 旧就地超分的裁切: 重做前另存 (Q148)
                except OSError as exc:
                    return f"另存旧超分结果失败: {exc}"
                if not await self._register_legacy(url, archived):  # (fork)
                    return "资源记录已不存在"
                async with self._write_session() as session:
                    row = (await session.exec(select(Resource).where(Resource.url == url))).first()
                    if row is None:
                        return "资源记录已不存在"
                    row.size = tmp.stat().st_size
                    row.content_hash = self._hash_file(tmp)
                    row.mime_type = detect_media_type(tmp)
                    row.meta = {
                        k: v
                        for k, v in (row.meta or {}).items()
                        if k not in {"sr", META_RESTORE_FAIL, META_PLACE_PENDING, META_RECROP}
                    }
                    session.add(row)
                    await session.flush()
                    try:
                        await _replace_with_retry(tmp, dest)
                    except OSError as exc:
                        return f"写回失败: {exc}"
                    await session.commit()
                if old_product is not None:
                    with suppress(OSError):
                        old_product.unlink(missing_ok=True)
                return None
            finally:
                with suppress(OSError):
                    tmp.unlink(missing_ok=True)

    async def acquire_first(
        self,
        urls: list[str],
        client: WebClient,
        *,
        kind: ResourceKind | None = None,
        size_policy: SizePolicy | None = None,
    ) -> AcquireResult:
        if not urls:
            return AcquireResult(success=False, failed=[])

        # 逐 URL 尝试, 成功即停.
        failed: list[str] = []
        for url in urls:
            path = await self.acquire(url, client, kind=kind, size_policy=size_policy)
            if path:
                return AcquireResult(success=True, path=path, used_url=url, failed=failed)
            failed.append(url)
            logger.debug("download source failed, trying next", url=url)

        logger.warning("all download sources exhausted", urls_tried=len(urls))
        return AcquireResult(success=False, path=None, used_url=None, failed=failed)

    async def acquire_extrafanart(
        self,
        urls_by_site: dict[str, list[str]],
        priority: list[str],
        client: WebClient,
        *,
        recheck_hours: float | None = None,
        size_policy: SizePolicy | None = None,
        archive_fallback: bool = False,
        report: ExtrafanartReport | None = None,
        other_edition: Collection[str] = (),  # (fork) 版次与文件不同的站, 画面不同时最后才用
        edition_compare: EditionCompare | None = None,  # (fork) 让不让位的判法
        current: Sequence[str] = (),  # (fork) 库里现用那组的地址: 同一批画面且没有明显更好时留用
    ) -> list[Path]:
        """按站点顺序逐站下载, 第一个下齐的站胜出; 都不齐时取下到张数最多的站 ((fork), 见 ``stills_round.acquire_still_set``).

        (fork) 整站提前停: 一个站最前面 ``EXTRAFANART_GONE_PROBE`` 张都按「已下架」(重定向到占位图 / 命中占位图哈希 / 404、410)
        拒收时, 该站里与它们同类别的其余地址不再请求, 直接换下一站; 超时、5xx 等瞬时失败不算已下架, 不提前停.
        (fork) 下架片剧照存档兜底: 所有站都没下到时, ``archive_fallback`` 为真则取 DMM 剧照在 Wayback 的存档副本 (见 ``archive_still``).
        (fork) 下架片剧照兜底: 给了 ``report`` 时逐张记下结果 (``stills_round.ExtrafanartReport``), 刮削据此决定要不要请求只补剧照的兜底来源.
        """
        paths = await acquire_still_set(  # (fork) 取整套剧照, 实现在 stills_round
            self,
            urls_by_site,
            priority,
            client,
            recheck_hours,
            size_policy,
            report=report,
            concurrency=EXTRAFANART_CONCURRENCY,
            other_edition=other_edition,
            edition_compare=edition_compare,
            current=current,
        )
        if paths:
            return paths
        if archive_fallback:  # (fork) 下架片剧照存档兜底
            from .archive_still import acquire_archived_stills

            archived = await acquire_archived_stills(
                self, urls_by_site, client, recheck_hours=recheck_hours, size_policy=size_policy, report=report
            )
            if report is not None:  # (fork) 下架片剧照兜底
                report.obtained += len(archived)
                report.archived += len(archived)
            return archived
        return []

    async def _gated_acquire(
        self,
        gate: asyncio.Semaphore,
        url: str,
        client: WebClient,
        recheck_hours: float | None = None,
        size_policy: SizePolicy | None = None,
        *,
        verdict_out: list[str] | None = None,  # (fork) 下架片剧照兜底
    ) -> Path | None:
        async with gate:
            return await self.acquire(
                url,
                client,
                recheck_hours=recheck_hours,
                kind=extrafanart_kind(url),
                size_policy=size_policy,
                verdict_out=verdict_out,  # (fork) 下架片剧照兜底
            )

    async def mark_placed(self, url: str, path: Path | str, *, test_mode: bool = False) -> bool:
        """记下这条资源已落盘到库里的 ``path`` (按路径去重, 保留最早的落盘时间); 无此行返回假.

        ``test_mode`` 为真表示这次落盘发生在测试模式下 (账本里可撤回), 记为 ``"test_mode": true``;
        到期清理在账本里还有记录时不碰这样的条目 (撤回后库里那份会消失, 本机这份就是唯一的).
        """
        target = str(path)
        async with self._serialized(url), self._write_session() as session:
            row = (await session.exec(select(Resource).where(Resource.url == url))).first()
            if row is None:
                return False
            meta = dict(row.meta or {})
            placed = [p for p in meta.get(META_PLACED, []) if isinstance(p, dict)]
            if any(p.get("path") == target for p in placed):
                return True
            entry: dict[str, object] = {"path": target, "at": datetime.now(UTC).isoformat()}
            if test_mode:
                entry["test_mode"] = True
            placed.append(entry)
            meta[META_PLACED] = placed
            row.meta = meta
            session.add(row)
            await session.commit()
            return True

    async def list_placed(self) -> list[Resource]:
        """有落盘记录、且本机文件没被主动清掉的资源行 (到期清理的候选); 在 SQL 里筛, 不把全部资源行读出来."""
        placed = func.json_extract(col(Resource.meta), "$.placed")
        state = func.json_extract(col(Resource.meta), "$.local.state")
        async with self._session() as session:
            result = await session.exec(
                select(Resource).where(placed.is_not(None), func.coalesce(state, "") != LOCAL_OFFLOADED)
            )
            return list(result.all())

    async def _offload_locked(self, session: AsyncSession, record: Resource, reason: str) -> int | None:
        """已在 URL 锁与写会话内: 只删本机文件并把记录标成 offloaded; 返回释放的字节数, 文件已不在盘上返回 ``None`` (不改记录)."""
        path = self.full_path(record)
        try:
            freed = path.stat().st_size
        except FileNotFoundError:
            return None
        path.unlink()
        meta = dict(record.meta or {})
        meta[META_LOCAL] = {"state": LOCAL_OFFLOADED, "at": datetime.now(UTC).isoformat(), "reason": reason}
        record.meta = meta
        session.add(record)
        await session.commit()
        return freed

    async def _invalidate_locked(self, session: AsyncSession, record: Resource) -> int:
        """已在 URL 锁与写会话内: 删记录与文件, 返回释放的字节数. 文件删不掉时抛 ``OSError``, 记录保留."""
        path = self.full_path(record)
        inside = self.contains(path)
        try:
            freed = path.stat().st_size if inside else 0
        except FileNotFoundError:
            freed = 0
        await session.delete(record)
        await session.flush()
        # 先删成品再删原图: 成品只要落在 sr_dir 内就删 (哪怕已失效); 原图删不掉时抛错, 记录保留.
        for product in self.registered_products(record):
            with suppress(OSError):
                freed += product.stat().st_size
                product.unlink(missing_ok=True)
        if inside:  # (fork) 记录里的路径越出缓存目录 (``..``、盘符) 时只删记录, 不碰那个文件
            path.unlink(missing_ok=True)
        else:
            logger.warning("resource file outside the cache directories left alone", url=record.url)
        await session.commit()
        return freed

    async def offload_local(self, url: str, reason: str, *, expect_hash: str | None = None) -> int:
        """只删本机文件, 记录 (URL、哈希、下载时间等) 保留, ``meta["local"]`` 记为 offloaded 与原因; 返回释放的字节数.

        文件已不在盘上返回 0 且不改记录. 文件删不掉时抛 ``OSError``, 记录不变.
        ``expect_hash`` 给出时在锁内复核: 落盘记录仍在且 ``content_hash`` 与它一致才删, 否则不删 (返回 0, 记日志):
        调用方核对库里那份之后、拿到锁之前, 整理 / 重下可能已换了本机文件或清了落盘记录.
        """
        async with self._serialized(url), self._write_session() as session:
            record = (await session.exec(select(Resource).where(Resource.url == url))).first()
            if record is None or is_user_import(record):  # (fork) 用户导入的原件不清
                return 0
            if expect_hash is not None and (
                not (record.meta or {}).get(META_PLACED) or record.content_hash != expect_hash
            ):
                logger.info("offload skipped: record changed since check", url=url)
                return 0
            return await self._offload_locked(session, record, reason) or 0

    async def relocate(self, url: str, *, to_discarded: bool, on_conflict: Callable[[], None] | None = None) -> bool:
        """(fork) 把这条资源在数据目录里的文件 (原图与超分成品) 挪进 ``discarded/`` (``to_discarded``) 或挪回原处, 记录里的路径一起改.

        只在数据目录内换位置 (同一磁盘, 改名), 保持 ``resources/<分片>/<文件>`` 的相对结构; 返回是否动了东西.
        原位置没有文件的不动记录 (本机文件已清 / 已丢, 之后重下会落回原处并改记录); 目标位置已有文件的跳过并记日志, 不覆盖.
        只在上次进程中断于「文件已挪、记录未改」时: 原位置没有文件而目标位置有, 只补改记录.
        先挪文件再写库, 写库失败则把文件挪回.
        """
        async with self._serialized(url), self._write_session() as session:
            record = (await session.exec(select(Resource).where(Resource.url == url))).first()
            if record is None:
                return False
            moves: list[tuple[Path, Path]] = []
            meta = copy.deepcopy(record.meta or {})
            changed = False

            def plan(rel: str, src_root: Path, dst_rel: str, dst_root: Path) -> bool:
                """登记一条要挪的文件; 返回记录里的相对路径要不要改成 ``dst_rel``."""
                src, dst = src_root / rel, dst_root / dst_rel
                if not (self.contains(src) and self.contains(dst)):
                    logger.warning("resource relocate skipped: path escapes the cache directories", url=url, path=rel)
                    return False
                if src.is_file() and not dst.exists():
                    moves.append((src, dst))
                    return True
                if not src.exists() and dst.is_file():
                    return True  # 文件已在目标位置, 只补改记录
                if src.exists() and dst.exists():
                    # 挪回时原处已有同样的内容 (重下过): 删掉 discarded/ 里那份、改记录
                    if not to_discarded and record.content_hash and _sha256_file(dst) == record.content_hash:
                        src.unlink(missing_ok=True)
                        return True
                    if on_conflict is not None:
                        on_conflict()
                    logger.warning("resource relocate skipped: target exists", url=url, target=str(dst))
                return False

            rel = record.file_path
            if to_discarded != is_discarded_rel(rel):
                dst_rel = (
                    f"{DISCARDED_RESOURCES}/{rel}" if to_discarded else rel.removeprefix(f"{DISCARDED_RESOURCES}/")
                )
                src_root = self.data_dir if is_discarded_rel(rel) else self._base_dir
                dst_root = self._base_dir if not to_discarded else self.data_dir
                if plan(rel, src_root, dst_rel, dst_root):
                    record.file_path = dst_rel
                    changed = True
            for key in SR_META_KEYS:
                block = meta.get(key)
                info = block.get("file") if isinstance(block, dict) else None
                sr_rel = info.get("path") if isinstance(info, dict) else None
                if (
                    not isinstance(info, dict)
                    or not isinstance(sr_rel, str)
                    or to_discarded == is_discarded_rel(sr_rel)
                ):
                    continue
                dst_rel = f"{DISCARDED_SR}/{sr_rel}" if to_discarded else sr_rel.removeprefix(f"{DISCARDED_SR}/")
                if plan(sr_rel, self._sr_base(sr_rel), dst_rel, self._sr_base(dst_rel)):
                    info["path"] = dst_rel
                    changed = True
            if not changed:
                return False
            done: list[tuple[Path, Path]] = []
            try:
                for src, dst in moves:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    await _replace_with_retry(src, dst)
                    done.append((src, dst))
                record.meta = meta
                session.add(record)
                await session.commit()
            except BaseException:
                await session.rollback()
                for src, dst in reversed(done):
                    try:
                        dst.replace(src)
                    except OSError as exc:  # (fork)
                        task_issues.warn("缓存文件挪回原处 (记录指向原处, 文件留在了新处)", dst.name, exc)
                raise
            for src, _ in moves:
                with suppress(OSError):
                    _prune_empty_dirs(src.parent, self._prune_stop(src))
            return True

    def _prune_stop(self, path: Path) -> Path:
        """清空目录时停在哪: 缓存树根本身保留."""
        for root in (self._base_dir, self.sr_dir):
            if path.is_relative_to(root):
                return root
        return self.data_dir

    def _sr_base(self, rel: str) -> Path:
        """成品记录里的相对路径所相对的根: ``discarded/`` 开头的是数据目录, 其余是 ``sr_dir``."""
        return self.data_dir if is_discarded_rel(rel) else self.sr_dir

    async def invalidate(self, url: str) -> int:
        """删除记录与文件, 返回释放的字节数 (无记录或文件已不在盘上为 0). 文件删不掉时抛 ``OSError``, 记录保留."""
        async with self._serialized(url), self._write_session() as session:
            record = (await session.exec(select(Resource).where(Resource.url == url))).first()
            if record is None:
                return 0
            return await self._invalidate_locked(session, record)

    async def _sr_registered(self, path: Path) -> bool:
        """某条成品路径此刻是否被记录登记 (直接查库, 不用旧快照)."""
        try:
            rel = path.resolve().relative_to(self.sr_dir.resolve()).as_posix()
        except OSError, ValueError:
            return True  # 范围外的不归这里管, 当作已登记 (不删)
        async with self._session() as session:
            row = (
                await session.exec(
                    select(Resource.id)
                    .where(
                        (func.json_extract(col(Resource.meta), "$.sr.file.path") == rel)
                        | (func.json_extract(col(Resource.meta), f"$.{META_SR_LEGACY}.file.path") == rel)
                        | (func.json_extract(col(Resource.meta), f"$.{META_SR_EXTRA}.file.path") == rel)
                    )
                    .limit(1)
                )
            ).first()
        return row is not None

    async def purge_orphan_products(self, *, min_age_seconds: float = ORPHAN_MIN_AGE_SECONDS) -> tuple[int, int]:
        """清掉 ``resources-sr`` 里没有任何记录登记的文件 (记录已删、格式换了遗留的); 返回 (个数, 字节).

        - 修改时间不到 ``min_age_seconds`` (默认 30 分钟) 的文件一律跳过, 不论文件名: 刚写出、还没登记的成品属于正在跑的超分.
        - 删除前对该路径再查一次数据库, 确认此刻仍未登记.
        - 用 ``os.walk`` 且不跟随链接: 联接点 / 符号链接目录剪枝不进入; 每个文件先解析真实路径, 不在 ``resources-sr`` 根内的跳过.
        """
        root_dir = self.sr_dir
        if not root_dir.is_dir():
            return 0, 0
        root = root_dir.resolve()
        known = {p for r in await self.list_all() for p in self.registered_products(r)}
        candidates = await asyncio.to_thread(_unregistered_files, root_dir, root, known, min_age_seconds)  # (fork)
        removed = freed = 0
        for real, size in candidates:
            if await self._sr_registered(real):
                continue
            try:
                real.unlink()
            except OSError:
                continue
            removed += 1
            freed += size
        return removed, freed

    async def _purge_row(
        self, url: str, reason: str, *, keep_provenance: bool, protect_placed: bool = False
    ) -> tuple[int, bool]:
        """在 URL 锁内重读该行再判断后清掉; 返回 (释放字节数, 是否算作清除一条).

        判断和删除在同一把锁里: 判断之后整理才给记录加了落盘记录, 也不会整行连本机文件被删.
        - ``protect_placed`` 且行带落盘记录: 跳过, 不算清除.
        - ``keep_provenance`` 且行带出处 (``_has_provenance``): 只删本机文件、记录保留; 本机文件本来就不在盘上
          (已清过) 不算清除、释放 0.
        - 其余整行删 (无记录算不清除).
        """
        async with self._serialized(url), self._write_session() as session:
            record = (await session.exec(select(Resource).where(Resource.url == url))).first()
            if record is None:
                return 0, False
            if is_user_import(record):  # (fork) 用户导入的原件不清
                return 0, False
            if protect_placed and (record.meta or {}).get(META_PLACED):
                return 0, False
            if keep_provenance and _has_provenance(record):
                freed = await self._offload_locked(session, record, reason)
                return (freed or 0), freed is not None
            return await self._invalidate_locked(session, record), True

    async def purge_urls(
        self,
        urls: Iterable[str],
        *,
        keep_provenance: bool = False,
        protect_placed: bool = False,
        reason: str = OFFLOAD_REASON_UNREFERENCED,
    ) -> ResourcePurge:
        """逐条删除指定 locator 的记录与文件; 单条失败 (文件被占用等) 记入结果, 该条记录保留, 不中断其余.

        ``keep_provenance``: 带落盘记录 / 重下历史 / 已清已丢标记的行只删本机文件、记录保留 (同 ``purge_unreferenced``),
        ``reason`` 写进 ``meta["local"]["reason"]``; 本机文件本来就不在的这类行不计入 ``removed``.
        ``protect_placed``: 带落盘记录的行不动 (判断在锁内、删除前重做).
        """
        result = ResourcePurge()
        for url in urls:
            try:
                freed, counted = await self._purge_row(
                    url, reason, keep_provenance=keep_provenance, protect_placed=protect_placed
                )
            except OSError as exc:
                logger.warning("resource purge failed", url=url, error=str(exc))
                result.failed.append((url, str(exc)))
                continue
            if counted:
                result.removed += 1
                result.freed_bytes += freed
        return result

    async def purge_unreferenced(
        self, live_urls: set[str], live_hashes: set[str], *, protect_placed: bool = False
    ) -> int:
        """清掉没被任何影片 / 演员引用的资源; 返回处理条数.

        ``protect_placed``: 测试模式开着、或账本里还有可撤回记录时为真 (撤回后库里那份会消失, 本机文件是唯一的一份),
        带落盘记录的行一律不动 (比只看 ``placed[].test_mode`` 更保守).

        存活: url 在 ``live_urls``, 或 url_hash 在 ``live_hashes`` (内部相对 URL ``/api/resources/{hash}``).
        带落盘记录 (``placed``) 、重下历史 (``history``) 或本机文件已被清 / 已丢 (``offloaded`` / ``missing``) 的行,
        记录是「下架后还能知道从哪下、库里那份是什么」的唯一线索, 只删本机文件 (若还在), 记录保留.
        存活判断用开头读出的快照 (引用关系不在锁内), 出处 / 保护判断在 URL 锁内重做.
        """
        removed = 0
        for resource in await self.list_all():
            if resource.url in live_urls or _url_hash(resource.url) in live_hashes:
                continue
            _, counted = await self._purge_row(
                resource.url, OFFLOAD_REASON_UNREFERENCED, keep_provenance=True, protect_placed=protect_placed
            )
            if counted:
                removed += 1
        return removed

    @staticmethod
    def _hash_file(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()

    def _matches_record(self, path: Path, record: Resource) -> bool:
        """路径上的字节是否仍是 ``record`` 记的那份."""
        if record.content_hash is None or record.size is None or not path.exists():
            return False
        if path.stat().st_size != record.size:
            return False
        return self._hash_file(path) == record.content_hash
