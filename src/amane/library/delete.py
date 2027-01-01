"""库内文件与目录的删除执行单元.

调用方给出目标与库根, 本模块只做磁盘操作: 不读配置, 不访问数据库,
不推导调用方未给出的路径 — 清单之外的路径一律拒绝.

边界判定使用字面路径 (``path_is_under``), 基准是调用方给出的库根, 不是当前库设置:
库内可能存在指向库外的符号链接, 解析符号链接会把库外内容纳入范围. 符号链接以外的目标
另按真实路径复核一次 (``resolved_path``): 目录链接 (Windows 的 junction 与挂载点) 在枚举与
删除里都当普通目录处理, 字面路径判定拦不到它里面指向库外的内容.
"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import structlog

from ..concurrency import stall  # (fork, Q425)
from ..utils.path import (
    existing_disk_path,
    is_name_surrogate,
    is_name_surrogate_dir,
    is_volume_mount,
    path_is_under,
    resolved_path,
)
from ..utils.settle import write_in_thread
from . import fsops
from .journal import get_journal
from .presence import RootState, confirm_missing
from .recycle import RecycleBatch, in_store, is_reparse, read_manifest, remove_batch, store_refusal, tree_size
from .rules import RESERVED_DIRNAMES, TRASH_DIRNAME, UNDO_DIRNAME

logger = structlog.get_logger()

DeleteStatus = Literal["deleted", "changed", "failed"]

# Windows 上 junction 与挂载点卷带 reparse point 标记 (同卷时设备号不变), 其他平台的 stat 没有这两个字段.
_REPARSE_POINT_ATTRIBUTE: int = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)


class _BoundaryRefusal(Exception):
    """目标跨越设备或 reparse point 边界, 或者设备无法判定."""


@dataclass(frozen=True)
class DeletedFile:
    """已从磁盘移除的普通文件. 释放空间按 ``(dev, ino)`` 归并后计算."""

    dev: int
    ino: int
    size: int
    nlink: int


EMPTY_ROOT_CODE = "empty_root"
# (fork) 空库根时「清理失效记录」同样不删, 要先放一个文件 (与 missingKept 的说法一致).
EMPTY_ROOT_HINT = "库文件夹为空（盘可能没挂上）；请先确认盘已挂上，再看里面是不是确实清空了；确实清空了的，往里放任意一个文件，再改用『清理失效记录』"


@dataclass
class DeleteOutcome:
    """单个目标的删除结果. ``changed`` 表示磁盘上已经不存在."""

    status: DeleteStatus
    error: str | None = None
    files: list[DeletedFile] = field(default_factory=list)
    trashed_bytes: int = 0
    """挪进回收目录的字节数 (可还原, 不释放空间); 永久删除的在 ``files`` 里."""
    moved: tuple[Path, Path] | None = None
    """(fork) ``(原路径, 现路径)``: 挪进回收目录或存放处的目标."""
    code: str = ""
    """(fork) 失败原因的代号, 界面按语言显示; 目前只有 ``EMPTY_ROOT_CODE``."""


@dataclass
class DeleteTally:
    """一批目标的结果计数.

    释放空间按 inode 归并: 只有当同一 inode 在执行集合内的名字数等于链接数时,
    删除才会真正释放数据 — 硬链接整理的源文件在库外, 不会被收进集合.
    """

    deleted: int = 0
    changed: int = 0
    failed: int = 0
    trashed_bytes: int = 0
    _groups: dict[tuple[int, int], list[DeletedFile]] = field(default_factory=dict, repr=False)

    def record(self, outcome: DeleteOutcome) -> None:
        match outcome.status:
            case "deleted":
                self.deleted += 1
            case "changed":
                self.changed += 1
            case "failed":
                self.failed += 1
        self.trashed_bytes += outcome.trashed_bytes
        for item in outcome.files:
            self._groups.setdefault((item.dev, item.ino), []).append(item)

    @property
    def freed_bytes(self) -> int:
        """链接数不可用 (平台给 0) 时按 1 计: 宁可把可能未释放的数据算进来, 也不要恒为 0."""
        return sum(group[0].size for group in self._groups.values() if len(group) >= _links(group[0]))

    @property
    def hardlink_items(self) -> int:
        return sum(len(group) for group in self._groups.values() if len(group) != _links(group[0]))


@dataclass(frozen=True)
class PruneResult:
    removed: int = 0
    failed: int = 0


@write_in_thread
def delete_target(
    path: Path, *, library_root: Path, batch: RecycleBatch | None = None, on_file: Callable[[], None] | None = None
) -> DeleteOutcome:
    """删除一个目标 (文件、符号链接或目录).

    库根外的一切一律拒绝, 没有例外; 库根自身与保留目录 (``.amane_trash`` / ``.amane_undo``) 自身同样拒绝.

    不永久删除: 库内目标整个同卷改名挪进回收目录的 ``batch`` (缺省取零散删除共用的批次), 可还原, 结果的释放空间
    恒为 0, 挪走的字节数记在 ``trashed_bytes``; 挪不动 (跨卷、权限、路径过长) 记失败, 不退回永久删除.
    测试模式开启时挪进存放处 (见 ``fsops``), 同样不释放空间.
    唯一的永久删除是清理回收目录与存放处里的内容 (回收站面板), 经 ``fsops.purge`` 记录.
    (fork) ``on_file`` 只用于永久删除: 数大小和删除时每个文件动手之前调一次, 抛异常就停在这个文件之前.
    """
    disk_path = existing_disk_path(path, follow_symlinks=False)
    if disk_path is None:
        # (fork) 调用方据「已不在」删库内记录, 网络盘断开时不能报成不在.
        report = confirm_missing.sync({0: str(path)}, str(library_root))
        if not report.absent:
            return DeleteOutcome(status="failed", error=f"读不到, 无法确认是否存在: {path}")
        if report.root is RootState.EMPTY:  # (fork) 挂载点没挂上时也是一个空目录
            return DeleteOutcome(status="failed", error=f"{EMPTY_ROOT_HINT}: {path}", code=EMPTY_ROOT_CODE)
        return DeleteOutcome(status="changed")

    refusal = _refuse_reason(disk_path, library_root=library_root)
    if refusal is not None:
        logger.warning("delete refused", path=str(disk_path), reason=refusal)
        return DeleteOutcome(status="failed", error=refusal)

    # 符号链接按字面路径删除链接自身, 真实路径在哪里都不影响; 其余目标按真实路径复核一次.
    # (fork) 回收目录 / 存放处里的 junction 也按链接删; 库里的仍走目录那一支 (按挂载点拒绝).
    is_link = disk_path.is_symlink() or (in_store(disk_path, library_root) and is_name_surrogate_dir(disk_path))
    if not is_link:
        resolved_refusal = _resolved_refusal(disk_path, library_root=library_root)
        if resolved_refusal is not None:
            logger.warning("delete refused", path=str(disk_path), reason=resolved_refusal)
            return DeleteOutcome(status="failed", error=resolved_refusal)

    if is_link and in_store(disk_path, library_root):  # (fork)
        try:
            refused = "target is a mount point" if is_volume_mount(disk_path) else None
        except OSError:
            refused = "cannot read the link target"
        if refused is not None:
            logger.warning("delete refused", path=str(disk_path), reason=refused)
            return DeleteOutcome(status="failed", error=f"{refused}: {disk_path}")

    store_problem = store_refusal(disk_path, library_root)
    if store_problem is not None:
        logger.warning("delete refused", path=str(disk_path), reason=store_problem)
        return DeleteOutcome(status="failed", error=store_problem)

    files: list[DeletedFile] = []
    trashed = 0
    stored: Path | None = None
    try:
        # 先判符号链接: 断链链接正是要删除的对象, 而 is_dir 会跟随目标.
        if is_link:
            stored = fsops.remove(disk_path, library_root=library_root, batch=batch)
        elif disk_path.is_dir():
            if in_store(disk_path, library_root) and not get_journal().active:
                _purge(disk_path, library_root=library_root, files=files, on_file=on_file)
            else:
                _check_tree(disk_path)
                trashed = _size_if_untracked(disk_path)
                stored = fsops.remove_tree(disk_path, library_root=library_root, batch=batch)
        elif in_store(disk_path, library_root) and not get_journal().active:
            _purge(disk_path, library_root=library_root, files=files, on_file=on_file)
        else:
            trashed = _size_if_untracked(disk_path)
            stored = fsops.remove(disk_path, library_root=library_root, batch=batch)
    except (OSError, _BoundaryRefusal) as exc:
        logger.warning("delete failed", path=str(disk_path), error=str(exc))
        return DeleteOutcome(status="failed", error=str(exc), files=files)
    moved = None if stored is None else (disk_path, stored)
    return DeleteOutcome(status="deleted", files=files, trashed_bytes=trashed, moved=moved)


def _size_if_untracked(path: Path) -> int:
    """挪进回收目录的字节数; 测试模式开启时挪进存放处, 不计 (与「释放空间恒为 0」同一口径, 不算回收目录的量)."""
    return 0 if get_journal().active else tree_size(path)


def _purge(
    path: Path, *, library_root: Path, files: list[DeletedFile], on_file: Callable[[], None] | None = None
) -> None:
    """清理回收目录里的内容 (永久删除, 经 ``fsops.purge`` 记录); 释放空间按实际删掉的文件统计."""

    def remove_any(target: Path) -> None:
        if target.is_symlink():  # (fork) 先判链接: is_dir 会跟随目标 (可能是断开的网络位置)
            _remove_file(target, files, on_file)
        elif is_name_surrogate_dir(target):  # (fork) junction 只删链接本身, 不进目标
            fsops.refuse_volume_mount(target)
            if on_file is not None:
                on_file()
            target.rmdir()
        elif target.is_dir():
            _remove_tree(target, files, on_file)
        else:
            _remove_file(target, files, on_file)

    def check_removable(target: Path) -> None:  # (fork, Q553)
        if is_reparse(target):
            fsops.refuse_mounts(target)
        elif target.is_dir():
            target_stat = target.lstat()
            if _crosses_boundary(target_stat, dev=target.parent.lstat().st_dev):
                raise _BoundaryRefusal(f"target is a mount point: {target}")
            _check_contents(target, dev=target_stat.st_dev, links_ok=True)

    def remover(target: Path) -> None:
        # 链接只删链接本身 (顺着它进去删的是别处的内容).
        if is_reparse(target):
            fsops.rmtree_nofollow(target)
        # 回收目录根下带清单的批次: 与自动清理同一套 (改名、先删内容、最后删清单), 中途失败仍能看到并重试.
        elif target.parent == library_root / TRASH_DIRNAME and read_manifest(target) is not None:
            remove_batch(target, remove_any, check_child=check_removable)
        else:
            remove_any(target)

    fsops.purge(path, library_root=library_root, reason="清理回收目录", remover=remover, record=False, on_entry=on_file)


def _links(item: DeletedFile) -> int:
    return max(item.nlink, 1)


def ancestor_dirs(path: Path, *, library_root: Path) -> list[Path]:
    """``path`` 到库根之间的祖先目录, 由深到浅.

    不含库根与保留目录; 传入路径不在库内时返回空列表 —
    剪枝只在库内进行, 库外目录不在清单的授权范围内.
    """
    if not path_is_under(path, library_root):
        return []
    reserved_roots = [library_root / name for name in RESERVED_DIRNAMES]
    out: list[Path] = []
    for parent in Path(path).parents:
        if not path_is_under(parent, library_root):
            break
        if same_path(parent, library_root) or any(same_path(parent, root) for root in reserved_roots):
            break
        out.append(parent)
    return out


@write_in_thread
def prune_empty_dirs(directories: Iterable[Path], *, library_root: Path) -> PruneResult:
    """自底向上删除已经空的目录, 只尝试传入的目录, 不向库根扩展.

    只有 ``ENOTEMPTY`` 视为「非空」并跳过: 依赖目录删除对非空目录报错来保证确实为空,
    权限、忙、只读等其余错误记入 ``failed``, 不当作「非空」静默停下.
    """
    removed = 0
    failed = 0
    reserved_roots = [library_root / name for name in RESERVED_DIRNAMES]
    candidates = sorted({Path(directory) for directory in directories}, key=_depth, reverse=True)
    for directory in candidates:
        if same_path(directory, library_root) or any(same_path(directory, root) for root in reserved_roots):
            continue
        if not path_is_under(directory, library_root):
            continue
        try:
            fsops.rmdir(directory, library_root=library_root)
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                continue
            failed += 1
            logger.warning("prune failed", path=str(directory), error=str(exc))
            continue
        removed += 1
    return PruneResult(removed=removed, failed=failed)


def _depth(path: Path) -> int:
    return len(path.parts)


def _remove_file(path: Path, files: list[DeletedFile], on_file: Callable[[], None] | None = None) -> None:
    stall.beat()  # (fork, Q425)
    if on_file is not None:  # (fork)
        on_file()
    st = path.lstat()
    path.unlink()
    files.append(DeletedFile(dev=st.st_dev, ino=st.st_ino, size=st.st_size, nlink=st.st_nlink))


def _remove_tree(target: Path, files: list[DeletedFile], on_file: Callable[[], None] | None = None) -> None:
    """删除目录内容后删除目录本身; 不跟随符号链接, 不跨越挂载点边界."""
    target_stat = target.lstat()
    parent_stat = target.parent.lstat()
    # (fork) 用这一次 lstat 再判: 前面几次查询出错时链接可能落到这里, 顺着进去删的是别处的内容
    if stat.S_ISLNK(target_stat.st_mode) or is_name_surrogate(target_stat):
        raise _BoundaryRefusal(f"target is a link: {target}")
    if _crosses_boundary(target_stat, dev=parent_stat.st_dev):
        raise _BoundaryRefusal(f"target is a mount point: {target}")
    # (fork, Q553) 先整棵过一遍: 里面有挂载点时一个也不删, 不会删到一半停下
    _check_contents(target, dev=target_stat.st_dev, links_ok=True)
    _remove_contents(target, dev=target_stat.st_dev, files=files, on_file=on_file)
    target.rmdir()


def _check_tree(target: Path) -> None:
    """``_remove_tree`` 的只读版: 同样的边界判定, 不删任何东西 (测试模式整目录改名前先过一遍)."""
    target_stat = target.lstat()
    parent_stat = target.parent.lstat()
    # (fork) 用这一次 lstat 再判: 前面几次查询出错时链接可能落到这里, 顺着进去删的是别处的内容
    if stat.S_ISLNK(target_stat.st_mode) or is_name_surrogate(target_stat):
        raise _BoundaryRefusal(f"target is a link: {target}")
    if _crosses_boundary(target_stat, dev=parent_stat.st_dev):
        raise _BoundaryRefusal(f"target is a mount point: {target}")
    _check_contents(target, dev=target_stat.st_dev)


def _check_contents(directory: Path, *, dev: int, links_ok: bool = False) -> None:
    with os.scandir(directory) as entries:
        for entry in entries:
            path = Path(entry.path)
            entry_stat = path.lstat()
            if not stat.S_ISDIR(entry_stat.st_mode):
                continue
            # (fork, Q553) ``links_ok``: 与删除同一口径, 目录链接只删链接本身 (卷挂载点除外)
            if links_ok and is_name_surrogate(entry_stat):
                fsops.refuse_volume_mount(path)
                continue
            if entry.name in RESERVED_DIRNAMES:
                raise _BoundaryRefusal(f"refuse to delete reserved subtree: {path}")
            if _crosses_boundary(entry_stat, dev=dev):
                raise _BoundaryRefusal(f"mount boundary crossed: {path}")
            _check_contents(path, dev=dev, links_ok=links_ok)


def _remove_contents(
    directory: Path, *, dev: int, files: list[DeletedFile], on_file: Callable[[], None] | None = None
) -> None:
    with os.scandir(directory) as entries:
        for entry in entries:
            stall.beat()  # (fork, Q425)
            if on_file is not None:  # (fork)
                on_file()
            path = Path(entry.path)
            # 真正的文件查询: 目录枚举顺带给出的统计在 Windows 上不含设备 / 文件编号 / 链接数.
            entry_stat = path.lstat()
            if stat.S_ISLNK(entry_stat.st_mode):
                path.unlink()
                continue
            # (fork) junction 只删链接本身, 不进目标. 用上面那次 lstat 判: 再查一次出错会让它落进递归那一支
            if stat.S_ISDIR(entry_stat.st_mode) and is_name_surrogate(entry_stat):
                fsops.refuse_volume_mount(path)
                path.rmdir()
                continue
            if stat.S_ISDIR(entry_stat.st_mode):
                if entry.name in RESERVED_DIRNAMES:
                    raise _BoundaryRefusal(f"refuse to delete reserved subtree: {path}")
                if _crosses_boundary(entry_stat, dev=dev):
                    raise _BoundaryRefusal(f"mount boundary crossed: {path}")
                _remove_contents(path, dev=dev, files=files, on_file=on_file)
                path.rmdir()
                continue
            path.unlink()
            files.append(
                DeletedFile(
                    dev=entry_stat.st_dev,
                    ino=entry_stat.st_ino,
                    size=entry_stat.st_size,
                    nlink=entry_stat.st_nlink,
                )
            )


def _is_reparse_point(st: os.stat_result) -> bool:
    attributes: int = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _REPARSE_POINT_ATTRIBUTE)


def _crosses_boundary(st: os.stat_result, *, dev: int) -> bool:
    """子项是否跨越设备或 reparse point 边界. 挂载盘断连时 lstat 先抛错, 同样记为失败."""
    return st.st_dev != dev or _is_reparse_point(st)


def _refuse_reason(target: Path, *, library_root: Path) -> str | None:
    if same_path(target, library_root):
        return f"refuse to delete library root: {target}"
    if same_path(target, library_root / TRASH_DIRNAME):
        return f"refuse to delete trash root: {target}"
    if same_path(target, library_root / UNDO_DIRNAME):
        return f"refuse to delete undo root: {target}"
    if path_is_under(target, library_root):
        return None
    return f"outside library root: {target}"


def _resolved_refusal(target: Path, *, library_root: Path) -> str | None:
    """目标的真实路径是否落在库根的真实路径内.

    字面路径在库内、真实路径在库外只可能来自路径中的目录链接: 它把路径引到别处, 而字面比较
    看不出这一点. 两侧都取真实路径比较, 库路径自身是别名时同样成立.
    """
    real_target = resolved_path(target)
    if path_is_under(real_target, resolved_path(library_root)):
        return None
    return f"resolved path outside library root: {target} -> {real_target}"


def same_path(left: Path, right: Path) -> bool:
    """字面路径是否相等. ``path_is_under`` 已比较 NFC、大小写与归一, 双向包含即相等."""
    return path_is_under(left, right) and path_is_under(right, left)
