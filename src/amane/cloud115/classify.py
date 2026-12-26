"""115 上每个文件的分类、番号识别与命名规则 (纯函数, 不联网).

分类只看扩展名、文件名与大小. 垃圾规则可在设置里调: 扩展名命中即算垃圾; 名字含关键词且不超过大小上限才算垃圾
(大小上限挡住名字里恰好带「社区」「论坛」之类字样的正片).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ..crawlers.parsing import NumberMatch, number_match
from ..db.repos.cloud115 import Derived, library_key
from ..parsing.file_info import parse_file_info
from .parts import own_part

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from ..config.manager import Cloud115Config
    from ..db.repos.cloud115 import FileRow

IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})
ATTACHMENT_EXTENSIONS = frozenset({".torrent", ".txt", ".nfo", ".md5", ".sfv"})
"""下载附带的种子与说明文件."""
ARCHIVE_EXTENSIONS = frozenset({".rar", ".zip", ".7z", ".tar", ".gz", ".tgz"})
_ARCHIVE_VOLUME = re.compile(r"\.(?:r\d{2,3}|\d{3}|z\d{2})$", re.IGNORECASE)
"""分卷压缩包的后续卷: ``.r00`` / ``.001`` / ``.z01``."""
_SIDE_PACK = re.compile(r"\.(?:data|internal)(?:(?:\.part\d+)?\.rar)?$", re.IGNORECASE)
_RULES_VERSION = "3"
"""改了 ``Classifier.classify`` 里写死的规则就加一, 已存的分类才会重算."""

MAX_NAME_BYTES = 255
"""115 文件名的上限 (UTF-8 字节数)."""

_COPY_SUFFIX = re.compile(r"\s*[(（]\s*\d{1,3}\s*[)）]$")
"""115 给同名文件自动加的编号: 「名字(1)」「名字（2）」, 前面可能有空格."""


class Cloud115Category(StrEnum):
    DIR = "dir"
    VIDEO = "video"
    SUBTITLE = "subtitle"
    IMAGE = "image"
    ATTACHMENT = "attachment"
    ARCHIVE = "archive"
    JUNK = "junk"
    OTHER = "other"


class JunkRule(StrEnum):
    EXTENSION = "extension"
    KEYWORD = "keyword"


@dataclass(frozen=True, slots=True)
class JunkHit:
    rule: JunkRule
    value: str
    """命中的扩展名或关键词."""


@dataclass(frozen=True, slots=True)
class Classifier:
    video_extensions: frozenset[str]
    subtitle_extensions: frozenset[str]
    junk_extensions: frozenset[str]
    junk_keywords: tuple[str, ...]
    junk_keyword_max_bytes: int

    @property
    def fingerprint(self) -> str:
        """规则的指纹: 规则变了, 已存的分类要重算."""
        text = "|".join(
            [
                _RULES_VERSION,
                ",".join(sorted(self.video_extensions)),
                ",".join(sorted(self.subtitle_extensions)),
                ",".join(sorted(self.junk_extensions)),
                ",".join(self.junk_keywords),
                str(self.junk_keyword_max_bytes),
            ]
        )
        return hashlib.sha1(text.encode("utf-8"), usedforsecurity=False).hexdigest()[:16]

    @classmethod
    def from_config(cls, cfg: Cloud115Config) -> Classifier:
        return cls(
            video_extensions=normalize_extensions(cfg.video_extensions),
            subtitle_extensions=normalize_extensions(cfg.subtitle_extensions),
            junk_extensions=normalize_extensions(cfg.junk_extensions),
            junk_keywords=tuple(word.strip() for word in cfg.junk_keywords if word.strip()),
            junk_keyword_max_bytes=cfg.junk_keyword_max_mb * 1024 * 1024,
        )

    def junk_hit(self, name: str, size: int) -> JunkHit | None:
        """判为垃圾的依据; 不是垃圾为空."""
        ext = PurePosixPath(name).suffix.lower()
        if ext in self.junk_extensions:
            return JunkHit(JunkRule.EXTENSION, ext)
        word = self.junk_keyword(name, size)
        return JunkHit(JunkRule.KEYWORD, word) if word is not None else None

    def junk_keyword(self, name: str, size: int) -> str | None:
        """命中的垃圾关键词 (超过大小上限的不算)."""
        if self.junk_keyword_max_bytes <= 0 or size > self.junk_keyword_max_bytes:
            return None
        folded = name.casefold()
        return next((word for word in self.junk_keywords if word and word.casefold() in folded), None)

    def classify(self, name: str, size: int, *, is_dir: bool) -> Cloud115Category:
        if is_dir:
            return Cloud115Category.DIR
        ext = PurePosixPath(name).suffix.lower()
        if ext in self.junk_extensions or self.junk_keyword(name, size) is not None:
            return Cloud115Category.JUNK
        if ext in self.video_extensions:
            return Cloud115Category.VIDEO
        if ext in self.subtitle_extensions:
            return Cloud115Category.SUBTITLE
        if ext in IMAGE_EXTENSIONS:
            return Cloud115Category.IMAGE
        if ext in ATTACHMENT_EXTENSIONS:
            return Cloud115Category.ATTACHMENT
        if is_side_pack(name):
            return Cloud115Category.OTHER
        if ext in ARCHIVE_EXTENSIONS or _ARCHIVE_VOLUME.search(name):
            return Cloud115Category.ARCHIVE
        return Cloud115Category.OTHER


def is_side_pack(name: str) -> bool:
    """弃置时打的包 (元数据与附加内容), 不是影片."""
    return _SIDE_PACK.search(name) is not None


def normalize_extensions(values: Collection[str]) -> frozenset[str]:
    return frozenset(v if v.startswith(".") else f".{v}" for v in (x.strip().lower() for x in values) if v.strip("."))


@dataclass(frozen=True, slots=True)
class Recognized:
    number: str | None
    source: str | None
    """``name`` (文件名) 或 ``folder`` (上级文件夹名); 没认出为空."""
    cd: int | None


def derive(classifier: Classifier, name: str, size: int, *, is_dir: bool, folders: Sequence[str]) -> Derived:
    """一项的分类与番号. 目录只认自己的名字; 垃圾不认番号."""
    category = classifier.classify(name, size, is_dir=is_dir)
    if category is Cloud115Category.JUNK:
        return Derived(category=category.value, number=None, number_from=None, cd=None)
    if is_dir:
        number = parse_file_info(text=name).number
        return Derived(category=category.value, number=number, number_from="name" if number else None, cd=None)
    found = recognize(name, folders)
    return Derived(category=category.value, number=found.number, number_from=found.source, cd=found.cd)


def recognize(name: str, folders: Sequence[str]) -> Recognized:
    """先认文件名, 认不出再从近到远认上级文件夹名. 分集号只取文件名上的. 认不出不猜 (不把原文当番号)."""
    stem = PurePosixPath(name).stem
    info = parse_file_info(text=stem)
    cd = own_part(name)  # 要看全文件夹才能定的 (``_1``、``A``) 在写索引时补 (``parts.folder_parts``)
    if info.number:
        return Recognized(info.number, "name", cd)
    for folder in reversed(folders):
        found = parse_file_info(text=folder).number
        if found:
            return Recognized(found, "folder", cd)
    return Recognized(None, None, cd)


match_key = library_key
"""番号的比对键 (与 ``javlibrary_sync.codes.fold_key``、``crawlers.parsing.fold_number`` 同口径)."""


def same_film(left: str, right: str) -> bool:
    """两个番号是否同一部片: 比对键相同, 或只有一边写了系列代码 (``300MIUM-123`` 与 ``MIUM-123``).

    一位数字开头的是番号自己的写法 (``3DSVR`` 与 ``DSVR`` 不是一个系列), 不当系列代码.
    """
    if match_key(left) == match_key(right):
        return True
    found = number_match(left, right)
    if found is NumberMatch.WITHOUT_LEADING_DIGITS:
        return any(number[:2].isdigit() for number in (left, right))
    return found is NumberMatch.EXACT


@lru_cache(maxsize=65536)
def number_prefix(number: str) -> str:
    prefix = parse_file_info(text=number).prefix
    return (prefix or number.split("-", 1)[0]).upper()


def has_copy_suffix(name: str) -> bool:
    """115 自动加编号的副本名 (「x(1).mp4」「x（2）.mp4」)."""
    return _COPY_SUFFIX.search(PurePosixPath(name).stem) is not None


def looks_truncated(name: str) -> bool:
    """115 把超长名字截断后补「..」."""
    stem = PurePosixPath(name).stem
    return stem.endswith("..") or name.endswith("..")


def archived_name(row: FileRow, number: str) -> str:
    """归档后的文件名: 照旧; 名字里认不出番号 (或认出的不是它) 时在前面补上. 补上会超过 115 的上限就照旧."""
    if row.number_from == "name" and row.number is not None and match_key(row.number) == match_key(number):
        return row.name
    if match_key(number) in match_key(row.name):
        return row.name
    name = f"{number.upper()} {row.name}"
    return name if len(name.encode()) <= MAX_NAME_BYTES else row.name
