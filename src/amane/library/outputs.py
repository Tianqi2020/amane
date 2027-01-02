"""第三层成果清单: amane 往媒体库路径写了什么、什么时候、哪个任务、哪部片、写出时长什么样 (指纹).

独立 SQLite (``outputs.db``), 只追加, 不经 Alembic, 数据管理页归「受保护」; 表结构版本用 ``PRAGMA user_version`` 自管, 会话级单连接,
首次有东西要记才建文件. 与测试模式账本 (``journal.py``) 的区别: 账本只在测试模式开着时记、撤回或清空后就没了, 为的是撤回;
清单**一直在记** (测试模式开或关都记), 为的是事后核对 NAS 现状、知道某个文件是哪次哪套数据生成的.

记录点是 ``fsops`` 的写盘原语 (``create`` / ``move`` / ``remove`` / ``remove_tree`` / ``purge``) 与撤回 (``undo.py``); 少数不经 ``fsops``
的原地覆盖写 (关闭测试模式时的 NFO 临时文件改名顶替) 在写成功之后调 ``record_write`` 补记. 规则:

- **记清单失败绝不能让写盘失败**: 所有 ``record_*`` 都吞掉异常, 只记 ERROR 日志、计数加一, 并往 ``outputs.unrecorded.jsonl`` 追加一行
  (数据管理页与核对结果据此显示「有 N 次没记进清单」). 记录放在磁盘动作成功之后.
- 只追加: 同一路径 (规范化后的 ``path_key``) 永远只有一条当前行; 新行写入时旧行的 ``superseded_by`` 指向它.
- 回收目录 (``.amane_trash``) 与测试模式存放处 (``.amane_undo``) 里的东西不是成果, 不记「在那里」的行: 挪进去只在原路径记一行
  ``remove`` (``to_path`` 是去向), 从里面挪出来只在新路径记一行 ``move_in`` (``from_path`` 是来源). 永久清理 (``purge``) 只发生在这两个目录里,
  不记行 (原路径那行 ``remove`` 的 ``to_path`` 已指向回收位置).
- 目录被挪走或删除时, 清单里该目录之下的当前行逐条跟着记 (``move_out`` / ``move_in`` 或 ``remove``), 清单与磁盘一致.
- 归属 (哪部片) 由 ``output_owner`` 上下文提供; 没设置时 ``metadata_id`` / ``media_file_id`` / ``number`` 为空, 不报错.

路径规范化 (``normalize_path`` / ``output_key``): 绝对化并折叠 ``..`` (不解析符号链接、不碰网络), 去掉 Windows 扩展长度前缀; 比较键再做
NFC 与 ``normcase`` (Windows 上大小写、分隔符统一; UNC 路径 ``\\\\server\\share`` 照常; Linux 保持区分大小写), 与测试模式账本的
``normcase`` 口径一致.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Awaitable, Callable, Generator, Mapping, Sequence
from compression import zstd
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from .. import failures, task_issues  # (fork)
from ..build_info import code_version
from ..live_setting import live
from ..sources.safeopen import DatabaseTooNew, DatabaseUnavailable, OpenBackoff, precheck, sqlite_uri, too_new
from ..store_backup import backup_if_outdated
from ..utils.path import link_target, path_key, strip_extended_prefix
from .journal import HASH_LIMIT_BYTES, MTIME_TOLERANCE_NS, get_journal
from .rules import RESERVED_DIRNAMES

if TYPE_CHECKING:
    from ..db.models import SortOrder
    from ..db.repository import Repository
    from ..db.review_sort import OutputSortField, OutputStaleSortField

logger = structlog.get_logger()

OUTPUTS_DB_NAME = "outputs.db"
UNRECORDED_NAME = "outputs.unrecorded.jsonl"
"""没记进清单的写盘动作 (一行一次): 清单库写不进去时的备忘, 行数就是「有 N 次没记进清单」."""
SCHEMA_VERSION = 2
"""v2 (第三层 PR-B): ``outputs`` 加 ``basis_*`` 列 (NFO 写出时的依据), 新表 ``output_staleness`` (过期检查结果). 旧库打开时补列, 已写的行一律没有依据."""
CONTENT_LIMIT_BYTES = 256 * 1024
"""NFO / strm / 字幕这类小文本不超过此大小时存 zstd 压缩的原文."""
BUSY_TIMEOUT_S = 1.0
NUMBER_FILL_BATCH = 2000
"""(fork) 启动后补番号时一个写事务更新几部影片的行."""
WRITE_BACKOFF_S = 10.0
"""写清单撞上外部进程持有的锁后, 这么多秒内不再尝试写 (直接记为没记进清单), 免得每次写盘都白等满超时."""

OUTPUTS = "outputs"
OUTPUT_CHECKS = "output_checks"
OUTPUT_STALENESS = "output_staleness"
_KNOWN_TABLES = frozenset({OUTPUTS, OUTPUT_CHECKS, OUTPUT_STALENESS, "sqlite_sequence"})

BASIS_COLUMNS = (
    "basis_judgment_id",
    "basis_values_digest",
    "basis_fields",
    "basis_sources_digest",
    "basis_settings",
    "basis_partial",
)
"""``outputs`` v2 新增的列; 只有 ``kind = nfo`` 且当前动作是写入的行才有值."""
_BASIS_COLUMN_TYPES = {
    "basis_judgment_id": "INTEGER",
    "basis_values_digest": "TEXT",
    "basis_fields": "TEXT",
    "basis_sources_digest": "TEXT",
    "basis_settings": "TEXT",
    "basis_partial": "INTEGER",
}


class OutputKind(StrEnum):
    NFO = "nfo"
    POSTER = "poster"
    FANART = "fanart"
    THUMB = "thumb"
    EXTRAFANART = "extrafanart"
    ACTOR_IMAGE = "actor_image"
    TRAILER = "trailer"
    SUBTITLE = "subtitle"
    VIDEO = "video"
    LINK = "link"
    STRM = "strm"
    OTHER = "other"


class OutputAction(StrEnum):
    CREATE = "create"
    """路径上原来没有东西."""
    REPLACE = "replace"
    """路径上原来有东西, 被 amane 的写入顶替."""
    MOVE_IN = "move_in"
    """视频等被 amane 挪到这个路径 (``from_path`` 是来源)."""
    MOVE_OUT = "move_out"
    """原先在这个路径的东西被 amane 挪走了 (``to_path`` 是去向)."""
    REMOVE = "remove"
    """被 amane 删除 (挪进回收目录 / 存放处, ``to_path`` 是去向) 或永久清理."""
    UNDONE = "undone"
    """测试模式撤回把这个路径上 amane 的产物删掉或放回了原样, 清单里不再有成果在这里."""


PRESENT_ACTIONS = frozenset({OutputAction.CREATE, OutputAction.REPLACE, OutputAction.MOVE_IN})
"""当前行是这些动作时, 清单认为这个路径上现在应该有 amane 写出的东西 (核对任务只核对它们)."""

TEXT_KINDS = frozenset({OutputKind.NFO, OutputKind.STRM, OutputKind.SUBTITLE})
"""存原文的种类 (不超过 ``CONTENT_LIMIT_BYTES``); 图片与视频只存指纹."""

_SUBTITLE_SUFFIXES = frozenset({".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx", ".sup", ".smi"})
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tbn", ".avif"})
_VIDEO_SUFFIXES = frozenset(
    {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".m2ts", ".flv", ".webm", ".rmvb", ".mpg", ".mpeg", ".iso"}
)
_FANART_STEMS = ("fanart", "backdrop", "background")
_THUMB_STEMS = ("thumb", "landscape", "cover")


def infer_kind(path: Path | str) -> OutputKind:
    """调用点没传种类时按文件名推断 (图片按名字末尾的 poster / fanart / thumb, 所在目录 extrafanart / .actors)."""
    p = Path(path)
    suffix = p.suffix.lower()
    stem = p.stem.lower()
    parents = {part.lower() for part in p.parent.parts}
    if suffix == ".nfo":
        return OutputKind.NFO
    if suffix == ".strm":
        return OutputKind.STRM
    if suffix in _SUBTITLE_SUFFIXES:
        return OutputKind.SUBTITLE
    if suffix in _IMAGE_SUFFIXES:
        if "extrafanart" in parents:
            return OutputKind.EXTRAFANART
        if ".actors" in parents:
            return OutputKind.ACTOR_IMAGE
        if stem.endswith("poster") or stem == "folder":
            return OutputKind.POSTER
        if stem.endswith(_FANART_STEMS):
            return OutputKind.FANART
        if stem.endswith(_THUMB_STEMS):
            return OutputKind.THUMB
        return OutputKind.OTHER
    if suffix in _VIDEO_SUFFIXES:
        return OutputKind.TRAILER if stem.endswith("trailer") else OutputKind.VIDEO
    return OutputKind.OTHER


# --- 路径 ---


def normalize_path(path: Path | str) -> str:
    """规范化的绝对路径 (保留磁盘上的写法): 去扩展长度前缀、绝对化、折叠 ``..``; 不解析符号链接、不访问磁盘."""
    return os.path.normpath(os.path.abspath(strip_extended_prefix(os.fspath(path))))  # noqa: PTH100


def output_key(path: Path | str) -> str:
    """比较键: ``normalize_path`` 之后再 NFC 与 ``normcase`` (Windows 上大小写与分隔符统一)."""
    return path_key(normalize_path(path))


def in_reserved_dir(path: Path | str) -> bool:
    """路径带回收目录 / 测试模式存放处的目录名."""
    return any(part in RESERVED_DIRNAMES for part in Path(normalize_path(path)).parts)


# --- 归属上下文 ---


def fields_digest(fields: Mapping[str, str]) -> str:
    """逐项排序后的哈希 (字段名 + 该字段的哈希)."""
    text = json.dumps(sorted(fields.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:24]


@dataclass(frozen=True)
class OutputBasis:
    """一份 NFO 写出时的依据 (值摘要、各字段哈希、来源摘要、设置指纹); 由 ``lineage/basis.py`` 算, 随写盘记进清单的 ``basis_*`` 列.

    ``fields`` 是 NFO 用到的各 Metadata 字段在写出时的哈希 (``media/nfo.py::NFO_BASIS_FIELDS``); 过期检查据此说出「哪几个字段变了」.
    ``partial`` 为真表示这是就地补丁 (评分 / 分类改名 / 标记) 继承来的, 补丁没碰到的字段沿用原依据."""

    judgment_id: int | None
    values_digest: str
    fields: Mapping[str, str]
    sources_digest: str | None
    settings: str
    partial: bool = False


@dataclass(frozen=True)
class OutputOwner:
    metadata_id: int | None = None
    media_file_id: int | None = None
    number: str | None = None
    library_id: int | None = None
    basis: OutputBasis | None = None
    """接下来写出的 NFO 的依据 (整理写 NFO 时由调用点算好放进来); 其它种类的行不用."""
    basis_patch: Mapping[str, tuple[str | tuple[str, ...] | None, str]] | None = None
    """就地补丁写的 NFO: 补丁写到的字段 -> (改前哈希, 改后哈希). 没有 ``basis`` 时, 写入的 NFO 行继承同路径上一条当前行的依据, 标 partial;
    只有上一行该字段的哈希等于改前哈希时才更新为改后哈希, 否则保留旧哈希 (补丁前就过期的字段补丁后仍报过期); 改前哈希为 ``None`` 表示整段重写, 无条件更新; 几种改前取值认不出是哪一种时给一组, 对上任一个即可."""


_owner: ContextVar[OutputOwner | None] = ContextVar("output_owner", default=None)


@contextmanager
def output_owner(
    *,
    metadata_id: int | None = None,
    media_file_id: int | None = None,
    number: str | None = None,
    library_id: int | None = None,
    basis: OutputBasis | None = None,
    basis_patch: Mapping[str, tuple[str | tuple[str, ...] | None, str]] | None = None,
) -> Generator[None]:
    """进入时声明「接下来的写盘属于哪部片」; 没给的字段沿用外层的值. 异步代码里在 ``with`` 内 ``await`` / ``to_thread`` 照常带过去."""
    outer = _owner.get()
    merged = OutputOwner(
        metadata_id=metadata_id if metadata_id is not None else (outer.metadata_id if outer else None),
        media_file_id=media_file_id if media_file_id is not None else (outer.media_file_id if outer else None),
        number=number if number is not None else (outer.number if outer else None),
        library_id=library_id if library_id is not None else (outer.library_id if outer else None),
        basis=basis if basis is not None else (outer.basis if outer else None),
        basis_patch=basis_patch if basis_patch is not None else (outer.basis_patch if outer else None),
    )
    token = _owner.set(merged)
    try:
        yield
    finally:
        _owner.reset(token)


def current_owner() -> OutputOwner:
    return _owner.get() or OutputOwner()


def owner_of_media(media: Any, *, number: str | None = None) -> OutputOwner:
    """``MediaFile`` 行 (有 ``id`` / ``metadata_id`` / ``library_id`` / ``number``) 对应的归属."""
    return OutputOwner(
        metadata_id=getattr(media, "metadata_id", None),
        media_file_id=getattr(media, "id", None),
        number=number if number is not None else getattr(media, "number", None),
        library_id=getattr(media, "library_id", None),
    )


def media_arg(position: int = 1, name: str = "media") -> Callable[..., OutputOwner]:
    """``owned_by`` 的取归属办法: 被装饰函数的第 ``position`` 个位置实参 (或关键字 ``name``) 是 ``MediaFile``."""

    def pick(*args: Any, **kwargs: Any) -> OutputOwner:
        return owner_of_media(args[position] if len(args) > position else kwargs[name])

    return pick


def owned_by[**P, R](
    owner_of: Callable[..., OutputOwner],
) -> Callable[[Callable[P, Awaitable[R]]], Callable[P, Awaitable[R]]]:
    """异步函数的装饰器: 调用时按实参算出归属 (``owner_of`` 收到与被装饰函数相同的实参), 在其中的写盘都记到这部片名下.

    归属**整体替换**外层的 (不合并): 未绑定元数据的文件 ``metadata_id`` 为空, 不能继承外层别的片的 id 与番号.
    ``owner_of`` 出错时回退为无归属 (记清单不能让业务失败).
    """

    def decorate(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                owner = owner_of(*args, **kwargs)
            except Exception as exc:
                logger.warning("output owner lookup failed, recording without owner", error=str(exc))
                owner = OutputOwner()
            token = _owner.set(owner)
            try:
                return await func(*args, **kwargs)
            finally:
                _owner.reset(token)

        return wrapper

    return decorate


# --- 指纹 ---


@dataclass
class Print:
    entry: str
    """``file`` / ``link`` / ``dir``."""
    size: int | None = None
    mtime_ns: int | None = None
    sha256: str | None = None
    link_target: str | None = None
    content: bytes | None = None
    """zstd 压缩的原文 (只有小文本种类才有)."""


def take_print(path: Path, kind: OutputKind | str) -> Print | None:
    """路径当前的指纹, 不跟随符号链接; 不存在返回 None. 小文本种类顺带读出原文."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        try:
            return Print(entry="link", link_target=str(link_target(path)))
        except OSError:
            return Print(entry="link")
    if stat.S_ISDIR(st.st_mode):
        return Print(entry="dir")
    result = Print(entry="file", size=st.st_size, mtime_ns=st.st_mtime_ns)
    try:
        if kind in TEXT_KINDS and st.st_size <= CONTENT_LIMIT_BYTES:
            data = path.read_bytes()
            result.sha256 = hashlib.sha256(data).hexdigest()
            result.content = zstd.compress(data)
            result.size = len(data)
        elif st.st_size <= HASH_LIMIT_BYTES:
            result.sha256 = file_sha256(path)
    except OSError:
        pass  # 读不了就只留大小与修改时间
    return result


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


# --- 存储 ---

_COLUMNS = (
    "at",
    "path",
    "path_key",
    "library_id",
    "library_root",
    "root_key",
    "kind",
    "action",
    "from_path",
    "to_path",
    "metadata_id",
    "media_file_id",
    "number",
    "task_id",
    "code_version",
    "test_mode",
    "journal_seq",
    "entry",
    "size",
    "mtime_ns",
    "sha256",
    "link_target",
    "content",
    "note",
    *BASIS_COLUMNS,
)

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {OUTPUTS} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    library_id INTEGER,
    library_root TEXT,
    root_key TEXT,
    kind TEXT NOT NULL,
    action TEXT NOT NULL,
    from_path TEXT,
    to_path TEXT,
    metadata_id INTEGER,
    media_file_id INTEGER,
    number TEXT,
    task_id INTEGER,
    code_version TEXT NOT NULL,
    test_mode INTEGER NOT NULL DEFAULT 0,
    journal_seq INTEGER,
    entry TEXT,
    size INTEGER,
    mtime_ns INTEGER,
    sha256 TEXT,
    link_target TEXT,
    content BLOB,
    note TEXT,
    superseded_by INTEGER,
    superseded_at TEXT,
    basis_judgment_id INTEGER,
    basis_values_digest TEXT,
    basis_fields TEXT,
    basis_sources_digest TEXT,
    basis_settings TEXT,
    basis_partial INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_{OUTPUTS}_current ON {OUTPUTS}(path_key) WHERE superseded_by IS NULL;
CREATE INDEX IF NOT EXISTS ix_{OUTPUTS}_path ON {OUTPUTS}(path_key);
CREATE INDEX IF NOT EXISTS ix_{OUTPUTS}_metadata ON {OUTPUTS}(metadata_id);
CREATE INDEX IF NOT EXISTS ix_{OUTPUTS}_media_file ON {OUTPUTS}(media_file_id);
CREATE INDEX IF NOT EXISTS ix_{OUTPUTS}_library ON {OUTPUTS}(library_id);
CREATE INDEX IF NOT EXISTS ix_{OUTPUTS}_task ON {OUTPUTS}(task_id);
CREATE TABLE IF NOT EXISTS {OUTPUT_CHECKS} (
    output_id INTEGER PRIMARY KEY,
    checked_at TEXT NOT NULL,
    task_id INTEGER,
    status TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_{OUTPUT_CHECKS}_status ON {OUTPUT_CHECKS}(status);
CREATE TABLE IF NOT EXISTS {OUTPUT_STALENESS} (
    output_id INTEGER PRIMARY KEY,
    checked_at TEXT NOT NULL,
    task_id INTEGER,
    status TEXT NOT NULL,
    changed_fields TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_{OUTPUT_STALENESS}_status ON {OUTPUT_STALENESS}(status);
"""

_ROW_SELECT = (
    "o.id, o.at, o.path, o.library_id, o.library_root, o.kind, o.action, o.from_path, o.to_path, o.metadata_id, "
    "o.media_file_id, o.number, o.task_id, o.code_version, o.test_mode, o.journal_seq, o.entry, o.size, o.mtime_ns, "
    "o.sha256, o.link_target, (o.content IS NOT NULL) AS has_content, o.note, o.superseded_by, o.superseded_at, "
    "c.status AS check_status, c.checked_at AS checked_at, c.task_id AS check_task_id, c.detail AS check_detail, "
    "s.status AS stale_status, s.changed_fields AS stale_fields, s.checked_at AS stale_checked_at, (o.basis_values_digest IS NOT NULL) AS has_basis"
)
# (fork) 列表的排序字段 (``OutputSortField`` 的值; 不能在此导入它, db.models 会循环) -> SQL 列 (白名单; 请求值不进 SQL).
_SORT_COLUMNS = {
    "path": "o.path",
    "kind": "o.kind",
    "check_status": "c.status",
    "check_detail": "c.detail",
}
# (fork) 过期明细表的排序字段 (``OutputStaleSortField`` 的值) -> SQL 子句模板 (``{d}`` 为方向; 白名单, 请求值不进 SQL); 「变了的字段」先按个数再按 JSON 文本排.
_STALE_SORT_COLUMNS = {
    "number": "o.number IS NULL, o.number {d}",
    "fields": "json_array_length(s.changed_fields) {d}, s.changed_fields {d}",  # 先按个数, 再按字段键文本
    "path": "o.path IS NULL, o.path {d}",
}
_ROW_FROM = (
    f"FROM {OUTPUTS} o LEFT JOIN {OUTPUT_CHECKS} c ON c.output_id = o.id "
    f"LEFT JOIN {OUTPUT_STALENESS} s ON s.output_id = o.id"
)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass
class OutputQuery:
    metadata_id: int | None = None
    metadata_ids: Sequence[int] = ()
    """(fork) 只要这些片的; 空 = 不按它筛."""
    media_file_id: int | None = None
    library_id: int | None = None
    library_root_key: str | None = None
    """与 ``library_id`` 一起给: 没记到库 id 的行按库根比对."""
    kind: str | None = None
    check_status: str | None = None
    """``problem`` 表示核对过且不是一致; 其余值按状态精确匹配; ``unchecked`` 表示还没核对过."""
    present_only: bool = False
    include_history: bool = False
    task_id: int | None = None
    stale_status: str | None = None
    """过期检查的状态 (``current`` / ``stale_values`` / ...); ``unchecked`` 表示还没做过过期检查."""


class OutputsStore:
    """路径为 None 的清单永不启用, 用作未配置时的占位 (进程内的默认值, 单元测试里什么也不写)."""

    def __init__(self, path: Path | None, *, busy_timeout_s: float | None = None) -> None:
        self._path = path
        self._busy_timeout_s = busy_timeout_s
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._backoff = OpenBackoff(OUTPUTS_DB_NAME)
        self._closed = False
        self._new_failures = 0
        self._logged_failures = 0
        self._base_failures = self._count_unrecorded_lines()
        self.task_id_source: Callable[[], int | None] = lambda: None
        """当前任务 id 的来源, 由启动流程注入 (本模块不依赖 observability)."""
        self.version_source: Callable[[], str] = code_version
        self.number_source: Callable[[int], str | None] = lambda _metadata_id: None
        """(fork) 影片 id -> 番号, 由启动流程注入 (本模块不依赖主库): 扫描登记的文件自己没有番号."""
        self.libraries: dict[str, int] = {}
        """库根比较键 → 库 id: 调用点没声明归属库时按库根补 (启动与每次列库后刷新)."""
        self._library_roots: dict[str, str] = {}
        """库根比较键 → 库根的显示写法."""
        self._clock: Callable[[], float] = time.monotonic
        self._write_blocked_until = 0.0

    # --- 基本属性 ---

    @property
    def enabled(self) -> bool:
        return self._path is not None and not self._closed

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def unrecorded_path(self) -> Path | None:
        return self._path.with_name(UNRECORDED_NAME) if self._path is not None else None

    def register_libraries(self, roots: Mapping[str, int] | Sequence[tuple[Path | str, int]]) -> None:
        pairs = list(roots.items() if isinstance(roots, Mapping) else roots)
        self.libraries = {output_key(root): library_id for root, library_id in pairs}
        self._library_roots = {output_key(root): normalize_path(root) for root, _ in pairs}

    def locate(self, path: Path | str) -> tuple[str, int] | None:
        """路径所在的已登记库 (库根显示写法, 库 id); 不在任何已登记库根之下返回 None (多个嵌套时取最深的)."""
        key = output_key(path)
        best: str | None = None
        for root_key in self.libraries:
            prefix = root_key.rstrip(os.sep) + os.sep
            if key.startswith(prefix) and (best is None or len(root_key) > len(best)):
                best = root_key
        if best is None:
            return None
        return self._library_roots.get(best, best), self.libraries[best]

    # --- 没记进清单 ---

    # --- (fork) 番号 ---

    def film_number(self, metadata_id: int) -> str | None:
        """影片的番号; 主库读不了时为 None (缺番号不能挡记清单)."""
        try:
            return self.number_source(metadata_id)
        except Exception:
            logger.warning("outputs film number lookup failed", metadata_id=metadata_id, exc_info=True)
            return None

    def fill_missing_numbers(self, main_db: Path) -> int:
        """(同步) 记了影片、番号却为空的行补上影片的番号; 返回补了几行. 清单文件还没建时什么也不做.

        主库只开一个连接、一次查全 (影片已删的查不到, 不逐部重查); 按 ``NUMBER_FILL_BATCH`` 部一批写, 批与批之间放开锁,
        后台补的时候不挡写盘记录."""
        missing = "number IS NULL AND metadata_id IS NOT NULL"
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return 0
            ids = [int(r[0]) for r in conn.execute(f"SELECT DISTINCT metadata_id FROM {OUTPUTS} WHERE {missing}")]
        if not ids:
            return 0
        with contextlib.closing(sqlite3.connect(sqlite_uri(main_db, "ro"), uri=True)) as source:
            found = source.execute(
                "SELECT number, id FROM metadata WHERE id IN (SELECT value FROM json_each(?)) AND number != ''",
                (json.dumps(ids),),
            ).fetchall()
        filled = 0
        for start in range(0, len(found), NUMBER_FILL_BATCH):
            with self._lock:
                conn = self._connect(create=False)
                assert conn is not None
                self._begin_write(conn)
                try:
                    cursor = conn.executemany(
                        f"UPDATE {OUTPUTS} SET number = ? WHERE {missing} AND metadata_id = ?",
                        found[start : start + NUMBER_FILL_BATCH],
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                filled += cursor.rowcount
        return filled

    def _count_unrecorded_lines(self) -> int:
        path = self.unrecorded_path
        if path is None:
            return 0
        try:
            with path.open("rb") as handle:
                return sum(1 for line in handle if line.strip())
        except OSError:
            return 0

    @property
    def unrecorded(self) -> int:
        """没记进清单的写盘动作累计次数 (含以前运行留下的备忘行)."""
        return self._base_failures + self._new_failures

    def noted_content(self, path: Path | str, sha256: str) -> bool:
        """(fork, Q554) 备忘行里有没有「这个路径写过这份内容, 但没记进清单」."""
        memo = self.unrecorded_path
        if memo is None:
            return False
        key = output_key(path)
        try:
            with memo.open(encoding="utf-8", errors="replace") as handle:
                lines = [line for line in handle if sha256 in line]
        except OSError:
            return False
        for line in lines:
            with contextlib.suppress(ValueError, TypeError, KeyError):
                row = json.loads(line)
                if row["sha256"] == sha256 and output_key(row["path"]) == key:
                    return True
        return False

    def note_failure(self, path: Path | str, action: str, exc: BaseException, *, sha256: str | None = None) -> None:
        """记一次「没记进清单」: ERROR 日志 (前 10 次逐条, 之后每 100 次一条, 免得一批写盘刷屏)、计数加一、追加备忘行."""
        if isinstance(exc, DatabaseTooNew):
            task_issues.fail(f"成果清单没记下: {exc}")  # (fork)
        with self._lock:
            self._new_failures += 1
            n = self._new_failures
            unrecorded = self._base_failures + n
            memo = self.unrecorded_path
            if memo is not None:
                row = {"at": _now(), "path": str(path), "action": action, "error": str(exc)}
                if sha256 is not None:  # (fork, Q554) 重启后还认得出是自己写的
                    row["sha256"] = sha256
                line = json.dumps(row, ensure_ascii=False)
                # 备忘行在锁内追加: 多线程同时失败时行不交错, 行数与计数一致.
                with contextlib.suppress(OSError), memo.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        if n <= 10 or n % 100 == 0:
            logger.error(
                "outputs manifest record failed",
                path=str(path),
                action=action,
                error=str(exc),
                unrecorded=unrecorded,
                exc_info=exc,
            )

    # --- 连接 ---

    def _busy_timeout(self) -> float:
        """(fork, Q576) 构造时给了就用给的, 否则现读设置."""
        if self._busy_timeout_s is not None:
            return self._busy_timeout_s
        return live("nfo.outputs_busy_timeout_seconds", BUSY_TIMEOUT_S)

    def _connect(self, *, create: bool) -> sqlite3.Connection | None:
        """已有连接直接返回; 文件不存在且 ``create`` 为假时返回 None (只读调用不建文件)."""
        if self._path is None:
            if create:
                raise DatabaseUnavailable(f"{OUTPUTS_DB_NAME} 未启用")
            return None
        if self._closed:
            raise DatabaseUnavailable(f"{OUTPUTS_DB_NAME} 已关闭")
        if self._conn is not None:
            return self._conn
        if not create and not (self._path.is_file() and self._path.stat().st_size > 0):
            return None
        self._backoff.check()
        try:
            self._conn = self._open()
        except Exception as exc:
            raise self._backoff.fail(exc) from exc
        return self._conn

    def _open(self) -> sqlite3.Connection:
        assert self._path is not None
        exists = precheck(self._path, OUTPUTS_DB_NAME)
        if not exists:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            sqlite_uri(self._path, "rw" if exists else "rwc"),
            uri=True,
            timeout=self._busy_timeout(),
            check_same_thread=False,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version == 0 and exists:
                unknown = {
                    str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                } - _KNOWN_TABLES
                if unknown:
                    raise DatabaseUnavailable(
                        f"{OUTPUTS_DB_NAME} 的表结构版本是 0 却有不认识的表 {sorted(unknown)}: 不是本程序建的库, 拒绝打开"
                    )
            if version > SCHEMA_VERSION:
                raise too_new(OUTPUTS_DB_NAME, version, SCHEMA_VERSION)
            if exists:
                backup_if_outdated(self._path, SCHEMA_VERSION)  # (fork) 做不成就不升级
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA busy_timeout={int(self._busy_timeout() * 1000)}")
            conn.executescript(_SCHEMA)
            if exists and version < 2:
                _upgrade_to_v2(conn)
            if version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except BaseException:
            conn.close()
            raise
        return conn

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # --- 写 ---

    def writable(self) -> bool:
        """(fork) 现在记得进清单吗: 启用着、打得开、开得了写事务."""
        if not self.enabled:
            return False
        try:
            with self._lock:
                if self._clock() < self._write_blocked_until:
                    return False
                conn = self._connect(create=True)
                assert conn is not None
                self._begin_write(conn)
                conn.execute("ROLLBACK")
        except Exception as exc:
            logger.warning("outputs manifest not writable", error=str(exc))
            return False
        return True

    def append(self, rows: Sequence[Mapping[str, Any]]) -> list[int]:
        """一批行在一个事务里追加; 每行取代同路径的旧当前行. 写不进去抛异常 (调用方 ``record_*`` 负责吞掉并计数)."""
        if not rows:
            return []
        with self._lock:
            if self._clock() < self._write_blocked_until:
                raise DatabaseUnavailable(f"{OUTPUTS_DB_NAME} 刚被占用, 暂不写入")
            conn = self._connect(create=True)
            assert conn is not None
            ids: list[int] = []
            self._begin_write(conn)
            try:
                for row in rows:
                    stamp = row["at"]
                    # 先把旧当前行标成「被取代 (待填)」让出唯一索引, 插入新行后再填上新行 id.
                    conn.execute(
                        f"UPDATE {OUTPUTS} SET superseded_at = ?, superseded_by = -1 "
                        "WHERE path_key = ? AND superseded_by IS NULL",
                        (stamp, row["path_key"]),
                    )
                    cur = conn.execute(
                        f"INSERT INTO {OUTPUTS} ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' * len(_COLUMNS))})",
                        [row.get(c) for c in _COLUMNS],
                    )
                    new_id = int(cur.lastrowid or 0)
                    conn.execute(
                        f"UPDATE {OUTPUTS} SET superseded_by = ? WHERE path_key = ? AND superseded_by = -1",
                        (new_id, row["path_key"]),
                    )
                    ids.append(new_id)
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            return ids

    def _begin_write(self, conn: sqlite3.Connection) -> None:
        """开写事务; 被外部进程锁住 (等满超时) 时记下时间, ``WRITE_BACKOFF_S`` 秒内的写入直接放弃, 不再每次白等."""
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                self._write_blocked_until = self._clock() + WRITE_BACKOFF_S
            raise

    def current_row(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return None
            row = conn.execute(
                f"SELECT * FROM {OUTPUTS} WHERE path_key = ? AND superseded_by IS NULL", (key,)
            ).fetchone()
            return dict(row) if row is not None else None

    def rows_with_sha(self, key: str, sha256: str) -> list[dict[str, Any]]:
        """这个路径键上内容哈希相同的全部行 (含已被取代的), 新的在前; ``is_recorded_file`` 追来源用."""
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return []
            rows = conn.execute(
                f"SELECT * FROM {OUTPUTS} WHERE path_key = ? AND sha256 = ? ORDER BY id DESC", (key, sha256)
            ).fetchall()
            return [dict(r) for r in rows]

    def current_under(self, key: str) -> list[dict[str, Any]]:
        """路径键在 ``key`` 之下 (不含自己) 的当前行, 含原文; 目录被挪走 / 删除时用."""
        prefix = key.rstrip(os.sep) + os.sep
        pattern = _like_escape(prefix) + "%"
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return []
            rows = conn.execute(
                f"SELECT * FROM {OUTPUTS} WHERE path_key LIKE ? ESCAPE '\\' AND superseded_by IS NULL ORDER BY id",
                (pattern,),
            ).fetchall()
            # SQLite 的 LIKE 对 ASCII 不分大小写; Linux 上 /lib/Film 与 /lib/film 是两个目录, 查出后按前缀精确再筛一遍.
            return [dict(r) for r in rows if str(r["path_key"]).startswith(prefix)]

    def history_of(self, key: str) -> list[dict[str, Any]]:
        """某路径的全部历史行 (含当前行, 含原文), 从新到旧."""
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return []
            rows = conn.execute(f"SELECT * FROM {OUTPUTS} WHERE path_key = ? ORDER BY id DESC", (key,)).fetchall()
            return [dict(r) for r in rows]

    def save_check(self, rows: Sequence[tuple[int, str, int | None, str, str | None]]) -> None:
        """核对结果 (output_id, 时间, 任务号, 状态, 说明) 逐条覆盖; 一批一个事务."""
        if not rows:
            return
        with self._lock:
            conn = self._connect(create=True)
            assert conn is not None
            self._begin_write(conn)
            try:
                conn.executemany(
                    f"INSERT INTO {OUTPUT_CHECKS} (output_id, checked_at, task_id, status, detail) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(output_id) DO UPDATE SET checked_at = excluded.checked_at, task_id = excluded.task_id, "
                    "status = excluded.status, detail = excluded.detail",
                    list(rows),
                )
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def save_staleness(self, rows: Sequence[tuple[int, str, int | None, str, str | None, str | None]]) -> None:
        """过期检查结果 (output_id, 时间, 任务号, 状态, 变了的字段 (JSON), 说明) 逐条覆盖; 一批一个事务."""
        if not rows:
            return
        with self._lock:
            conn = self._connect(create=True)
            assert conn is not None
            self._begin_write(conn)
            try:
                conn.executemany(
                    f"INSERT INTO {OUTPUT_STALENESS} (output_id, checked_at, task_id, status, changed_fields, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(output_id) DO UPDATE SET checked_at = excluded.checked_at, "
                    "task_id = excluded.task_id, status = excluded.status, changed_fields = excluded.changed_fields, "
                    "detail = excluded.detail",
                    list(rows),
                )
                conn.execute("COMMIT")
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise

    def list_stale(
        self,
        query: OutputQuery,
        *,
        status: str | None,
        offset: int = 0,
        limit: int = 100,
        sort: OutputStaleSortField | None = None,  # (fork)
        order: SortOrder | None = None,  # (fork)
    ) -> tuple[list[dict[str, Any]], int]:
        """过期检查的逐条结果 (一页, 总数): 当前行里做过过期检查的 NFO; ``status`` 可为具体状态或 ``needs_rewrite`` (stale_values / stale_settings)."""
        where, params = self._where(query)
        glue = " AND " if where else " WHERE "
        if status == "needs_rewrite":
            extra = f"{glue}s.status IN ('stale_values', 'stale_settings')"
        elif status == "unchecked":
            extra = f"{glue}s.status IS NULL"
        elif status is not None:
            extra = f"{glue}s.status = ?"
            params = [*params, status]
        else:
            extra = f"{glue}s.status IS NOT NULL"
        order_by = "o.id"
        if sort is not None:  # (fork) 白名单取列; 空值最后, 同键仍按 id 升序, 翻页才稳定
            direction = "DESC" if order == "desc" else "ASC"
            order_by = f"{_STALE_SORT_COLUMNS[sort].format(d=direction)}, o.id"
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return [], 0
            total = int(conn.execute(f"SELECT COUNT(*) {_ROW_FROM}{where}{extra}", params).fetchone()[0])
            rows = conn.execute(
                "SELECT o.id, o.path, o.library_id, o.metadata_id, o.number, s.status, s.changed_fields, s.detail, s.checked_at "
                f"{_ROW_FROM}{where}{extra} ORDER BY {order_by} LIMIT ? OFFSET ?",
                [*params, max(1, limit), max(0, offset)],
            ).fetchall()
            return [dict(r) for r in rows], total

    def stale_candidates(self, query: OutputQuery, *, after_id: int, limit: int) -> list[dict[str, Any]]:
        """按 id 升序取待做过期检查的行: 当前行、种类是 NFO、动作是写入 / 挪进来 (不含原文; 带 ``basis_*`` 列)."""
        where, params = self._where(
            OutputQuery(
                metadata_id=query.metadata_id,
                metadata_ids=query.metadata_ids,
                library_id=query.library_id,
                library_root_key=query.library_root_key,
                kind=OutputKind.NFO.value,
                present_only=True,
            )
        )
        glue = " AND " if where else " WHERE "
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return []
            rows = conn.execute(
                f"SELECT o.id, o.path, o.library_id, o.metadata_id, o.number, o.basis_judgment_id, o.basis_values_digest, "
                f"o.basis_fields, o.basis_sources_digest, o.basis_settings, o.basis_partial {_ROW_FROM}{where}{glue}"
                "o.id > ? ORDER BY o.id LIMIT ?",
                [*params, after_id, limit],
            ).fetchall()
            return [dict(r) for r in rows]

    # --- 读 ---

    @staticmethod
    def _where(query: OutputQuery) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not query.include_history:
            clauses.append("o.superseded_by IS NULL")
        if query.present_only:
            clauses.append("o.action IN ('create', 'replace', 'move_in')")
        if query.metadata_id is not None:
            clauses.append("o.metadata_id = ?")
            params.append(query.metadata_id)
        if query.metadata_ids:  # 走 JSON 参数: 一次几千部也只占一个绑定变量
            clauses.append("o.metadata_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(sorted(set(query.metadata_ids))))
        if query.media_file_id is not None:
            clauses.append("o.media_file_id = ?")
            params.append(query.media_file_id)
        if query.library_id is not None:
            if query.library_root_key is not None:
                clauses.append("(o.library_id = ? OR (o.library_id IS NULL AND o.root_key = ?))")
                params.extend([query.library_id, query.library_root_key])
            else:
                clauses.append("o.library_id = ?")
                params.append(query.library_id)
        if query.kind is not None:
            clauses.append("o.kind = ?")
            params.append(query.kind)
        if query.task_id is not None:
            clauses.append("o.task_id = ?")
            params.append(query.task_id)
        if query.stale_status == "unchecked":
            clauses.append("s.status IS NULL")
        elif query.stale_status is not None:
            clauses.append("s.status = ?")
            params.append(query.stale_status)
        if query.check_status == "problem":
            clauses.append("c.status IS NOT NULL AND c.status <> 'ok'")
        elif query.check_status == "unchecked":
            clauses.append("c.status IS NULL")
        elif query.check_status is not None:
            clauses.append("c.status = ?")
            params.append(query.check_status)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def films_with_nfo(self, metadata_ids: Sequence[int]) -> list[int]:
        """(fork) ``metadata_ids`` 里现有 NFO 整理记录的影片 id."""
        where, params = self._where(
            OutputQuery(metadata_ids=metadata_ids, kind=OutputKind.NFO.value, present_only=True)
        )
        with self._lock:
            conn = self._connect(create=False)
            if conn is None or not metadata_ids:
                return []
            rows = conn.execute(f"SELECT DISTINCT o.metadata_id {_ROW_FROM}{where}", params).fetchall()
            return sorted(int(r[0]) for r in rows)

    def list_rows(
        self,
        query: OutputQuery,
        *,
        offset: int = 0,
        limit: int = 100,
        sort: OutputSortField | None = None,  # (fork)
        order: SortOrder | None = None,  # (fork)
    ) -> tuple[list[dict[str, Any]], int]:
        """(一页行, 符合条件的总数); 清单文件还没建时为空. 行不含原文 (``has_content`` 标明有没有).

        默认按 id 从新到旧; ``sort`` 给定时按所选字段 (空值最后), 同键仍按 id 从新到旧, 翻页才稳定.
        """
        where, params = self._where(query)
        order_by = "o.id DESC"
        if sort is not None:
            column = _SORT_COLUMNS[sort]
            direction = "DESC" if order == "desc" else "ASC"
            order_by = f"{column} IS NULL, {column} {direction}, o.id DESC"
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return [], 0
            total = int(conn.execute(f"SELECT COUNT(*) {_ROW_FROM}{where}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT {_ROW_SELECT} {_ROW_FROM}{where} ORDER BY {order_by} LIMIT ? OFFSET ?",
                [*params, max(1, limit), max(0, offset)],
            ).fetchall()
            return [dict(r) for r in rows], total

    def checkable(self, query: OutputQuery, *, after_id: int, limit: int) -> list[dict[str, Any]]:
        """按 id 升序取待核对的当前行 (只含「应有东西」的动作), 含原文."""
        where, params = self._where(
            OutputQuery(
                metadata_id=query.metadata_id,
                media_file_id=query.media_file_id,
                library_id=query.library_id,
                library_root_key=query.library_root_key,
                kind=query.kind,
                present_only=True,
            )
        )
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return []
            glue = " AND " if where else " WHERE "
            rows = conn.execute(
                f"SELECT o.*, c.status AS check_status {_ROW_FROM}{where}{glue}o.id > ? ORDER BY o.id LIMIT ?",
                [*params, after_id, limit],
            ).fetchall()
            return [dict(r) for r in rows]

    def content_of(self, output_id: int) -> bytes | None:
        """某行存的原文 (已解压); 没存返回 None."""
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return None
            row = conn.execute(f"SELECT content FROM {OUTPUTS} WHERE id = ?", (output_id,)).fetchone()
        if row is None or row["content"] is None:
            return None
        return zstd.decompress(bytes(row["content"]))

    def summary(self) -> dict[str, Any]:
        """总条数 (当前行 / 全部行)、当前行按动作 / 库 / 种类的计数、最近写入时间、核对状态计数."""
        out: dict[str, Any] = {
            "enabled": self._path is not None,
            "current": 0,
            "total": 0,
            "present": 0,
            "by_action": {},
            "by_library": [],
            "by_kind": {},
            "last_at": None,
            "check_counts": {},
            "stale_counts": {},
            "stale_last_at": None,
        }
        with self._lock:
            conn = self._connect(create=False)
            if conn is None:
                return out
            out["total"] = int(conn.execute(f"SELECT COUNT(*) FROM {OUTPUTS}").fetchone()[0])
            out["current"] = int(
                conn.execute(f"SELECT COUNT(*) FROM {OUTPUTS} WHERE superseded_by IS NULL").fetchone()[0]
            )
            out["by_action"] = {
                r[0]: r[1]
                for r in conn.execute(
                    f"SELECT action, COUNT(*) FROM {OUTPUTS} WHERE superseded_by IS NULL GROUP BY action"
                )
            }
            out["present"] = sum(out["by_action"].get(a.value, 0) for a in PRESENT_ACTIONS)
            out["by_kind"] = {
                r[0]: r[1]
                for r in conn.execute(
                    f"SELECT kind, COUNT(*) FROM {OUTPUTS} WHERE superseded_by IS NULL AND action IN ('create', 'replace', 'move_in') GROUP BY kind"
                )
            }
            out["by_library"] = [
                {"library_id": r[0], "library_root": r[1], "count": r[2]}
                for r in conn.execute(
                    f"SELECT library_id, library_root, COUNT(*) FROM {OUTPUTS} "
                    "WHERE superseded_by IS NULL AND action IN ('create', 'replace', 'move_in') "
                    "GROUP BY library_id, library_root ORDER BY COUNT(*) DESC"
                )
            ]
            last = conn.execute(f"SELECT MAX(at) FROM {OUTPUTS}").fetchone()[0]
            out["last_at"] = last
            out["check_counts"] = {
                r[0]: r[1]
                for r in conn.execute(
                    f"SELECT c.status, COUNT(*) FROM {OUTPUT_CHECKS} c JOIN {OUTPUTS} o ON o.id = c.output_id "
                    "WHERE o.superseded_by IS NULL GROUP BY c.status"
                )
            }
            out["stale_counts"] = {
                r[0]: r[1]
                for r in conn.execute(
                    f"SELECT s.status, COUNT(*) FROM {OUTPUT_STALENESS} s JOIN {OUTPUTS} o ON o.id = s.output_id "
                    "WHERE o.superseded_by IS NULL AND o.kind = 'nfo' GROUP BY s.status"
                )
            }
            out["stale_last_at"] = conn.execute(
                f"SELECT MAX(s.checked_at) FROM {OUTPUT_STALENESS} s JOIN {OUTPUTS} o ON o.id = s.output_id "
                "WHERE o.superseded_by IS NULL"
            ).fetchone()[0]
        return out


def _upgrade_to_v2(conn: sqlite3.Connection) -> None:
    """v1 -> v2: 补 ``basis_*`` 列 (可重复执行; 已有行的依据一律为空, 过期检查记 ``no_basis``)."""
    have = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({OUTPUTS})")}
    for column in BASIS_COLUMNS:
        if column not in have:
            try:
                conn.execute(f"ALTER TABLE {OUTPUTS} ADD COLUMN {column} {_BASIS_COLUMN_TYPES[column]}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():  # 只有另一个连接刚补上才可忽略
                    raise
    have = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({OUTPUTS})")}
    missing = [c for c in BASIS_COLUMNS if c not in have]
    if missing:  # 升级没补全就不能把 user_version 改成 2 (抛错由调用方关连接并向外传)
        raise sqlite3.OperationalError(f"outputs 表升级 v2 后仍缺列: {missing}")


def film_number_reader(db_path: Path) -> Callable[[int], str | None]:
    """(fork) 从主库按影片 id 读番号 (只读、同步; 写盘记录可能在工作线程里, 不走异步仓储)."""

    def read(metadata_id: int) -> str | None:
        with contextlib.closing(sqlite3.connect(sqlite_uri(db_path, "ro"), uri=True)) as conn:
            row = conn.execute("SELECT number FROM metadata WHERE id = ?", (metadata_id,)).fetchone()
        return str(row[0]) if row and row[0] else None

    return read


_current = OutputsStore(None)


async def refresh_library_registry(repo: Repository) -> None:
    """增 / 删 / 改媒体库后重读库列表, 刷新清单的库登记 (按库根补库 id); 失败只记日志, 不影响库操作."""
    store = _current
    if not store.enabled:
        return
    try:
        with failures.watch("library_registry", "成果清单的库登记刷新不了"):
            libraries = await repo.list_libraries()
            store.register_libraries([(root, lib.id) for lib in libraries if lib.id is not None for root in lib.roots])
    except Exception as exc:
        logger.warning("outputs library registry refresh failed", error=str(exc))


def get_outputs() -> OutputsStore:
    return _current


def set_outputs(store: OutputsStore) -> OutputsStore:
    """换上新的当前清单, 返回旧的 (测试用它还原)."""
    global _current
    previous = _current
    _current = store
    return previous


_TRACE_LEVELS = 64
"""追来源最多往回追的层数 (有 visited 去重, 正常远用不到; 只防清单里有环或异常长的链)."""


def is_recorded_file(path: Path | str, sha256: str) -> bool:
    """成果清单里这个路径的当前行是不是内容哈希相同的一个文件, 且这份内容是 Amane 写出来的: 即「磁盘上现在的这份是 Amane 写的」.
    只有当前行是 ``create`` / ``replace`` 才算; ``move_in`` (含从 ``.bak`` 还原回来的用户原文) 要顺着 ``from_path`` 广度优先追到同哈希的
    ``create`` / ``replace`` 才算, 追不到就不是 (还原的用户原文不能被当成 Amane 的产物覆盖). 每个路径键只查一次, 行按 id 去重, 往返再多次查询数也线性.
    清单打不开时抛 ``DatabaseUnavailable``."""
    row = _current.current_row(output_key(path))
    if row is None or row.get("entry") != "file" or row.get("sha256") != sha256:
        return False
    return _written_by_amane(row, sha256)


def _written_by_amane(row: Mapping[str, Any], sha256: str) -> bool:
    seen_rows: set[Any] = set()
    queried: set[str] = set()
    frontier = [row]
    for _ in range(_TRACE_LEVELS):
        sources: list[str] = []
        for current in frontier:
            marker = current.get("id")
            if marker in seen_rows:
                continue
            seen_rows.add(marker)
            action = current.get("action")
            if action in (OutputAction.CREATE.value, OutputAction.REPLACE.value):
                return True
            source = current.get("from_path")
            if action == OutputAction.MOVE_IN.value and source:
                key = output_key(source)
                if key not in queried:
                    queried.add(key)
                    sources.append(key)
        frontier = [earlier for key in sources for earlier in _current.rows_with_sha(key, sha256)]
        if not frontier:
            return False
    return False


def writable() -> bool:
    """(fork) 见 ``OutputsStore.writable``."""
    return _current.writable()


def tracking() -> bool:
    """清单是否启用 (调用点据此省掉不必要的磁盘查询)."""
    return _current.enabled


# --- 记录入口 (全部吞异常: 记清单失败绝不能让写盘失败) ---


def _row(
    store: OutputsStore,
    path: Path | str,
    *,
    action: OutputAction,
    kind: OutputKind | str | None,
    library_root: Path | str | None,
    from_path: Path | str | None = None,
    to_path: Path | str | None = None,
    fingerprint: Print | None = None,
    journal_seq: int | None = None,
    note: str | None = None,
    inherit: Mapping[str, Any] | None = None,
    inherit_owner: Mapping[str, Any] | None = None,
    library_id: int | None = None,
) -> dict[str, Any]:
    """``library_id`` 给了就压过归属上下文里的库 id (源侧 / 子行按它们自己所在的库记); ``inherit_owner`` 给了, 归属上下文没设的
    ``metadata_id`` / ``media_file_id`` / ``number`` 从它取 (缺省取 ``inherit``)."""
    display = normalize_path(path)
    owner = current_owner()
    owner_src = inherit_owner if inherit_owner is not None else (inherit or {})
    root_display = normalize_path(library_root) if library_root is not None else None
    root_key = output_key(root_display) if root_display is not None else None
    if library_id is None:
        library_id = owner.library_id
    if library_id is None and root_key is not None:
        library_id = store.libraries.get(root_key)
    if library_id is None and inherit is not None:
        library_id = inherit.get("library_id")
    chosen = str(kind) if kind is not None else (str(inherit["kind"]) if inherit and inherit.get("kind") else None)
    if chosen is None:
        chosen = infer_kind(display).value
    journal = get_journal()
    basis = _basis_columns(store, owner, chosen, action, display, inherit_owner)
    metadata_id = owner.metadata_id if owner.metadata_id is not None else owner_src.get("metadata_id")
    number = owner.number if owner.number is not None else owner_src.get("number")
    if number is None and metadata_id is not None:  # (fork)
        number = store.film_number(metadata_id)
    return {
        **basis,
        "at": _now(),
        "path": display,
        "path_key": output_key(display),
        "library_id": library_id,
        "library_root": root_display
        if root_display is not None
        else (inherit.get("library_root") if inherit else None),
        "root_key": root_key if root_key is not None else (inherit.get("root_key") if inherit else None),
        "kind": chosen,
        "action": action.value,
        "from_path": normalize_path(from_path) if from_path is not None else None,
        "to_path": normalize_path(to_path) if to_path is not None else None,
        "metadata_id": metadata_id,
        "media_file_id": owner.media_file_id if owner.media_file_id is not None else owner_src.get("media_file_id"),
        "number": number,
        "task_id": store.task_id_source(),
        "code_version": store.version_source(),
        "test_mode": 1 if journal.active else 0,
        "journal_seq": journal_seq,
        "entry": fingerprint.entry if fingerprint else None,
        "size": fingerprint.size if fingerprint else None,
        "mtime_ns": fingerprint.mtime_ns if fingerprint else None,
        "sha256": fingerprint.sha256 if fingerprint else None,
        "link_target": fingerprint.link_target if fingerprint else None,
        "content": fingerprint.content if fingerprint else None,
        "note": note,
    }


def _basis_columns(
    store: OutputsStore,
    owner: OutputOwner,
    kind: str,
    action: OutputAction,
    path: str,
    inherit_owner: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """NFO 行的依据列. 写入 (create / replace): 归属上下文给了依据就用它; 否则是就地补丁, 继承同路径上一条当前行的依据 (标 partial,
    补丁写到的字段按 ``basis_patch`` 更新); 上一条也没有依据就空着. 挪进来 (move_in): 内容没变, 原样带上源路径那条行的依据.
    只读清单, 不读 lineage; 出错不能挡记清单, 由 ``_guard`` 统一吞掉."""
    if kind != OutputKind.NFO.value:
        return {}
    if action is OutputAction.MOVE_IN and inherit_owner is not None and inherit_owner.get("basis_values_digest"):
        return {c: inherit_owner.get(c) for c in BASIS_COLUMNS}
    if action not in (OutputAction.CREATE, OutputAction.REPLACE):
        return {}
    basis = owner.basis
    if basis is not None:
        return {
            "basis_judgment_id": basis.judgment_id,
            "basis_values_digest": basis.values_digest,
            "basis_fields": json.dumps(dict(basis.fields), ensure_ascii=False, sort_keys=True),
            "basis_sources_digest": basis.sources_digest,
            "basis_settings": basis.settings,
            "basis_partial": 1 if basis.partial else 0,
        }
    previous = store.current_row(output_key(path))
    if previous is None or not previous.get("basis_values_digest"):
        return {}
    fields = json.loads(previous.get("basis_fields") or "{}")
    for name, (before, after) in (owner.basis_patch or {}).items():
        if before is None or fields.get(name) in (before if isinstance(before, tuple) else (before,)):
            fields[name] = after
    return {
        "basis_judgment_id": previous.get("basis_judgment_id"),
        "basis_values_digest": fields_digest(fields),
        "basis_fields": json.dumps(fields, ensure_ascii=False, sort_keys=True),
        "basis_sources_digest": previous.get("basis_sources_digest"),
        "basis_settings": previous.get("basis_settings"),
        "basis_partial": 1,
    }


def _guard(path: Path | str, action: str, work: Callable[[OutputsStore], None], *, sha256: str | None = None) -> None:
    store = _current
    if not store.enabled:
        return
    try:
        work(store)
    except Exception as exc:
        store.note_failure(path, action, exc, sha256=sha256)


def noted_unrecorded(path: Path | str, sha256: str) -> bool:
    """(fork, Q554) 写过 ``sha256`` 这份内容到 ``path`` 但清单没记下 (查备忘行, 重启后仍在)."""
    return _current.noted_content(path, sha256)


def is_own_file(path: Path | str, sha256: str) -> bool:
    """(fork, Q554) 磁盘上这份是不是本程序写的: 清单里认得, 或写过但清单没记下 (备忘行). 清单打不开且备忘行里也没有时
    抛 ``DatabaseUnavailable``."""
    return noted_unrecorded(path, sha256) or is_recorded_file(path, sha256)


def record_write(
    path: Path | str,
    *,
    kind: OutputKind | str | None = None,
    library_root: Path | str | None = None,
    existed: bool = False,
    journal_seq: int | None = None,
    note: str | None = None,
    content_sha256: str | None = None,
) -> None:
    """amane 往 ``path`` 写了文件 / 链接 (磁盘动作已成功): 记指纹, 路径上原来有东西记 ``replace``, 否则 ``create``."""

    def work(store: OutputsStore) -> None:
        if in_reserved_dir(path):
            return
        use_kind = str(kind) if kind is not None else infer_kind(path).value
        fingerprint = take_print(Path(path), use_kind)
        if fingerprint is None:
            raise FileNotFoundError(f"记清单时路径已不存在: {path}")
        action = OutputAction.REPLACE if existed else OutputAction.CREATE
        store.append(
            [
                _row(
                    store,
                    path,
                    action=action,
                    kind=use_kind,
                    library_root=library_root,
                    fingerprint=fingerprint,
                    journal_seq=journal_seq,
                    note=note,
                )
            ]
        )

    _guard(path, "write", work, sha256=content_sha256)  # (fork, Q554) 记不进时备忘行带上内容哈希


def record_move(
    source: Path | str,
    dest: Path | str,
    *,
    kind: OutputKind | str | None = None,
    library_root: Path | str | None = None,
    journal_seq: int | None = None,
    note: str | None = None,
    dest_only: bool = False,
) -> None:
    """``source`` 被挪到 ``dest`` (磁盘动作已成功; ``dest_only`` 是半成功: 源还在, 只记目标). 两头都在库内: 源记 ``move_out``、新位置记 ``move_in``; 去向在回收目录 / 存放处:
    只在源记 ``remove``; 来源在回收目录 / 存放处 (还原): 只在新位置记 ``move_in``. 挪的是目录时, 清单里它之下的当前行逐条跟着记."""

    def work(store: OutputsStore) -> None:
        src_reserved = in_reserved_dir(source)
        dst_reserved = in_reserved_dir(dest)
        use_kind = str(kind) if kind is not None else None
        rows: list[dict[str, Any]] = []
        previous = store.current_row(output_key(source)) if not src_reserved else None
        if dst_reserved:
            # 去向在回收目录 / 存放处: 不记那里的行, 只 lstat 判断是不是目录 (旧文件可能很大, 不读内容).
            moved = None
            is_dir = _is_dir_nofollow(dest)
        else:
            moved = take_print(Path(dest), use_kind or infer_kind(dest).value)
            is_dir = moved is not None and moved.entry == "dir"
        if not src_reserved and not dest_only:
            action = OutputAction.REMOVE if dst_reserved else OutputAction.MOVE_OUT
            # 源侧的库按源路径所在的已登记库根推断 (整理是从别的库 / 库外挪进来的). 推断不出 (源不在任何已登记库里) 时库根留空:
            # 调用方给的库根是目标库的, 安到库外的源头上会让核对按目标库的可达性误判; 库 id 仍取归属上下文 (这部片所属的库), 只供按库筛选.
            located = store.locate(source)
            rows.append(
                _row(
                    store,
                    source,
                    action=action,
                    kind=use_kind or (infer_kind(source).value if previous is None else None),
                    library_root=located[0] if located is not None else None,
                    library_id=located[1] if located is not None else None,
                    to_path=dest,
                    journal_seq=journal_seq,
                    note=note,
                    inherit=previous,
                )
            )
            if is_dir:
                rows.extend(_subtree_rows(store, source, dest, action, library_root, journal_seq, note, moved_to=dest))
        if not dst_reserved:
            if moved is None:
                raise FileNotFoundError(f"记清单时目标已不存在: {dest}")
            rows.append(
                _row(
                    store,
                    dest,
                    action=OutputAction.MOVE_IN,
                    kind=use_kind or infer_kind(dest).value,
                    library_root=library_root,
                    from_path=source,
                    fingerprint=moved if moved.entry != "dir" else Print(entry="dir"),
                    journal_seq=journal_seq,
                    note=note,
                    inherit_owner=previous,
                )
            )
            if is_dir and not src_reserved and not dest_only:
                rows.extend(_subtree_in_rows(store, source, dest, library_root, journal_seq, note))
        store.append(rows)

    _guard(dest, "move", work)


def _subtree(store: OutputsStore, source: Path | str) -> list[dict[str, Any]]:
    return store.current_under(output_key(source))


def _is_dir_nofollow(path: Path | str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _relative(child: str, base: str) -> str | None:
    """``child`` 相对 ``base`` 的路径; 不在 ``base`` 之下 (含不同盘、以 ``..`` 开头) 返回 None."""
    try:
        rel = os.path.relpath(child, base)
    except ValueError:
        return None
    if rel == ".." or rel.startswith(".." + os.sep) or rel == ".":
        return None
    return rel


def _subtree_rows(
    store: OutputsStore,
    source: Path | str,
    dest: Path | str,
    action: OutputAction,
    library_root: Path | str | None,
    journal_seq: int | None,
    note: str | None,
    *,
    moved_to: Path | str,
) -> list[dict[str, Any]]:
    """目录被挪走: 清单里它之下的当前行逐条记 ``move_out`` / ``remove`` (只对当前「应有东西」的行记, 免得重复)."""
    base = normalize_path(source)
    rows: list[dict[str, Any]] = []
    for child in _subtree(store, source):
        if child["action"] not in {a.value for a in PRESENT_ACTIONS}:
            continue
        rel = _relative(child["path"], base)
        if rel is None:
            continue
        rows.append(
            _row(
                store,
                child["path"],
                action=action,
                kind=child["kind"],
                library_root=child.get("library_root") or library_root,
                to_path=str(Path(normalize_path(moved_to)) / rel),
                journal_seq=journal_seq,
                note=note,
                inherit=child,
                library_id=child.get("library_id"),
            )
        )
    return rows


def _subtree_in_rows(
    store: OutputsStore,
    source: Path | str,
    dest: Path | str,
    library_root: Path | str | None,
    journal_seq: int | None,
    note: str | None,
) -> list[dict[str, Any]]:
    """目录被挪到新位置: 它之下原来的当前行在新位置各记一行 ``move_in`` (指纹照搬, 内容没变)."""
    base = normalize_path(source)
    rows: list[dict[str, Any]] = []
    for child in _subtree(store, source):
        if child["action"] not in {a.value for a in PRESENT_ACTIONS}:
            continue
        rel = _relative(child["path"], base)
        if rel is None:
            continue
        new_path = str(Path(normalize_path(dest)) / rel)
        row = _row(
            store,
            new_path,
            action=OutputAction.MOVE_IN,
            kind=child["kind"],
            library_root=child.get("library_root") or library_root,
            from_path=child["path"],
            journal_seq=journal_seq,
            note=note,
            inherit=child,
            library_id=child.get("library_id"),
        )
        for column in ("entry", "size", "mtime_ns", "sha256", "link_target", "content"):
            row[column] = child.get(column)
        row["metadata_id"] = child.get("metadata_id")
        row["media_file_id"] = child.get("media_file_id")
        row["number"] = child.get("number")
        row["library_id"] = child.get("library_id")
        rows.append(row)
    return rows


def record_remove(
    path: Path | str,
    *,
    kind: OutputKind | str | None = None,
    library_root: Path | str | None = None,
    to_path: Path | str | None = None,
    was_dir: bool = False,
    journal_seq: int | None = None,
    note: str | None = None,
) -> None:
    """``path`` 被删除 (挪进回收目录 / 存放处, 或永久清理; 磁盘动作已成功). 目录时清单里它之下的当前行逐条记 ``remove``."""

    def work(store: OutputsStore) -> None:
        if in_reserved_dir(path):
            return  # 回收目录 / 存放处里的清理不是成果的变化
        previous = store.current_row(output_key(path))
        rows = [
            _row(
                store,
                path,
                action=OutputAction.REMOVE,
                kind=str(kind) if kind is not None else (None if previous is not None else infer_kind(path).value),
                library_root=library_root,
                to_path=to_path,
                journal_seq=journal_seq,
                note=note,
                inherit=previous,
            )
        ]
        if was_dir:
            rows.extend(
                _subtree_rows(
                    store,
                    path,
                    path,
                    OutputAction.REMOVE,
                    library_root,
                    journal_seq,
                    note,
                    moved_to=to_path if to_path is not None else path,
                )
            )
        store.append(rows)

    _guard(path, "remove", work)


UNDO_RESTORE_NOTE = "测试模式撤回: 恢复为撤回前的成果"
UNDO_NOTE = "测试模式撤回"


def _same_as_disk(row: Mapping[str, Any], disk: Print) -> bool:
    """清单行记的指纹 (大小 + 哈希, 或链接目标, 或「是目录」) 与磁盘现状一致. 按指纹比, 不按账本序号比."""
    entry = row.get("entry") or "file"
    if entry != disk.entry:
        return False
    if entry == "dir":
        return True
    if entry == "link":
        return row.get("link_target") is None or row.get("link_target") == disk.link_target
    if row.get("size") is not None and row["size"] != disk.size:
        return False
    if row.get("sha256") is not None and disk.sha256 is not None:
        return bool(row["sha256"] == disk.sha256)
    if row.get("sha256") is not None or disk.sha256 is not None:
        return False
    want, have = row.get("mtime_ns"), disk.mtime_ns
    return want is None or have is None or abs(want - have) <= MTIME_TOLERANCE_NS


def _undone_row(store: OutputsStore, path: Path | str, previous: Mapping[str, Any], seq: int | None) -> dict[str, Any]:
    return _row(
        store,
        path,
        action=OutputAction.UNDONE,
        kind=previous["kind"],
        library_root=previous.get("library_root"),
        library_id=previous.get("library_id"),
        journal_seq=seq,
        inherit=previous,
        note=UNDO_NOTE,
    )


def _settle_row(store: OutputsStore, path: str, previous: Mapping[str, Any], seq: int | None) -> dict[str, Any] | None:
    """撤回处理完 ``path`` 之后, 按磁盘实况决定清单要追加的一行 (不用追加返回 None).

    路径上没东西 → ``undone``. 路径上有东西 (撤回把原件放回来了) → 在这个路径的历史行里从新到旧找「应有东西」的行, 跳过本条账本条目自己
    写的行, 取第一条指纹与磁盘一致的, 追加一行复制它 (放回的正是 amane 撤回前写的成果, 例如测试模式关着时写的 NFO); 找不到才 ``undone``.
    历史里没有可匹配的行时不给磁盘上的文件算指纹 (整理 MDCx 旧库再撤回时, 放回来的原件是图片 / NFO / 预告片, 白读一遍 NAS).
    """
    present = {a.value for a in PRESENT_ACTIONS}
    candidates = [
        c
        for c in store.history_of(output_key(path))
        if c["action"] in present
        and not (
            seq is not None and c["journal_seq"] == seq and c["test_mode"]
        )  # 本条账本条目自己写出的行, 撤回已把产物去掉了
    ]
    disk = take_print(Path(path), OutputKind.OTHER) if candidates else None
    if disk is not None:
        for candidate in candidates:
            if not _same_as_disk(candidate, disk):
                continue
            if candidate["id"] == previous["id"]:
                return None  # 当前行本来就是它, 清单与磁盘已一致
            row = {column: candidate.get(column) for column in _COLUMNS}
            row.update(at=_now(), journal_seq=seq, note=UNDO_RESTORE_NOTE)
            return row
    if previous["action"] == OutputAction.UNDONE.value:
        return None
    return _undone_row(store, path, previous, seq)


def record_undone(path: Path | str, *, journal_seq: int | None = None) -> None:
    """测试模式撤回处理完 ``path`` (一条账本条目碰过的路径): 清单按撤回后的磁盘实况追加行, 使当前行与磁盘一致.

    路径本身与它之下**本条目写过的子行** (目录被挪走 / 删除时记的) 同样处理; 没有当前行说明从没记过, 不凭空记.
    规则见 ``_settle_row``.
    """

    def work(store: OutputsStore) -> None:
        rows: list[dict[str, Any]] = []
        previous = store.current_row(output_key(path))
        if previous is not None:
            row = _settle_row(store, normalize_path(path), previous, journal_seq)
            if row is not None:
                rows.append(row)
        # 子行只对目录查 (文件没有子行): 上一行记的是目录, 或磁盘上现在是目录.
        if journal_seq is not None and (
            (previous is not None and previous.get("entry") == "dir") or _is_dir_nofollow(path)
        ):
            for child in store.current_under(output_key(path)):
                if child["journal_seq"] != journal_seq or not child["test_mode"]:
                    continue
                row = _settle_row(store, child["path"], child, journal_seq)
                if row is not None:
                    rows.append(row)
        store.append(rows)

    _guard(path, "undone", work)
