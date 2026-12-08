"""重复影片的判定规则: 同一条目下, 版本相同的两个文件互为重复. 规则只在这一处."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from ..crawlers.sites.local_nfo import _parse_xml
from ..db.models import MediaFile
from ..media.nfo_backup import NfoLookup, locate_beside_video
from ..media.nfo_marks import _has_other_video, _locate_nfo
from ..parsing import ContentType, parse_file_info
from ..parsing.nfo_files import NFO_SUFFIX, is_nfo_backup, nfo_backup_path
from ..utils.path import existing_disk_path


class DuplicateVersion(StrEnum):
    """影片版本: 同一版本的文件才可能互为重复. 有码与类型未知都是普通版; 中文字幕不区分版本."""

    NORMAL = "normal"
    UNCENSORED = "uncensored"
    CRACKED = "cracked"
    LEAKED = "leaked"


class VersionSource(StrEnum):
    """版本是从哪里判出来的, 按优先级: NFO、文件自己的标记、条目类型; 都没有就是普通版."""

    NFO = "nfo"
    FILENAME = "filename"
    CONTENT_TYPE = "content_type"
    NONE = "none"


@dataclass(frozen=True)
class FileVersion:
    version: DuplicateVersion
    source: VersionSource


def _same_physical_file(left: Path, right: Path) -> bool:
    """硬链接与符号链接指向同一个文件; 任一侧读不到时按不同文件处理."""
    try:
        return (existing_disk_path(left) or left).samefile(existing_disk_path(right) or right)
    except OSError:
        return False


_PREFIX_RE = re.compile(r"^\s*(?:片商|发行商)\s*[:：]")
_NFO_KEYWORDS: tuple[tuple[DuplicateVersion, tuple[str, ...]], ...] = (
    (DuplicateVersion.LEAKED, ("流出", "leaked")),
    (DuplicateVersion.CRACKED, ("破解", "cracked")),
    (DuplicateVersion.UNCENSORED, ("无码", "無碼", "uncensored")),
)
_PRIORITY = {DuplicateVersion.LEAKED: 3, DuplicateVersion.CRACKED: 2, DuplicateVersion.UNCENSORED: 1}


def _text_version(text: str) -> DuplicateVersion | None:
    if _PREFIX_RE.match(text):
        return None
    lowered = text.casefold()
    for version, words in _NFO_KEYWORDS:
        if any(word in lowered for word in words):
            return version
    return None


def _nfo_version_of(path: Path) -> DuplicateVersion | None:
    """一份 NFO (或备份) 里 ``<tag>`` / ``<genre>`` 命中的版本, 多项命中取优先级最高的; 读不到或解析失败为 None."""
    try:
        root = _parse_xml(path.read_bytes())
    except OSError:
        return None
    if root is None:
        return None
    found = [
        v
        for element in (*root.iter("tag"), *root.iter("genre"))
        if element.text and (v := _text_version(element.text.strip())) is not None
    ]
    return max(found, key=_PRIORITY.__getitem__, default=None)


def _nfo_candidates(video: Path, trailer_pattern: str | None) -> list[Path]:
    """视频旁的 NFO 与备份 (口径同 ``nfo_marks._locate_nfo``): amane 重写 NFO 前把旧的备份为 ``.nfo.bak``, 版本可能只在备份里."""
    paths: list[Path] = []
    nfo = _locate_nfo(video, None, trailer_pattern)
    if not isinstance(nfo, NfoLookup):
        paths.append(nfo)
    backup = locate_beside_video(video, nfo_backup_path(video.with_suffix(NFO_SUFFIX)), is_nfo_backup)
    if isinstance(backup, Path) and (
        backup == nfo_backup_path(video.with_suffix(NFO_SUFFIX)) or not _has_other_video(video, trailer_pattern)
    ):
        paths.append(backup)
    return paths


def nfo_version(video: Path, trailer_pattern: str | None = None) -> DuplicateVersion | None:
    """视频旁 NFO 与 ``.nfo.bak`` 里标出的版本 (流出 > 破解 > 无码); 没有命中为 None, 任何读取 / 解析失败都不抛."""
    try:
        found = [v for path in _nfo_candidates(video, trailer_pattern) if (v := _nfo_version_of(path)) is not None]
    except OSError:
        return None
    return max(found, key=_PRIORITY.__getitem__, default=None)


def file_version(media: MediaFile, content_type: ContentType | None, trailer_pattern: str | None = None) -> FileVersion:
    """文件的版本, 取第一个命中的: NFO、文件自己的标记 (文件名 / 目录名, 与水印同源)、条目类型 (无码); 都没有为普通版.

    读 NFO 是磁盘 I/O, 调用方应在线程里跑.
    """
    if (version := nfo_version(Path(media.path), trailer_pattern)) is not None:
        return FileVersion(version, VersionSource.NFO)
    if media.mosaic is not None:
        return FileVersion(DuplicateVersion(media.mosaic.value), VersionSource.FILENAME)
    if content_type is ContentType.UNCENSORED:
        return FileVersion(DuplicateVersion.UNCENSORED, VersionSource.CONTENT_TYPE)
    return FileVersion(DuplicateVersion.NORMAL, VersionSource.NONE)


def are_duplicates(
    left: MediaFile,
    right: MediaFile,
    content_type: ContentType | None,
    trailer_patterns: Mapping[int, str] | None = None,
    left_version: FileVersion | None = None,
) -> bool:
    """两个文件是否互为重复. ``content_type`` 取自它们共同绑定的条目.

    - 绑定同一个条目.
    - 版本相同 (``file_version``: 普通 / 无码 / 破解 / 流出各算一个版本).
    - 分段相容: 分集相等, 或任一侧不分段 (整片与分段算重复, CD1 与 CD2 不算).
    - 同一物理文件 (硬链接 / 符号链接) 不算重复.

    中文字幕与分辨率不区分版本. ``trailer_patterns`` 是各库的预告片规则 (找 NFO 时用); ``left_version`` 是已算好的
    ``left`` 的版本, 反复拿一个文件对比多个候选时传入, 省得重复读 NFO.
    """
    if left.id == right.id or left.metadata_id is None or left.metadata_id != right.metadata_id:
        return False
    patterns = trailer_patterns or {}
    if left_version is None:
        left_version = file_version(left, content_type, patterns.get(left.library_id))
    if left_version.version is not file_version(right, content_type, patterns.get(right.library_id)).version:
        return False
    left_cd = parse_file_info(path=Path(left.path)).cd
    right_cd = parse_file_info(path=Path(right.path)).cd
    if left_cd is not None and right_cd is not None and left_cd != right_cd:
        return False
    return not _same_physical_file(Path(left.path), Path(right.path))
