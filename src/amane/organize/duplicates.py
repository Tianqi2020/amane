"""重复影片的判定规则: 同一条目下, 版本相同、或版本不同但内容明显不同 (实测文件时长比对) 的两个文件互为重复. 规则只在这一处.

数据来源 (用户 2026-12-19 定, 旧 NFO 不是可信来源):

* 版本标记与「特典版」标签只读 **Amane 自己写的 NFO** (成果清单里这份内容是 Amane 写入的, 或带 ``movie.nfo`` 副本标记, 判断同
  ``crawlers/sites/local_nfo.py::is_own_output``); 刮削之前就有的旧 NFO、``.nfo.bak`` 备份一律不读.
* 内容比对只用实测片长: 两个文件绑在同一个条目上, 库里网上刮到的资料对两边是同一份, 分不出差别; 演员 / 年份 / 片商不再取文件旁 NFO 的.
"""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel

from ..aggregate.special_edition import SPECIAL_EDITION_TAG
from ..crawlers.sites.local_nfo import _parse_xml, _read_limited, parse_nfo
from ..db.models import MediaFile
from ..library import outputs
from ..media.nfo_backup import NfoLookup, locate_beside_video
from ..media.nfo_marks import _has_other_video, _locate_nfo
from ..parsing import ContentType, parse_file_info
from ..parsing.nfo_files import NFO_SUFFIX, is_nfo_backup, mirror_source_name, nfo_backup_path
from ..sources.safeopen import DatabaseUnavailable
from ..utils.path import existing_disk_path


class DuplicateVersion(StrEnum):
    """影片版本: 同一版本的文件才可能互为重复. 有码与类型未知都是普通版; 中文字幕不区分版本."""

    NORMAL = "normal"
    UNCENSORED = "uncensored"
    CRACKED = "cracked"
    LEAKED = "leaked"


class VersionSource(StrEnum):
    """版本是从哪里判出来的, 按优先级: Amane 写的 NFO、文件自己的标记、条目类型; 都没有就是普通版."""

    NFO = "nfo"
    FILENAME = "filename"
    CONTENT_TYPE = "content_type"
    NONE = "none"


@dataclass(frozen=True)
class FileVersion:
    version: DuplicateVersion
    source: VersionSource
    special_edition: bool = False
    """Amane 写的 NFO 带「特典版」标签: 内容与同号普通版不同 (多出的特典影像). 只看 Amane 写的 NFO, 不影响 ``version`` (流出 / 破解 / 无码的优先级与水印照旧)."""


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


def _nfo_marks_of(path: Path) -> tuple[DuplicateVersion | None, bool]:
    """一份 NFO (或备份) 里 ``<tag>`` / ``<genre>`` 命中的 (版本, 是否特典版); 版本多项命中取优先级最高的; 读不到或解析失败为 (None, False)."""
    try:
        root = _parse_xml(path.read_bytes())
    except OSError:
        return None, False
    if root is None:
        return None, False
    elements = [element for element in (*root.iter("tag"), *root.iter("genre")) if element.text]
    found = [v for element in elements if (v := _text_version((element.text or "").strip())) is not None]
    special = any((element.text or "").strip() == SPECIAL_EDITION_TAG for element in elements)
    return max(found, key=_PRIORITY.__getitem__, default=None), special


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


def is_amane_nfo(path: Path) -> bool:
    """``path`` 这份 NFO 是不是 Amane 自己写出来的: 带 ``movie.nfo`` 副本标记, 或成果清单里该路径当前就是同哈希的 Amane 写入.

    ``.nfo.bak`` 备份一定是整理前的用户原件, 不算; 读不到、成果清单打不开都按「不是」算 (宁可不用, 也不拿旧 NFO 当依据).
    读文件是磁盘 I/O, 调用方应在线程里跑.
    """
    if is_nfo_backup(path):
        return False
    try:
        content = path.read_bytes()
    except OSError:
        return False
    if mirror_source_name(content) is not None:
        return True
    try:
        return outputs.is_recorded_file(path, hashlib.sha256(content).hexdigest())
    except DatabaseUnavailable:
        return False


def _amane_nfo_candidates(video: Path, trailer_pattern: str | None) -> list[Path]:
    """视频旁 Amane 自己写的 NFO (定位口径同 ``nfo_marks._locate_nfo``); 旧 NFO 与 ``.nfo.bak`` 不在其中."""
    nfo = _locate_nfo(video, None, trailer_pattern)
    if isinstance(nfo, NfoLookup) or not is_amane_nfo(nfo):
        return []
    return [nfo]


def nfo_marks(video: Path, trailer_pattern: str | None = None) -> tuple[DuplicateVersion | None, bool]:
    """视频旁 **Amane 写的** NFO 里标出的 (版本, 是否特典版): 版本取 流出 > 破解 > 无码, 没有命中为 None; 任何读取 / 解析失败都不抛.

    旧 NFO 和 ``.nfo.bak`` 不读 (刮削之前生成的 NFO 不是可信来源).
    """
    try:
        marks = [_nfo_marks_of(path) for path in _amane_nfo_candidates(video, trailer_pattern)]
    except OSError:
        return None, False
    found = [v for v, _ in marks if v is not None]
    return max(found, key=_PRIORITY.__getitem__, default=None), any(special for _, special in marks)


def nfo_version(video: Path, trailer_pattern: str | None = None) -> DuplicateVersion | None:
    """视频旁 Amane 写的 NFO 里标出的版本 (流出 > 破解 > 无码); 没有命中为 None, 任何读取 / 解析失败都不抛."""
    return nfo_marks(video, trailer_pattern)[0]


class NfoSummary(BaseModel, frozen=True):
    """一个文件旁 NFO 的摘要, 缺项为空 (只读展示用, 不参与重复判定)."""

    title: str | None = None
    year: int | None = None
    actors: list[str] = []
    studio: str | None = None
    publisher: str | None = None
    runtime: int | None = None
    """NFO 里写的时长, 分钟."""


_YEAR_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")


def nfo_summary(media: MediaFile, trailer_pattern: str | None = None) -> NfoSummary | None:
    """视频旁第一份能解析的 ``.nfo.bak`` 或 NFO (备份优先) 的摘要; 没有 NFO、读不到或解析失败为 None, 任何失败都不抛.

    这是**旧 NFO** 的摘要 (刮削选片线索用), 查重不再用它, 见 ``own_nfo_summary``. 读 NFO 是磁盘 I/O, 调用方应在线程里跑.
    """
    try:
        return _summary_of(media, list(reversed(_nfo_candidates(Path(media.path), trailer_pattern))))
    except OSError:
        return None


def own_nfo_summary(media: MediaFile, trailer_pattern: str | None = None) -> NfoSummary | None:
    """视频旁 Amane 自己写的 NFO 的摘要 (重复审核页展示、分别录入取年份); 没有、读不到或解析失败为 None, 任何失败都不抛.

    旧 NFO 与 ``.nfo.bak`` 不读. 读 NFO 是磁盘 I/O, 调用方应在线程里跑.
    """
    try:
        return _summary_of(media, _amane_nfo_candidates(Path(media.path), trailer_pattern))
    except OSError:
        return None


def _summary_of(media: MediaFile, candidates: list[Path]) -> NfoSummary | None:
    try:
        for path in candidates:
            read = _read_limited(path)
            parsed = parse_nfo(read[0], media.number or "") if read is not None else None
            if parsed is None:
                continue
            year = _YEAR_RE.search(parsed.release or "")
            return NfoSummary(
                title=parsed.title,
                year=int(year.group(1)) if year else None,
                actors=[actor.name for actor in parsed.actors],
                studio=parsed.studio,
                publisher=parsed.publisher,
                runtime=parsed.runtime,
            )
    except OSError, ValueError:
        return None
    return None


class ContentDifference(StrEnum):
    """两个文件内容上不符的项 (只剩实测时长: 演员 / 年份 / 片商取自文件旁 NFO, 不再比)."""

    DURATION = "duration"


DURATION_GAP_MINUTES = 10
DURATION_GAP_RATIO = 0.15
"""文件时长相差超过 ``DURATION_GAP_MINUTES`` 分钟且超过较长一方的这个比例才算不符."""


@dataclass(frozen=True)
class ContentComparison:
    differences: tuple[ContentDifference, ...] = ()

    @property
    def looks_different(self) -> bool:
        """实测时长差得太多: 多半是同番号的两部片 (时长是同号多部判断的依据, 本地 NFO 不能否定它)."""
        return ContentDifference.DURATION in self.differences


def compare_content(left_duration: float | None = None, right_duration: float | None = None) -> ContentComparison:
    """两个文件的内容是否相符, 只看实测文件时长 (秒): 两边都已知才比, 缺一边不判.

    两个文件绑在同一个条目上, 库里网上刮到的资料对两边是同一份, 比不出差别; 文件旁旧 NFO 的演员 / 年份 / 片商不是可信来源, 不比.
    """
    found: list[ContentDifference] = []
    if left_duration is not None and right_duration is not None:
        gap = abs(left_duration - right_duration) / 60
        if gap > DURATION_GAP_MINUTES and gap > max(left_duration, right_duration) / 60 * DURATION_GAP_RATIO:
            found.append(ContentDifference.DURATION)
    return ContentComparison(tuple(found))


def file_version(media: MediaFile, content_type: ContentType | None, trailer_pattern: str | None = None) -> FileVersion:
    """文件的版本, 取第一个命中的: Amane 写的 NFO、文件自己的标记 (文件名 / 目录名, 与水印同源)、条目类型 (无码); 都没有为普通版.

    读 NFO 是磁盘 I/O, 调用方应在线程里跑.
    """
    version, special = nfo_marks(Path(media.path), trailer_pattern)
    if version is not None:
        return FileVersion(version, VersionSource.NFO, special)
    if media.mosaic is not None:
        return FileVersion(DuplicateVersion(media.mosaic.value), VersionSource.FILENAME, special)
    if content_type is ContentType.UNCENSORED:
        return FileVersion(DuplicateVersion.UNCENSORED, VersionSource.CONTENT_TYPE, special)
    return FileVersion(DuplicateVersion.NORMAL, VersionSource.NONE, special)


_EDITION_GAP_MINUTES = 3.0
_EDITION_GAP_RATIO = 0.03


def _different_editions(
    left: MediaFile,
    right: MediaFile,
    left_version: FileVersion,
    right_version: FileVersion,
    *,
    both_whole_or_same_part: bool,
) -> bool:
    """两份文件是不同的内容版次: 一边 (Amane 写的) NFO 带「特典版」标签, 且带标签的那份比另一份长出 ``max(3 分, 3%)`` (较短的一份算 3%).

    NFO 没有标签不说明什么 (别的工具写的 NFO 可能本来就是特典版的内容), 所以用文件自己的事实: 特典版比同号普通版多出特典影像.
    只在两份都不分段 (或分段号相同) 时比时长: 整片对 CD1 的时长差来自分段, 不是版次, 照原规则算重复.
    任一份时长缺失、差在窗口内、或带标签的那份反而更短时判断不了, 返回 ``False``, 交回原规则 (两份都是特典版的仍算重复).
    查重发生在写 NFO 之前, 所以实际只在「库里已有的文件带标签」这个方向生效.
    """
    if left_version.special_edition == right_version.special_edition or not both_whole_or_same_part:
        return False
    if not left.duration or not right.duration:
        return False
    special, plain = (left, right) if left_version.special_edition else (right, left)
    assert special.duration is not None and plain.duration is not None
    gap = special.duration - plain.duration
    return gap > max(_EDITION_GAP_MINUTES * 60.0, plain.duration * _EDITION_GAP_RATIO)


def are_duplicates(
    left: MediaFile,
    right: MediaFile,
    content_type: ContentType | None,
    trailer_patterns: Mapping[int, str] | None = None,
    left_version: FileVersion | None = None,
    *,
    unbound_by_number: bool = False,
) -> bool:
    """两个文件是否互为重复. ``content_type`` 取自它们共同绑定的条目.

    - 绑定同一个条目. ``unbound_by_number`` 为真时 (扫描阶段的提醒, 文件多半还没刮削): 两边都已绑定仍须同一条目,
      任一边还没绑定则按 ``number`` 相同 (忽略大小写) 算.
    - 一边 Amane 写的 NFO 带「特典版」标签、另一边没有, 两份都不分段 (或分段号相同), 且带标签的那份比另一份长出 ``max(3 分, 3%)``:
      是不同的内容版次, 不算重复. 时长缺失、差在窗口内、带标签的更短、整片对分段时判断不了, 照下面的规则走.
    - 版本相同 (``file_version``: 普通 / 无码 / 破解 / 流出各算一个版本, 版本标记只读 Amane 写的 NFO); 版本不同时, 实测时长差得很多
      (``compare_content(...).looks_different``) 也算, 交给人工二次确认. 旧 NFO 与 ``.nfo.bak`` 不参与.
    - 分段相容: 分集相等, 或任一侧不分段 (整片与分段算重复, CD1 与 CD2 不算).
    - 同一物理文件 (硬链接 / 符号链接) 不算重复.

    中文字幕与分辨率不区分版本. ``trailer_patterns`` 是各库的预告片规则 (找 NFO 时用); ``left_version`` 是已算好的
    ``left`` 的版本, 反复拿一个文件对比多个候选时传入, 省得重复读 NFO.
    """
    if left.id == right.id:
        return False
    if left.metadata_id is not None and right.metadata_id is not None:
        if left.metadata_id != right.metadata_id:
            return False
    elif not (unbound_by_number and left.number and right.number and left.number.upper() == right.number.upper()):
        return False
    left_cd = parse_file_info(path=Path(left.path)).cd
    right_cd = parse_file_info(path=Path(right.path)).cd
    if left_cd is not None and right_cd is not None and left_cd != right_cd:
        return False
    if _same_physical_file(Path(left.path), Path(right.path)):
        return False
    patterns = trailer_patterns or {}
    if left_version is None:
        left_version = file_version(left, content_type, patterns.get(left.library_id))
    right_version = file_version(right, content_type, patterns.get(right.library_id))
    if _different_editions(left, right, left_version, right_version, both_whole_or_same_part=left_cd == right_cd):
        return False
    if left_version.version is right_version.version:
        return True
    return compare_content(left.duration, right.duration).looks_different
