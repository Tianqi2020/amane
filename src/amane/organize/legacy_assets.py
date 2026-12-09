"""整理时在视频源目录里找旧刮削留下的附属资源 (线上拿不到可用资源时的回退来源).

识别顺序: 先按**源库自己的模板**渲染出来的位置 (视频按现在的位置与文件名), 再按常见命名:
``{视频名}-poster.jpg`` / ``-fanart.jpg`` / ``-thumb.jpg`` / ``-trailer.<ext>`` / ``extrafanart\\``,
以及旧刮削器 MDCx 不带前缀的 ``poster.jpg`` / ``fanart.jpg`` / ``thumb.jpg`` / ``trailer.<ext>``.
只读: 本模块不写盘; 复制由调用方经 ``library/fsops.py`` 完成.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..media.file_type import detect_media_type, is_image_mime
from ..utils.path import path_key
from .path_templates import resolve_companion_paths

if TYPE_CHECKING:
    from ..db.models import Library, Metadata

logger = structlog.get_logger()

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
TRAILER_EXTENSIONS = (".mp4", ".mkv", ".webm", ".m4v", ".mov", ".avi", ".flv", ".wmv", ".ts")
EXTRAFANART_DIRNAME = "extrafanart"

_DIGITS = re.compile(r"(\d+)")
VIDEO_EXTENSIONS = (".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".flv", ".webm", ".rmvb", ".iso", ".strm")
# cd / part / pt 前必须是分隔符或数字: abcd123 与 abcd456 是两部片, ABC-123cd2 与 ABC-123 是同一部.
_SEGMENT_SUFFIX_RE = re.compile(r"(?i)(?:[-_. ](?:cd|part|pt)\d+|(?<=\d)(?:cd|part|pt)\d+|[-_. ](?:uc|ch|c|u))$")
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx")
_SIDECAR_SUFFIX_RE = re.compile(
    r"(?i)^(.+)-(?:poster|thumb|fanart|trailer|landscape|cover|folder|banner|logo|clearart)$"
)
_SUBTITLE_LANG_RE = re.compile(r"(?i)\.[a-z]{2,8}(?:-[a-z]{2,4})?$")


@dataclass(frozen=True)
class LegacyContext:
    """整理任务级的上下文: 扫描设置里的视频扩展名, 与任务开始时 (移动任何视频之前) 各源目录里的片数快照."""

    video_extensions: frozenset[str] = frozenset()
    known_titles: Mapping[str, frozenset[str]] = field(default_factory=dict)


@dataclass
class LegacyAssets:
    """源目录里找到的旧资源; 找不到的类别为 None / 空."""

    thumb: Path | None = None
    poster: Path | None = None
    fanart: Path | None = None
    trailer: Path | None = None
    extrafanart: list[Path] = field(default_factory=list)


def _natural_key(path: Path) -> list[object]:
    return [int(part) if part.isdigit() else part.lower() for part in _DIGITS.split(path.name)]


def _is_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _is_image_file(path: Path) -> bool:
    try:
        return not path.name.startswith(".") and _is_file(path) and is_image_mime(detect_media_type(path))
    except OSError:
        return False


def _first_file(candidates: Iterable[Path], exclude: Path | None, *, image: bool = False) -> Path | None:
    """候选里第一个非空文件; 与 ``exclude`` 是同一路径的跳过 (原地整理时不拿自己当旧资源)."""
    skip = path_key(exclude) if exclude is not None else None
    for candidate in candidates:
        if skip is not None and path_key(candidate) == skip:
            continue
        if _is_image_file(candidate) if image else _is_file(candidate):
            return candidate
    return None


def _with_extensions(directory: Path, stems: Sequence[str], extensions: Sequence[str]) -> list[Path]:
    return [directory / f"{stem}{ext}" for stem in stems for ext in extensions]


def _stems(video: Path, metadata: Metadata, suffix: str) -> list[str]:
    """带视频名 / 番号前缀的名字 ``{视频名}-poster`` 与 ``{番号}-poster``: 只属于这一部片."""
    prefixes = [video.stem]
    if metadata.number and metadata.number != video.stem:
        prefixes.append(metadata.number)
    return [f"{prefix}-{suffix}" for prefix in prefixes]


def _title_key(stem: str) -> str:
    """分段后缀 (-CD1 / -C / -U / -UC ...) 去掉后的小写名, 用来把同一部片的几个分段并成一部."""
    previous = None
    key = stem.strip().lower()
    while key != previous:
        previous = key
        key = _SEGMENT_SUFFIX_RE.sub("", key)
    return key


def title_keys(directory: Path, video_extensions: Iterable[str] = ()) -> frozenset[str]:
    """目录里出现过的片 (按番号归并后的名字): 现有视频, 以及旧刮削留下的痕迹 -- ``X.nfo``、带前缀的
    ``X-poster`` / ``-thumb`` / ``-fanart`` / ``-trailer``、字幕 ``X.srt`` / ``X.zh.srt``. 视频被移走后
    痕迹还在, 所以后一部片不会因为目录里只剩自己而认领共用文件. 读不了目录时返回空集合."""
    exts = {e.lower() for e in video_extensions} | set(VIDEO_EXTENSIONS)
    keys: set[str] = set()
    try:
        for entry in directory.iterdir():
            if not entry.is_file():
                continue
            stem, suffix = entry.stem, entry.suffix.lower()
            sidecar = _SIDECAR_SUFFIX_RE.match(stem)
            if sidecar is not None:
                keys.add(_title_key(sidecar.group(1)))
            elif suffix in SUBTITLE_EXTENSIONS:
                keys.add(_title_key(_SUBTITLE_LANG_RE.sub("", stem)))
                keys.add(_title_key(stem))
            elif (suffix == ".nfo" or suffix in exts) and stem.lower() != "trailer":  # 无前缀 trailer.mp4 不是另一部片
                keys.add(_title_key(stem))
    except OSError:
        return frozenset()
    return frozenset(keys)


def sole_title(
    directory: Path,
    video: Path,
    video_extensions: Iterable[str] = (),
    known: frozenset[str] = frozenset(),
) -> bool:
    """目录里的片 (现有视频 + 旧刮削痕迹 + 任务开始时的快照 ``known``) 按番号归并后只有 ``video`` 这一部.
    读不了目录时按「不止一部」处理 (不认领共用文件)."""
    if not directory.is_dir():
        return False
    try:
        next(directory.iterdir(), None)
    except OSError:
        return False
    return (title_keys(directory, video_extensions) | known | {_title_key(video.stem)}) == {_title_key(video.stem)}


def _names_title(path: Path, video: Path, metadata: Metadata) -> bool:
    """文件 / 目录名里带着这部片的视频名或番号, 即只属于它."""
    name = path.name.lower()
    needles = [video.stem.lower(), _title_key(video.stem)]
    if metadata.number:
        needles.append(metadata.number.lower())
    return any(
        needle and re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", name) is not None for needle in needles
    )


def _images_in(directory: Path, exclude_dir: Path | None) -> list[Path]:
    if exclude_dir is not None and path_key(directory) == path_key(exclude_dir):
        return []
    try:
        if not directory.is_dir():
            return []
        files = [p for p in directory.iterdir() if p.suffix.lower() in IMAGE_EXTENSIONS and _is_image_file(p)]
    except OSError:
        return []
    return sorted(files, key=_natural_key)


def find_legacy_assets(
    video: Path,
    metadata: Metadata,
    source_library: Library | None,
    *,
    target_thumb: Path | None = None,
    target_poster: Path | None = None,
    target_fanart: Path | None = None,
    target_trailer: Path | None = None,
    target_extrafanart_dir: Path | None = None,
    video_extensions: Iterable[str] = (),
    known_titles: Mapping[str, frozenset[str]] | None = None,
) -> LegacyAssets:
    """同步, 调用方放进线程. ``target_*`` 是新位置的路径, 与旧文件同一路径的候选被跳过.

    无前缀的名字 (``poster.jpg``、模板渲染出不含片名的路径、共用的 ``extrafanart\\``) 在一个目录放多部片时
    会被每部片认领, 所以只有该目录里按番号归并后只剩这一部片时才接受; 否则跳过并记一行日志.
    """
    directory = video.parent
    templated = None
    if source_library is not None:
        try:
            templated = resolve_companion_paths(source_library, metadata, video, safe_dirs=None)
        except Exception as exc:  # 模板渲染失败只丢掉模板这一路, 常见命名照常找
            logger.warning("source library templates unusable for legacy assets", error=str(exc))

    sole_cache: dict[str, bool] = {}
    skipped_shared: list[str] = []

    def shared_ok(path: Path) -> bool:
        parent = path.parent
        key = path_key(parent)
        if key not in sole_cache:
            sole_cache[key] = sole_title(parent, video, video_extensions, (known_titles or {}).get(key, frozenset()))
        return sole_cache[key]

    def candidates(kind: str, templated_path: Path | None, extensions: Sequence[str], *, image: bool) -> list[Path]:
        found: list[Path] = []
        if templated_path is not None:
            found.append(templated_path)
        found += _with_extensions(directory, _stems(video, metadata, kind), extensions)
        found += _with_extensions(directory, [kind], extensions)  # 无前缀 (MDCx)
        accepted: list[Path] = []
        for candidate in found:
            if _names_title(candidate, video, metadata) or shared_ok(candidate):
                accepted.append(candidate)
            elif _is_image_file(candidate) if image else _is_file(candidate):
                skipped_shared.append(candidate.name)
        return accepted

    assets = LegacyAssets(
        thumb=_first_file(
            candidates("thumb", templated.thumb if templated else None, IMAGE_EXTENSIONS, image=True),
            target_thumb,
            image=True,
        ),
        poster=_first_file(
            candidates("poster", templated.poster if templated else None, IMAGE_EXTENSIONS, image=True),
            target_poster,
            image=True,
        ),
        fanart=_first_file(
            candidates("fanart", templated.fanart if templated else None, IMAGE_EXTENSIONS, image=True),
            target_fanart,
            image=True,
        ),
        trailer=_first_file(
            candidates("trailer", templated.trailer if templated else None, TRAILER_EXTENSIONS, image=False),
            target_trailer,
        ),
    )
    dirs = ([templated.extrafanart_dir] if templated is not None else []) + [directory / EXTRAFANART_DIRNAME]
    seen: set[str] = set()
    for candidate_dir in dirs:
        key = path_key(candidate_dir)
        if key in seen:
            continue
        seen.add(key)
        images = _images_in(candidate_dir, target_extrafanart_dir)
        if not images:
            continue
        if _names_title(candidate_dir, video, metadata) or shared_ok(candidate_dir):
            assets.extrafanart = images
            break
        skipped_shared.append(candidate_dir.name + "/")
    if skipped_shared:
        logger.info(
            "legacy assets skipped: source directory holds several titles",
            number=metadata.number,
            directory=str(directory),
            files=skipped_shared,
        )
    return assets


def snapshot_titles(directories: Iterable[Path], video_extensions: Iterable[str] = ()) -> dict[str, frozenset[str]]:
    """同步, 调用方放进线程: 每个目录里此刻的片 (见 ``title_keys``), 键是 ``path_key(目录)``."""
    exts = tuple(video_extensions)
    return {path_key(d): title_keys(d, exts) for d in directories}
