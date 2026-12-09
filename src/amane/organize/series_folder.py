"""「系列文件夹 / 番号文件夹 / 视频」布局下, 系列文件夹名与条目系列的比对规则.

比对口径比 ``template._safe`` 宽 (全半角, 大小写, 空白, 路径非法字符都忽略), 以兼容旧 MDCx 的命名.
"""

import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from ..utils.name_key import match_key
from ..utils.path import path_is_under, path_key
from .template import PATH_FIELD_ELLIPSIS

_EXEMPT_PREFIXES = ("(自定义)", "（自定义）")
_STRIPPED = re.compile(r'[\s\\/:*?"<>|]+')


def series_folder_of(video: Path, number: str, library_root: Path) -> str | None:
    """视频所在的系列文件夹名; 不是「系列 / 番号 / 视频」布局时返回 None.

    父目录名 (NFC, 忽略大小写) 须以番号开头; 祖父目录须在库根之内且不是库根本身.
    """
    parent = video.parent
    grandparent = parent.parent
    if not _nfc_fold(parent.name).startswith(_nfc_fold(number)):
        return None
    if path_key(grandparent) == path_key(library_root) or not path_is_under(grandparent, library_root):
        return None
    return grandparent.name or None


def is_exempt_folder(folder: str) -> bool:
    """以 ``(自定义)`` 开头的文件夹由用户自行命名, 不校验."""
    return folder.startswith(_EXEMPT_PREFIXES)


def folder_key(value: str) -> str:
    """比对键: NFKC, casefold, 去掉空白与路径非法字符, 去掉段尾的 ``.``."""
    folded = unicodedata.normalize("NFKC", value).casefold()
    return _STRIPPED.sub("", folded).rstrip(".")


def folder_matches(folder: str, candidates: Sequence[str | None]) -> bool:
    """文件夹名与任一非空候选一致 (``folder_key`` 或 ``match_key`` 相等). 文件夹名以 ``…`` 结尾时 (整理会截断超长字段) 按前缀比对."""
    truncated = folder.endswith(PATH_FIELD_ELLIPSIS)
    key = folder_key(folder.removesuffix(PATH_FIELD_ELLIPSIS) if truncated else folder)
    if not key:
        return False
    for candidate in candidates:
        if not candidate:
            continue
        other = folder_key(candidate)
        if not other:
            continue
        if other.startswith(key) if truncated else other == key:
            return True
        # 比对键更宽: 连字符、点、引号、各式括号的差异也算一致.
        if not truncated and match_key(candidate) == match_key(folder) != "":
            return True
    return False


def _nfc_fold(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()
