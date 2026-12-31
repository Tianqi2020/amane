"""数据管理用的磁盘原语: 只统计、只删条目范围内的东西, 不跟随链接."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path

from ...utils.path import is_name_surrogate_dir, path_is_under


def walk_usage(
    path: Path,
    *,
    strict: bool = False,
    on_file: Callable[[os.stat_result], None] | None = None,
    on_error: Callable[[OSError], None] | None = None,
    on_dir: Callable[[os.stat_result], None] | None = None,
) -> tuple[int, int]:
    """目录 (或单个文件) 的 (字节数, 文件数). 不跟随符号链接与目录链接.

    ``strict`` 时根目录读不开直接抛 ``OSError`` (调用方据此报该条出错); 子目录读不开一律跳过.
    (fork) ``on_file`` 拿到目录里每个计入的文件的 ``stat``, ``on_dir`` 拿到每个子目录的; ``on_error`` 拿到每个被跳过的读取错误.
    """
    if not path.is_dir() or path.is_symlink():
        st = path.lstat()
        return (st.st_size, 1) if stat.S_ISREG(st.st_mode) else (0, 0)
    size = 0
    files = 0
    stack = [os.fspath(path)]
    first = True
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        # 符号链接 (含指向目录的) 与 junction 既不跟随也不计入: 链接本身没有自己的内容,
                        # 按文件算会把链接条目 (Linux 上是目标路径的长度) 当成用量.
                        if entry.is_symlink() or entry.is_junction():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                            if on_dir is not None:  # 目录项里带的时间可能滞后, 另查一次
                                on_dir(Path(entry.path).stat(follow_symlinks=False))
                        else:
                            st = entry.stat(follow_symlinks=False)
                            if stat.S_ISREG(st.st_mode):
                                size += st.st_size
                                files += 1
                                if on_file is not None:
                                    on_file(st)
                    except OSError as exc:
                        if on_error is not None:
                            on_error(exc)
                        continue
        except OSError as exc:
            if strict and first:
                raise
            if on_error is not None:
                on_error(exc)
        first = False
    return size, files


def child_usage(path: Path, on_entry: Callable[[], None] | None = None) -> tuple[int, int, str]:
    """(fork) 目录里一项的 (字节数, 文件数, 指纹); 链接与目录链接记 0 (不顺着数).

    指纹 = 文件号、创建时间、修改时间和里面最新的修改时间: 同名同大小重建也认得出. 里面有读不出的内容时为空,
    表示无法核对. ``on_entry`` 每数到一个文件或目录调一次.
    """
    top = path.lstat()
    latest = top.st_mtime_ns
    readable = True

    def note(st: os.stat_result) -> None:
        nonlocal latest
        latest = max(latest, st.st_mtime_ns)
        if on_entry is not None:
            on_entry()

    def unreadable(_error: OSError) -> None:
        nonlocal readable
        readable = False

    size, files = 0, 0
    if not (path.is_symlink() or path.is_junction()):
        size, files = walk_usage(path, on_file=note, on_dir=note, on_error=unreadable)
    born: int = getattr(top, "st_birthtime_ns", 0)
    stamp = f"{top.st_ino}:{born}:{top.st_mtime_ns}:{latest}" if readable else ""
    return size, files, stamp


def child_usages(directory: Path) -> list[tuple[str, int, int, str]]:
    """(fork) 目录顶层每一项的 (名字, 字节数, 文件数, 指纹). 目录读不开抛 ``OSError``; 单项读不出的不列."""
    if directory.is_symlink():
        return []
    found: list[tuple[str, int, int, str]] = []
    with os.scandir(directory) as entries:
        for entry in entries:
            try:
                found.append((entry.name, *child_usage(Path(entry.path))))
            except OSError:
                continue
    return found


def files_usage(paths: list[Path]) -> tuple[int, int]:
    """若干条目 (文件或目录) 合计的 (字节数, 文件数); 不存在的跳过."""
    size = 0
    files = 0
    for path in paths:
        try:
            part_size, part_files = walk_usage(path)
        except OSError:
            continue
        size += part_size
        files += part_files
    return size, files


def remove_entry(path: Path, root: Path) -> None:
    """删除 ``root`` 之下的一个文件或目录; 路径必须字面落在 ``root`` 内且不是 ``root`` 自身.

    符号链接与目录链接只删链接自身. 失败抛 ``OSError``, 不吞.
    """
    if not path_is_under(path, root) or path_is_under(root, path):
        raise OSError(f"路径不在允许的范围内: {path}")
    if path.is_symlink():
        path.unlink()
    elif is_name_surrogate_dir(path):
        path.rmdir()
    elif path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def disk_free(path: Path) -> int | None:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return None
