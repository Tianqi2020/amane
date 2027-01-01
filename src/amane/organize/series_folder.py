"""「系列文件夹 / 番号文件夹 / 视频」布局下, 系列文件夹名与条目系列的比对规则.

比对口径比 ``template._safe`` 宽 (全半角, 大小写, 空白, 路径非法字符都忽略), 以兼容旧 MDCx 的命名.
"""

import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from ..aggregate.unmask import MASK_CHARS  # (fork) 打码还原认的打码字符 (●○〇◯■□◎ 等), 不另写一份
from ..utils.name_key import match_key
from ..utils.path import path_is_under, path_key
from .template import PATH_FIELD_ELLIPSIS

_EXEMPT_PREFIXES = ("(自定义)", "（自定义）")
_MIN_PLAIN_CHARS = 2
_STRIPPED = re.compile(r'[\s\\/:*?"<>|]+')
_MIN_BARE_CHARS = 4
"""只差标点 / 符号时, 剩下的字至少这么多个才算一致."""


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
    """以 ``(自定义)`` 开头的文件夹由用户自行命名, 不校验 (清单 R-95)."""
    return folder.startswith(_EXEMPT_PREFIXES)


def folder_key(value: str) -> str:
    """比对键: NFKC, casefold, 去掉空白与路径非法字符, 去掉段尾的 ``.``."""
    folded = unicodedata.normalize("NFKC", value).casefold()
    return _STRIPPED.sub("", folded).rstrip(".")


def _bare_key(value: str) -> str:
    """只剩字母、数字 (汉字、假名、长音都算): 去掉标点、符号、空白和打码字 (``MASK_CHARS`` 里有按 Unicode 算字母 / 数字的)."""
    folded = unicodedata.normalize("NFKC", value).casefold()
    return "".join(ch for ch in folded if ch not in MASK_CHARS and unicodedata.category(ch)[0] in "LNM")


def _wildcard_matches(key: str, other: str, *, prefix: bool) -> bool:
    """(12-21 审计 O1, 用户 12-10「打码还原通配一致」) 文件夹名比对键 ``key`` 里的打码字是单字通配, 其余字符须与 ``other`` 逐字一致.

    旧 MDCx 的文件夹是和谐写法 (``チ●ポ``), 项目已还原成完整系列名 (``チンポ``): 只差打码处, 整理后文件夹会改成新系列名, 不丢信息.
    打码字太多 (一半以上或不足两个明字) 的名字不当通配, 免得几乎什么系列名都对得上; 只看文件夹名一侧, 别的差异 (标点、用字) 仍要确认.
    """
    masks = sum(ch in MASK_CHARS for ch in key)
    if not masks or len(key) - masks < _MIN_PLAIN_CHARS or masks > len(key) - masks:
        return False
    if len(other) < len(key) or (not prefix and len(other) != len(key)):
        return False
    return all(k in MASK_CHARS or k == o for k, o in zip(key, other, strict=False))


def folder_matches(folder: str, candidates: Sequence[str | None]) -> bool:
    """文件夹名与任一非空候选一致 (``folder_key`` 或 ``match_key`` 相等, 或去掉标点符号后剩下不少于 4 个字且全同). 文件夹名以 ``…`` 结尾时 (整理会截断超长字段) 按前缀比对."""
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
        if _wildcard_matches(key, other, prefix=truncated):
            return True
        # (fork) 只差标点、符号、空白或打码字: 整理后本来就改用系列名建文件夹, 不丢信息. 要求剩下的字整个相同 (不是前缀), 截断名的前缀比对因此不受影响; 名字本身以「…」结尾的系列只差引号时也认得出.
        if len(bare := _bare_key(folder)) >= _MIN_BARE_CHARS and bare == _bare_key(candidate):
            return True
    return False


def _nfc_fold(value: str) -> str:
    return unicodedata.normalize("NFC", value).casefold()
