"""整理时在视频源目录里找旧刮削留下的附属资源 (线上拿不到可用资源时的回退来源).

识别顺序: 先按**源库自己的模板**渲染出来的位置 (视频按现在的位置与文件名), 再按常见命名:
``{视频名}-poster.jpg`` / ``-fanart.jpg`` / ``-thumb.jpg`` / ``-trailer.<ext>`` / ``extrafanart\\``,
以及旧刮削器 MDCx 不带前缀的 ``poster.jpg`` / ``fanart.jpg`` / ``thumb.jpg`` / ``trailer.<ext>``.
只读: 本模块不写盘; 复制由调用方经 ``library/fsops.py`` 完成.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..utils.path import path_key
from .path_templates import resolve_companion_paths

if TYPE_CHECKING:
    from ..db.models import Library, Metadata

logger = structlog.get_logger()

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
TRAILER_EXTENSIONS = (".mp4", ".mkv", ".webm", ".m4v", ".mov", ".avi", ".flv", ".wmv", ".ts")
EXTRAFANART_DIRNAME = "extrafanart"

_DIGITS = re.compile(r"(\d+)")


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


def _first_file(candidates: Iterable[Path], exclude: Path | None) -> Path | None:
    """候选里第一个非空文件; 与 ``exclude`` 是同一路径的跳过 (原地整理时不拿自己当旧资源)."""
    skip = path_key(exclude) if exclude is not None else None
    for candidate in candidates:
        if skip is not None and path_key(candidate) == skip:
            continue
        if _is_file(candidate):
            return candidate
    return None


def _with_extensions(directory: Path, stems: Sequence[str], extensions: Sequence[str]) -> list[Path]:
    return [directory / f"{stem}{ext}" for stem in stems for ext in extensions]


def _stems(video: Path, metadata: Metadata, suffix: str) -> list[str]:
    """``{视频名}-poster`` 与 ``{番号}-poster``, 以及无前缀的 ``poster``."""
    prefixes = [video.stem]
    if metadata.number and metadata.number != video.stem:
        prefixes.append(metadata.number)
    return [f"{prefix}-{suffix}" for prefix in prefixes] + [suffix]


def _images_in(directory: Path, exclude_dir: Path | None) -> list[Path]:
    if exclude_dir is not None and path_key(directory) == path_key(exclude_dir):
        return []
    try:
        if not directory.is_dir():
            return []
        files = [p for p in directory.iterdir() if p.suffix.lower() in IMAGE_EXTENSIONS and _is_file(p)]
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
) -> LegacyAssets:
    """同步, 调用方放进线程. ``target_*`` 是新位置的路径, 与旧文件同一路径的候选被跳过."""
    directory = video.parent
    templated = None
    if source_library is not None:
        try:
            templated = resolve_companion_paths(source_library, metadata, video, safe_dirs=None)
        except Exception as exc:  # 模板渲染失败只丢掉模板这一路, 常见命名照常找
            logger.warning("source library templates unusable for legacy assets", error=str(exc))

    def candidates(kind: str, templated_path: Path | None, extensions: Sequence[str]) -> list[Path]:
        found = [templated_path] if templated_path is not None else []
        return found + _with_extensions(directory, _stems(video, metadata, kind), extensions)

    assets = LegacyAssets(
        thumb=_first_file(candidates("thumb", templated.thumb if templated else None, IMAGE_EXTENSIONS), target_thumb),
        poster=_first_file(
            candidates("poster", templated.poster if templated else None, IMAGE_EXTENSIONS), target_poster
        ),
        fanart=_first_file(
            candidates("fanart", templated.fanart if templated else None, IMAGE_EXTENSIONS), target_fanart
        ),
        trailer=_first_file(
            candidates("trailer", templated.trailer if templated else None, TRAILER_EXTENSIONS), target_trailer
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
        if images:
            assets.extrafanart = images
            break
    return assets
