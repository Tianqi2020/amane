"""(fork) 片源文件夹的版本: 设置 ``nfo.version_folders`` (由 ``ConfigManager`` 随设置登记进来), 没设的看文件夹名. 纯字符串判断."""

from collections.abc import Iterable
from pathlib import Path

from ..utils.path import path_is_under
from .file_info import Mosaic, folder_mosaic, name_mosaic, says_uncensored_leak

_folders: tuple[tuple[str, str], ...] = ()


def register_version_folders(rules: Iterable[tuple[str, str]]) -> None:
    """登记 ``(文件夹, 版本)``, 整个替换上一次的."""
    global _folders
    _folders = tuple((path.strip(), version) for path, version in rules if path.strip())


def folder_version(path: str | Path) -> str | None:
    """``path`` 所在文件夹标的版本: 设置里标过的优先 (多层都标了取最深的), 没标的看文件夹名; 都没有为 None."""
    hits = [(folder, version) for folder, version in _folders if path_is_under(path, folder)]
    if hits:
        return max(hits, key=lambda hit: len(Path(hit[0]).parts))[1]
    mark = folder_mosaic(Path(path).parent.parts)
    if mark is Mosaic.UNCENSORED and says_uncensored_leak(Path(path).parent):
        return mark.value
    # 文件夹名只写「无码」而文件名写着破解或流出的, 合起来就是无码破解 / 无码流出, 按文件名
    if mark is None or (mark is Mosaic.UNCENSORED and name_mosaic(Path(path).name) in (Mosaic.CRACKED, Mosaic.LEAKED)):
        return None
    return mark.value
