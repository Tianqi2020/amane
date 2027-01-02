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
import re
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, ValidationError

from .. import failures  # (fork)
from ..concurrency import stall  # (fork, Q425)
from ..utils.path import is_name_surrogate
from .rules import RESERVED_DIRNAMES, TRASH_DIRNAME

logger = structlog.get_logger()

BATCH_MANIFEST_NAME = ".amane-batch.json"
"""批次目录内的清单文件名; 带清单的目录才是回收站管理的批次."""

BATCH_LEDGER_NAME = ".amane-items.jsonl"
"""删除批次的逐条台账 (追加写, 一行一条)."""

STAGE_MARK = ".amane-discard-"
"""弃置时原文件改成的暂存名: ``原名.amane-discard-<随机串>``."""

_STAGE_SUFFIX = re.compile(re.escape(STAGE_MARK) + r"[0-9A-Za-z]+$")


def unstaged_name(name: str) -> str:
    """去掉暂存后缀的文件名; 没有后缀原样返回."""
    return _STAGE_SUFFIX.sub("", name) or name


PURGE_LOG_NAME = ".amane-purge.jsonl"
"""回收目录根下的清理记录 (追加写): 永久删除了什么、什么时候、为什么."""

IGNORE_FILE_NAME = ".ignore"
"""回收目录根下的 ``.ignore`` 空文件: 让支持它的媒体服务器 (Jellyfin) 跳过回收目录; 不是批次, 清空回收站时保留."""

PURGING_PREFIX = ".purging-"
"""清理中的批次目录名前缀: 清理先把批次改名成它再删内容, 正在进行的零散删除因此不会再把东西挪进这个批次."""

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
        failures.ok("trash_ignore_marker")
    except FileExistsError:
        pass
    except OSError as exc:
        logger.warning("trash ignore marker failed", trash=str(trash_dir), error=str(exc))
        failures.note("trash_ignore_marker", "回收目录写不进 .ignore, 媒体服务器可能把回收站收进库", exc)


class LedgerUnreadable(OSError):
    """(fork) 批次台账在但读不出或解析不了: 不知道里面的文件是什么时候放进来的."""


def last_ledger_time(batch_dir: Path) -> datetime | None:
    """批次台账最后一条的时间; 没有台账或台账是空的为 ``None``.

    (fork) 读不出、最后一条解析不了抛 ``LedgerUnreadable``: 和「没有台账」不是一回事.
    """
    try:
        with (batch_dir / BATCH_LEDGER_NAME).open("rb") as ledger:
            lines = ledger.read().splitlines()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise LedgerUnreadable(f"回收台账读不出: {exc}") from exc
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            return TrashLedgerItem.model_validate_json(line).time
        except ValidationError as exc:
            raise LedgerUnreadable("回收台账最后一条解析不了") from exc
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


def is_reparse(path: Path) -> bool:
    """符号链接或目录链接 (Windows 的 junction、挂载点); 云盘占位符、去重标记等别的重解析点不算. 读不到返回 False."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or is_name_surrogate(st)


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
        if is_reparse(ancestor):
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


def tree_size(path: Path, on_entry: Callable[[], None] | None = None) -> int:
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
            stall.beat()  # (fork, Q425)
            if on_entry is not None:  # (fork)
                on_entry()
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
    # (fork) Windows 的 junction/挂载点 lstat 是目录, 也按链接算: 台账记链接, 不遍历、不计目标的大小.
    return stat.S_ISLNK(st.st_mode) or is_name_surrogate(st)


def _is_real_dir(st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode) and not _is_link(st)


MAX_OVERFLOW_BATCHES = 1000
"""同一路径在同一批次里被反复删除时最多另开这么多个溢出批次; 超过即失败, 不覆盖."""


@dataclass
class RecycleBatch:
    """一次任务 (或一段时间内零散删除) 的回收批次.

    批次目录名取开始的本地时间, 同一个回收目录里已有同名目录时加数字后缀; 目录与清单在该回收目录首次挪入时创建.
    同一路径再次挪入时批次里已有它, 就在同一个回收目录里另开一个溢出批次 (同样的清单、``<批次>-<n>`` 名字),
    每个批次里的相对路径始终等于原路径, 还原不必认后缀.
    """

    kind: TrashBatchKind
    started_at: datetime
    task_id: int | None = None
    _names: dict[str, list[str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _move_lock: threading.Lock = field(default_factory=threading.Lock)
    """挪入时「查目标是否已存在」与「改名」之间的锁: 非 Windows 的改名会静默覆盖已有目标, 退回改名时靠它保证本批次内不互相覆盖."""

    @classmethod
    def start(cls, kind: TrashBatchKind = TrashBatchKind.DELETE, task_id: int | None = None) -> RecycleBatch:
        return cls(kind=kind, started_at=datetime.now().astimezone(), task_id=task_id)

    @property
    def names(self) -> list[str]:
        """已创建的批次目录名 (含溢出批次, 先到先排; 没挪过东西时为空)."""
        with self._lock:
            return [name for names in self._names.values() for name in names]

    def directory(self, trash_dir: Path, overflow: int = 0) -> Path:
        """``trash_dir`` 下本批次 (``overflow`` 为 0) 或第 ``overflow`` 个溢出批次的目录.

        不存在或清单已不在 (回收站被清空过、批次被清理改了名) 时换一个新目录并写入清单.
        """
        with self._lock:
            names = self._names.setdefault(str(trash_dir), [])
            for index, name in enumerate(names):
                if not (trash_dir / name / BATCH_MANIFEST_NAME).is_file():
                    del names[index:]  # 这一个起往后都当作丢了, 重新开
                    break
            while len(names) <= overflow:
                names.append(self._create(trash_dir))
            return trash_dir / names[overflow]

    def _create(self, trash_dir: Path) -> str:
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
        return name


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


_side_registry: Path | None = None
_side_known: set[str] = set()
_side_lock = threading.Lock()


def configure_side_trash(registry: Path | None) -> None:
    """(fork) 库根之外的回收目录 (链接树旁的) 记在哪个文件里, 定时清理照着去找; None 不记."""
    global _side_registry
    with _side_lock:
        _side_registry = registry
        _side_known.clear()
        _side_known.update(_read_side_registry())


def side_trash_dirs() -> list[Path]:
    """(fork) 记过的库外回收目录."""
    with _side_lock:
        return [Path(line) for line in sorted(_read_side_registry())]


def _read_side_registry() -> set[str]:
    if _side_registry is None:
        return set()
    try:
        return {line for line in _side_registry.read_text(encoding="utf-8").splitlines() if line}
    except FileNotFoundError:
        return set()
    except OSError as exc:
        logger.warning("side trash registry unreadable", path=str(_side_registry), error=str(exc))
        return set()


def note_side_trash(trash_dir: Path) -> None:
    with _side_lock:
        if _side_registry is None or str(trash_dir) in _side_known:
            return
        try:
            with _side_registry.open("a", encoding="utf-8") as handle:
                handle.write(f"{trash_dir}\n")
        except OSError as exc:
            logger.warning("side trash not registered", trash=str(trash_dir), error=str(exc))
            return
        _side_known.add(str(trash_dir))


def recycle(path: Path, *, library_root: Path | None, batch: RecycleBatch, name_as: Path | None = None) -> Path:
    """把 ``path`` (文件、目录或符号链接) 同卷改名挪进 ``batch``, 返回存放位置并追加台账.

    批次里已有同名项 (同一批次内重复删除同一路径) 时换到下一个溢出批次, 不覆盖、不改名; 跨卷、权限、路径过长等
    抛 ``OSError``, ``path`` 保持原样. 台账写不进去只记警告: 文件已挪走, 目录布局本身记着原位置, 仍可还原.
    ``name_as`` 给定时回收目录与台账都按这个原路径登记 (``path`` 现在是暂存名).
    """
    trash_dir, relative = trash_location(name_as or path, library_root)
    st = path.lstat()
    size = tree_size(path)
    kind: Literal["file", "dir", "symlink"] = "symlink" if _is_link(st) else "dir" if _is_real_dir(st) else "file"
    overflow = 0
    while True:
        batch_dir = batch.directory(trash_dir, overflow)
        dest = batch_dir / relative
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with batch._move_lock:
                _rename_exclusive(path, dest)
        except FileExistsError:
            if overflow >= MAX_OVERFLOW_BATCHES:
                discard_if_unused(batch_dir)
                raise
            overflow += 1
            continue
        except OSError:
            discard_if_unused(batch_dir)
            raise
        break
    if library_root is None or trash_dir != library_root / TRASH_DIRNAME:
        note_side_trash(trash_dir)  # (fork)
    try:
        with failures.watch("trash_ledger", "回收台账写不进"):
            original = (
                relative.as_posix()
                if library_root is not None and trash_dir.parent == library_root
                else str(name_as or path)
            )
            item = TrashLedgerItem(
                original=original,
                stored=f"{batch_dir.name}/{relative.as_posix()}",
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


def batch_originals(batch_dir: Path) -> list[str]:
    """(fork) 批次台账里记下的原路径; 没有台账或读不出为空."""
    try:
        lines = (batch_dir / BATCH_LEDGER_NAME).read_bytes().splitlines()
    except OSError:
        return []
    out: list[str] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            out.append(TrashLedgerItem.model_validate_json(line).original)
        except ValidationError:
            continue
    return out


def remove_batch(batch_dir: Path, remove_child: Callable[[Path], None], *, check_child: Callable[[Path], None]) -> None:
    """永久删除一个批次: 先改名成 ``.purging-*``, 再逐个删内容 (``remove_child``), 最后才删台账与清单和目录.

    改名让同一时刻正在进行的零散删除另开新批次, 不会把东西挪进正在清理的目录. 中途失败 (文件被占用等) 时
    批次目录本身是符号链接或 junction 时拒绝 (``ValueError``): 顺着它进去删的是链接那头的内容.
    ``.purging-*`` 仍带清单, 照常出现在回收站里, 下一轮清理按同一个清单重试 (已带前缀的不再改名), 不会成为孤儿.
    """
    if is_reparse(batch_dir):
        raise ValueError(f"批次目录是链接, 不清理: {batch_dir}")
    # (fork, Q553) 改名与删除之前先逐项预查 (挂载点等): 查出来就抛错, 一个也不删, 批次原样可重试
    for child in sorted(batch_dir.iterdir()):
        if child.name not in BATCH_META_NAMES:
            check_child(child)
    if not batch_dir.name.startswith(PURGING_PREFIX):
        counter = 0
        while True:
            suffix = "" if counter == 0 else f"-{counter}"
            renamed = batch_dir.with_name(f"{PURGING_PREFIX}{batch_dir.name}{suffix}")
            if not os.path.lexists(renamed):
                break
            counter += 1
        batch_dir.rename(renamed)
        batch_dir = renamed
    for child in sorted(batch_dir.iterdir()):
        if child.name not in BATCH_META_NAMES:
            remove_child(child)
    (batch_dir / BATCH_LEDGER_NAME).unlink(missing_ok=True)
    (batch_dir / BATCH_MANIFEST_NAME).unlink(missing_ok=True)
    batch_dir.rmdir()


def _claims_by_hard_link() -> bool:
    """普通文件是否先用硬链接占位再删源: 改名在 Windows 以外会静默覆盖已有目标, 硬链接则遇到已有目标即失败."""
    return os.name != "nt"


def _rename_exclusive(path: Path, dest: Path) -> None:
    """绝不覆盖的改名: 目标已存在抛 ``FileExistsError``. 普通文件用硬链接占位 (原子); 文件系统不支持硬链接、或是目录与符号链接时退回先查后改名.

    退回的先查后改名在 Windows 上由系统保证不覆盖; 其余系统的改名会覆盖已有的文件与空目录, 靠调用方在
    ``RecycleBatch._move_lock`` 内调用来保证同一批次里不互相覆盖 (批次目录由 Amane 独占写入, 别的写入者不存在).
    """
    if _claims_by_hard_link() and not path.is_symlink() and path.is_file():
        try:
            os.link(path, dest)
        except FileExistsError:
            raise
        except OSError:
            pass  # 文件系统不支持硬链接 (或跨卷): 退回下面的先查后改名, 由改名给出最终的错误
        else:
            try:
                path.unlink()
            except OSError:
                dest.unlink(missing_ok=True)  # 源删不掉: 撤掉刚占的位, 不留两份
                raise
            return
    if os.path.lexists(dest):
        raise FileExistsError(errno.EEXIST, "回收目录里已有同名项", str(dest))
    path.rename(dest)


def discard_if_unused(batch_dir: Path) -> None:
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
        with failures.watch("purge_log", "永久清理记录写不进"):
            trash_dir.mkdir(parents=True, exist_ok=True)
            with (trash_dir / PURGE_LOG_NAME).open("a", encoding="utf-8") as log:
                log.write(record.model_dump_json() + "\n")
    except OSError as exc:
        logger.warning("purge log append failed", trash=str(trash_dir), error=str(exc))
