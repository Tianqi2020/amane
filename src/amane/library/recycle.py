"""库内回收目录 ``.amane_trash`` 的批次与「挪进回收目录」原语.

不依赖 ``fsops`` (``fsops`` 与 ``trash`` 都建在它上面), 因此这里的写盘不记测试模式的账:
测试模式开启时删除走 ``fsops`` 的存放处 (``.amane_undo``), 不会来到这里.

布局与旧图片回收站一致: ``{库根}/.amane_trash/{批次}/{相对库根的路径}``, 批次目录带清单 ``.amane-batch.json``;
删除批次另有逐条台账 ``.amane-items.jsonl`` (原路径、存放路径、大小、时间、任务 id). 挪动只用同卷改名,
跨卷、权限、路径过长一律抛 ``OSError`` 让调用方记失败, 不退回复制或永久删除.
"""

from __future__ import annotations

import errno
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, ValidationError

from .rules import RESERVED_DIRNAMES, TRASH_DIRNAME

logger = structlog.get_logger()

BATCH_MANIFEST_NAME = ".amane-batch.json"
"""批次目录内的清单文件名; 带清单的目录才是回收站管理的批次."""

BATCH_LEDGER_NAME = ".amane-items.jsonl"
"""删除批次的逐条台账 (追加写, 一行一条)."""

PURGE_LOG_NAME = ".amane-purge.jsonl"
"""回收目录根下的清理记录 (追加写): 永久删除了什么、什么时候、为什么."""

IGNORE_FILE_NAME = ".ignore"
"""回收目录根下的 ``.ignore`` 空文件: 让支持它的媒体服务器 (Jellyfin) 跳过回收目录; 不是批次, 清空回收站时保留."""

BATCH_NAME_FORMAT = "%Y%m%d-%H%M%S"

BATCH_META_NAMES = frozenset({BATCH_MANIFEST_NAME, BATCH_LEDGER_NAME})
"""批次目录顶层的元数据文件: 不是被挪入的内容, 列出与还原都跳过."""

DEFAULT_BATCH_TTL_SECONDS = 3600.0
"""没有任务批次的零散删除共用一个批次, 每过这么久换一个新的."""


class TrashBatchKind(StrEnum):
    ORGANIZE = "organize"
    FILE_MARKS = "file_marks"
    DUPLICATE = "duplicate"
    RESTORE = "restore"
    POSTER_UPSCALE = "poster_upscale"
    LEGACY_CLEANUP = "legacy_cleanup"
    DISCARD = "discard"
    DELETE = "delete"
    """删除任务与零散删除 (``fsops.remove``) 挪进回收目录的内容."""
    UNKNOWN = "unknown"


class TrashBatchManifest(BaseModel):
    """批次清单: 回收目录里批次目录的自描述, 随首次挪入创建."""

    kind: TrashBatchKind
    started_at: datetime
    task_id: int | None = None
    """产生该批次的任务 id; 没有任务 (零散删除) 或旧批次为空."""


class TrashLedgerItem(BaseModel):
    """删除批次台账的一条: 一次被挪进回收目录的文件、目录或符号链接."""

    original: str
    """原路径, 相对库根 (库外目标为绝对路径), 一律 ``/`` 分隔."""
    stored: str
    """存放路径, 相对回收目录, 一律 ``/`` 分隔: ``{批次}/{相对库根的路径}``."""
    kind: Literal["file", "dir", "symlink"]
    size: int
    """文件大小; 目录为其下全部文件之和; 符号链接为 0."""
    time: datetime
    task_id: int | None = None


class PurgeRecord(BaseModel):
    """回收目录清理记录的一条."""

    path: str
    """被永久删除的路径, 相对回收目录 (或库内绝对路径)."""
    size: int
    time: datetime
    reason: str


def write_ignore_file(trash_dir: Path) -> None:
    """回收目录根下写入空的 ``.ignore`` (已有则不动); 写不进去只记警告."""
    marker = trash_dir / IGNORE_FILE_NAME
    try:
        marker.open("x", encoding="utf-8").close()
    except FileExistsError:
        pass
    except OSError as exc:
        logger.warning("trash ignore marker failed", trash=str(trash_dir), error=str(exc))


def last_ledger_time(batch_dir: Path) -> datetime | None:
    """批次台账最后一条的时间; 没有台账、读不出或解析不了时为 ``None``."""
    try:
        with (batch_dir / BATCH_LEDGER_NAME).open("rb") as ledger:
            lines = ledger.read().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            return TrashLedgerItem.model_validate_json(line).time
        except ValidationError:
            return None
    return None


def read_manifest(batch_dir: Path) -> TrashBatchManifest | None:
    try:
        return TrashBatchManifest.model_validate_json((batch_dir / BATCH_MANIFEST_NAME).read_bytes())
    except OSError, ValidationError:
        return None


def trash_location(target: Path, library_root: Path | None) -> tuple[Path, Path]:
    """返回 (回收目录, 批次目录内的相对路径).

    目标在库根内用库根下的回收目录并保留相对路径; 库外 (链接树等) 或无库时用目标所在目录旁的回收目录.
    """
    if library_root is not None:
        try:
            relative = target.relative_to(library_root)
        except ValueError:
            pass
        else:
            return library_root / TRASH_DIRNAME, relative
    return target.parent / TRASH_DIRNAME, Path(target.name)


def in_store(path: Path, library_root: Path | None) -> bool:
    """路径 (字面上) 带回收目录或测试模式存放处的目录名. 含 ``..`` 的路径一律算「在内」, 再由 ``store_refusal`` 拒绝."""
    if library_root is not None:
        try:
            parts = path.relative_to(library_root).parts
        except ValueError:
            parts = path.parts
    else:
        parts = path.parts
    return ".." in parts or any(part in RESERVED_DIRNAMES for part in parts)


_REPARSE_POINT_ATTRIBUTE = 0x400
"""Windows ``FILE_ATTRIBUTE_REPARSE_POINT``: 符号链接、junction、挂载点等."""


def _is_reparse(path: Path) -> bool:
    """符号链接或任何重解析点; 读不到 (含不存在) 返回 False."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attributes: int = getattr(st, "st_file_attributes", 0)
    return stat.S_ISLNK(st.st_mode) or path.is_junction() or bool(attributes & _REPARSE_POINT_ATTRIBUTE)


def store_refusal(path: Path, library_root: Path) -> str | None:
    """``path`` 带保留目录名时, 判断它是否真的落在 ``{库根}/.amane_trash`` 或 ``.amane_undo`` 之内, 不是则返回原因.

    这是永久清理的前置检查: 路径含 ``..``、不在库根的保留目录下、保留目录或其下任一级 (目标自身除外, 删链接只删链接)
    是链接或 junction、真实位置跑出保留目录, 都拒绝, 避免通过字面路径把库里的真文件当回收内容永久删掉.
    不带保留目录名的路径返回 ``None`` (不归这里管).
    """
    if not in_store(path, library_root):
        return None
    if ".." in path.parts:
        return "路径含 .., 不是回收目录内的内容"
    try:
        relative = path.relative_to(library_root)
    except ValueError:
        return "路径不在库根的回收目录或存放处内"
    if not relative.parts or relative.parts[0] not in RESERVED_DIRNAMES:
        return "路径不在库根的回收目录或存放处内"
    store_root = library_root / relative.parts[0]
    chain = [store_root, *(store_root.joinpath(*relative.parts[1:index]) for index in range(2, len(relative.parts)))]
    for ancestor in chain:
        if _is_reparse(ancestor):
            return f"回收目录内的上级目录是链接: {ancestor}"
    real_store = os.path.normcase(os.path.realpath(store_root))
    if real_store != os.path.normcase(Path(os.path.realpath(library_root)) / relative.parts[0]):
        return "回收目录的真实位置不在库根下"
    if len(relative.parts) == 1:
        return None
    real_parent = os.path.normcase(os.path.realpath(path.parent))
    if real_parent != real_store and not real_parent.startswith(real_store + os.sep):
        return "路径的真实位置不在回收目录内"
    return None


def tree_size(path: Path) -> int:
    """文件大小, 或目录下全部普通文件之和; 不跟随链接, 读不到的子项按 0 算 (只用于记账与统计)."""
    try:
        st = path.lstat()
    except OSError:
        return 0
    if not _is_real_dir(st):
        return 0 if _is_link(st) else st.st_size
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as scanned:
                children = list(scanned)
        except OSError:
            continue
        for child in children:
            try:
                child_stat = child.stat(follow_symlinks=False)
            except OSError:
                continue
            if _is_real_dir(child_stat):
                stack.append(Path(child.path))
            elif not _is_link(child_stat):
                total += child_stat.st_size
    return total


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode)


def _is_real_dir(st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


@dataclass
class RecycleBatch:
    """一次任务 (或一段时间内零散删除) 的回收批次.

    批次目录名取开始的本地时间, 同一个回收目录里已有同名目录时加数字后缀; 目录与清单在该回收目录首次挪入时创建.
    """

    kind: TrashBatchKind
    started_at: datetime
    task_id: int | None = None
    _names: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @classmethod
    def start(cls, kind: TrashBatchKind = TrashBatchKind.DELETE, task_id: int | None = None) -> RecycleBatch:
        return cls(kind=kind, started_at=datetime.now().astimezone(), task_id=task_id)

    @property
    def names(self) -> list[str]:
        """已创建的批次目录名 (按回收目录各一个; 没挪过东西时为空)."""
        with self._lock:
            return list(self._names.values())

    def directory(self, trash_dir: Path) -> Path:
        """``trash_dir`` 下本批次的目录; 不存在或清单已不在 (回收站被清空过) 时换一个新批次目录并写入清单."""
        with self._lock:
            key = str(trash_dir)
            name = self._names.get(key)
            if name is not None and not (trash_dir / name / BATCH_MANIFEST_NAME).is_file():
                name = None
            if name is None:
                base = self.started_at.strftime(BATCH_NAME_FORMAT)
                name = base
                trash_dir.mkdir(parents=True, exist_ok=True)
                write_ignore_file(trash_dir)
                suffix = 0
                while True:
                    try:
                        (trash_dir / name).mkdir()
                        break
                    except FileExistsError:
                        suffix += 1
                        name = f"{base}-{suffix}"
                manifest = TrashBatchManifest(kind=self.kind, started_at=self.started_at, task_id=self.task_id)
                (trash_dir / name / BATCH_MANIFEST_NAME).write_text(manifest.model_dump_json(), encoding="utf-8")
                self._names[key] = name
            return trash_dir / name


@dataclass
class _DefaultBatches:
    """零散删除共用的批次: 按库根缓存, 过期换新, 否则一次整理里每个被替换的 NFO 都会开一个批次目录."""

    items: dict[str, tuple[RecycleBatch, float]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, key: str) -> RecycleBatch:
        now = time.monotonic()
        with self.lock:
            cached = self.items.get(key)
            if cached is not None and now - cached[1] < DEFAULT_BATCH_TTL_SECONDS:
                return cached[0]
            batch = RecycleBatch.start(TrashBatchKind.DELETE)
            self.items[key] = (batch, now)
            return batch


_DEFAULTS = _DefaultBatches()


def default_batch(library_root: Path | None) -> RecycleBatch:
    """没有任务批次时的共用批次."""
    return _DEFAULTS.get(str(library_root) if library_root is not None else "")


def recycle(path: Path, *, library_root: Path | None, batch: RecycleBatch) -> Path:
    """把 ``path`` (文件、目录或符号链接) 同卷改名挪进 ``batch``, 返回存放位置并追加台账.

    批次里已有同名项 (同一批次内重复删除同一路径) 时在扩展名前加`` (1)``、`` (2)``…, 不覆盖; 跨卷、权限、路径过长等抛 ``OSError``, ``path`` 保持原样.
    台账写不进去只记警告: 文件已挪走, 目录布局本身记着原位置, 仍可还原.
    """
    trash_dir, relative = trash_location(path, library_root)
    batch_dir = batch.directory(trash_dir)
    dest = batch_dir / relative
    st = path.lstat()
    size = tree_size(path)
    kind: Literal["file", "dir", "symlink"] = "symlink" if _is_link(st) else "dir" if _is_real_dir(st) else "file"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest = _move_unique(path, dest)
    except OSError:
        _discard_if_unused(batch_dir)
        raise
    try:
        original = relative.as_posix() if library_root is not None and trash_dir.parent == library_root else str(path)
        item = TrashLedgerItem(
            original=original,
            stored=f"{batch_dir.name}/{dest.relative_to(batch_dir).as_posix()}",
            kind=kind,
            size=size,
            time=datetime.now(UTC),
            task_id=batch.task_id,
        )
        with (batch_dir / BATCH_LEDGER_NAME).open("a", encoding="utf-8") as ledger:
            ledger.write(item.model_dump_json() + "\n")
    except OSError as exc:
        logger.warning("trash ledger append failed", batch=str(batch_dir), error=str(exc))
    logger.info("moved to recycle", source=str(path), dest=str(dest), size=size)
    return dest


def _move_unique(path: Path, dest: Path) -> Path:
    """改名到 ``dest``, 已被占用时换 ``名字 (n).扩展名``, 返回实际位置. 占位与改名不分两步, 不会覆盖别人."""
    candidate = dest
    counter = 0
    while True:
        try:
            _rename_exclusive(path, candidate)
        except FileExistsError:
            counter += 1
            candidate = dest.with_name(f"{dest.stem} ({counter}){dest.suffix}")
            continue
        return candidate


def _rename_exclusive(path: Path, dest: Path) -> None:
    """绝不覆盖的改名: Windows 的改名遇到已有目标即失败; 其余系统的普通文件先硬链接 (已有目标即失败) 再删源."""
    if os.name != "nt" and not path.is_symlink() and path.is_file():
        try:
            os.link(path, dest)
        except FileExistsError:
            raise
        except OSError:
            pass  # 文件系统不支持硬链接: 退回下面的先查后改名
        else:
            path.unlink()
            return
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, "回收目录里已有同名项", str(dest))
    path.rename(dest)


def _discard_if_unused(batch_dir: Path) -> None:
    """挪动失败后, 批次目录里只有自己刚写的清单时把它清掉 (空批次没有用处, 也不会被列出); 回收目录随之只剩 ``.ignore`` 也一并清掉."""
    try:
        names = {child.name for child in batch_dir.iterdir()}
        if names <= BATCH_META_NAMES:
            for name in names:
                (batch_dir / name).unlink()
            batch_dir.rmdir()
        trash_dir = batch_dir.parent
        if {child.name for child in trash_dir.iterdir()} <= {IGNORE_FILE_NAME}:
            (trash_dir / IGNORE_FILE_NAME).unlink(missing_ok=True)
            trash_dir.rmdir()
    except OSError:
        pass


def append_purge_record(trash_dir: Path, record: PurgeRecord) -> None:
    """追加一条清理记录; 写不进去只记警告, 不影响已完成的清理."""
    try:
        trash_dir.mkdir(parents=True, exist_ok=True)
        with (trash_dir / PURGE_LOG_NAME).open("a", encoding="utf-8") as log:
            log.write(record.model_dump_json() + "\n")
    except OSError as exc:
        logger.warning("purge log append failed", trash=str(trash_dir), error=str(exc))
