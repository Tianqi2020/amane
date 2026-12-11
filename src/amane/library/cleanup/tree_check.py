"""预览与执行之间的复核: 清单里的文件与目录有没有被动过.

预览时给每个文件条目记大小与修改时间, 给每个目录条目记一份内容快照; 执行前按同一口径复核.
目录的口径与「整目录删除」的独占判定 (``footprint.py``) 一致: 出现影片文件、下载进行中的文件、
目录链接 (Windows 的 junction 与挂载点)、预览时不在的新内容, 都不再成立.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Collection
from pathlib import Path

from ...utils.path import is_name_surrogate
from ..rules import is_archive, is_download_in_progress

type SnapshotItem = tuple[str, int, int, int]
"""(相对路径, 大小, 修改时间 ns, 文件 id). 目录的相对路径以 ``/`` 结尾, 链接以 ``@`` 结尾, 它们的大小、时间与 id 为 0."""

MAX_SNAPSHOT_ITEMS = 20000
"""目录快照的条数上限; 超过时不记快照, 复核只按规则 (无影片、无下载中文件、无链接) 判断, 不比对新增内容."""


class SnapshotUnreadable(OSError):
    """预览时目录里有读不到的地方 (权限、占用、盘掉线): 拿不到快照, 不能当作「没有快照」放行整目录删除."""


def snapshot_tree(root: Path) -> tuple[SnapshotItem, ...] | None:
    """目录整棵子树的快照; 超过上限时返回 None (复核只按规则判断); 读不到抛 ``SnapshotUnreadable``. 不跟随链接."""
    items: list[SnapshotItem] = []
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        directory, prefix = stack.pop()
        try:
            with os.scandir(directory) as scanned:
                children = list(scanned)
        except OSError as exc:
            raise SnapshotUnreadable(f"目录读不到: {directory}: {exc}") from exc
        for child in children:
            rel = f"{prefix}{child.name}"
            try:
                st = Path(child.path).lstat()
            except OSError as exc:
                raise SnapshotUnreadable(f"子项读不到: {child.path}: {exc}") from exc
            if stat.S_ISLNK(st.st_mode) or (stat.S_ISDIR(st.st_mode) and is_name_surrogate(st)):
                items.append((f"{rel}@", 0, 0, 0))
            elif stat.S_ISDIR(st.st_mode):
                items.append((f"{rel}/", 0, 0, 0))
                stack.append((Path(child.path), f"{rel}/"))
            else:
                items.append((rel, st.st_size, st.st_mtime_ns, st.st_ino))
            if len(items) > MAX_SNAPSHOT_ITEMS:
                return None
    return tuple(items)


def file_refusal(path: Path, *, size: int | None, mtime_ns: int | None, ino: int | None = None) -> str | None:
    """文件在预览之后变了 (大小、修改时间或文件 id) 时返回原因. 预览时没记 (``None``) 或文件已不在则不判.

    文件 id (``st_ino``, Windows 上是文件 ID) 能认出「同名同大小同时间但已被换成另一个文件」; 预览时没记 id 则不比.
    """
    if size is None or mtime_ns is None:
        return None
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"文件无法读取: {exc}"
    if stat.S_ISLNK(st.st_mode) or stat.S_ISDIR(st.st_mode):
        return "条目的类型变了"
    if st.st_size != size or st.st_mtime_ns != mtime_ns:
        return "文件在预览之后被改动过 (大小或修改时间不同)"
    if ino is not None and st.st_ino != ino:
        return "文件在预览之后被换成了另一个文件 (文件 ID 不同)"
    return None


def tree_refusal(
    root: Path,
    *,
    snapshot: tuple[SnapshotItem, ...] | None,
    film_extensions: Collection[str],
) -> str | None:
    """目录整棵子树的复核; 通过返回 None. 目录已不在磁盘上不算拒绝 (交给执行侧按「已不存在」记账)."""
    try:
        top = root.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"目录无法读取: {exc}"
    if stat.S_ISLNK(top.st_mode) or is_name_surrogate(top):
        return "条目变成了目录链接"
    known = {item[0]: item for item in snapshot} if snapshot is not None else None
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        directory, prefix = stack.pop()
        try:
            with os.scandir(directory) as scanned:
                children = list(scanned)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return f"目录无法读取: {exc}"
        for child in children:
            path = Path(child.path)
            rel = f"{prefix}{child.name}"
            try:
                st = path.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                return f"子项无法读取: {exc}"
            if stat.S_ISDIR(st.st_mode):
                if is_name_surrogate(st):
                    return f"目录里出现了目录链接: {rel}"
                if known is not None and f"{rel}/" not in known:
                    return f"目录里出现了预览时没有的新内容: {rel}"
                stack.append((path, f"{rel}/"))
                continue
            if stat.S_ISLNK(st.st_mode):
                if path.is_dir():
                    return f"目录里出现了目录链接: {rel}"
                if known is not None and f"{rel}@" not in known:
                    return f"目录里出现了预览时没有的新内容: {rel}"
                continue
            if is_download_in_progress(path):
                return f"目录里出现了下载进行中的文件: {rel}"
            if is_archive(path):
                return f"目录里出现了压缩包: {rel}"
            if path.suffix.lower() in film_extensions:
                return f"目录里出现了影片文件: {rel}"
            if known is None:
                continue
            item = known.get(rel)
            if item is None:
                return f"目录里出现了预览时没有的新文件: {rel}"
            if (item[1], item[2]) != (st.st_size, st.st_mtime_ns):
                return f"目录里的文件在预览之后被改动过: {rel}"
            if item[3] != st.st_ino:
                return f"目录里的文件在预览之后被换成了另一个文件: {rel}"
    return None
