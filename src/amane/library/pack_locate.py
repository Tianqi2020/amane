"""(fork) 弃置的包现在在哪: 先看登记位置, 没有就在当前等待上传文件夹下按文件名找.

包传到 115 后本机那份会移走; 用户取回时可能放在别的子文件夹里, 等待上传文件夹也可能换过. 按文件名找到的要再核对:
登记过大小的先比大小, 再由调用方打开包核对内容 (``accept``). 恰好一个对得上才用, 没有或不止一个都报清楚是哪个包, 不猜.
同步实现, 调用方放进线程池.
"""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from .rar import nfc

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


class PackNotFound(FileNotFoundError):
    """包不在登记位置, 等待上传文件夹下也定不出是哪一个; 文字面向用户."""


def name_key(name: str) -> str:
    return nfc(name).casefold()


def recorded_name(path: str) -> str:
    """登记路径的文件名; 登记可能来自另一个系统, 正反斜杠都当分隔符."""
    return PureWindowsPath(path).name


def list_files(root: Path) -> dict[str, list[Path]]:
    """``root`` 下全部普通文件, 按 ``name_key`` 归组; 不跟随链接, 读不到的子文件夹跳过."""
    found: dict[str, list[Path]] = {}
    for folder, _dirs, names in os.walk(root):
        for name in names:
            path = Path(folder) / name
            if not path.is_symlink():
                found.setdefault(name_key(name), []).append(path)
    return found


def of_size(paths: Sequence[Path], size: int | None) -> list[Path]:
    """``size`` 登记过时只留大小相符的."""
    kept = []
    for path in sorted(paths):
        try:
            if size is None or path.stat().st_size == size:
                kept.append(path)
        except OSError:
            continue
    return kept


def locate_pack(
    recorded: str,
    archive_root: str,
    *,
    size: int | None,
    accept: Callable[[Path], bool],
    accept_recorded: Callable[[Path], bool] | None = None,
) -> Path:
    """``recorded`` 这个包现在的位置. 登记位置上有就用它; 不给 ``accept_recorded`` 时不再核对 (解包时本来就要校验),
    给了而返回假 (放错了, 是别的片的) 就照没有处理, 到别处找."""
    path = Path(recorded)
    where = f"不在原位置 {recorded}"
    if path.is_file():
        if accept_recorded is None or accept_recorded(path):
            return path
        where = f"原位置 {recorded} 上的不是这部片的"
    name = recorded_name(recorded)
    root = Path(archive_root)
    if not archive_root or not root.is_dir():
        raise PackNotFound(f"找不到 {name}: {where}, 等待上传文件夹没有设置或不存在")
    named = list_files(root).get(name_key(name), [])
    matches = [candidate for candidate in of_size(named, size) if accept(candidate)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        listed = "; ".join(str(candidate) for candidate in matches)
        raise PackNotFound(f"{name} 在等待上传文件夹下找到 {len(matches)} 个, 请只留一个: {listed}")
    why = f"有 {len(named)} 个同名文件, 但大小或内容不是这部片的" if named else "也没有同名文件"
    raise PackNotFound(
        f"找不到 {name}: {where}, 等待上传文件夹 {archive_root} 下{why}. "
        "已经传到 115 的, 先从 115 上的 Amane 文件夹取回, 放到等待上传文件夹里 (子文件夹也行) 再试"
    )
