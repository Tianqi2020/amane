"""整理时在视频源目录里找旧刮削留下的附属资源 (线上拿不到可用资源时的回退来源).

识别顺序: 先按**源库自己的模板**渲染出来的位置 (视频按现在的位置与文件名), 再按常见命名:
``{视频名}-poster.jpg`` / ``-fanart.jpg`` / ``-thumb.jpg`` / ``-trailer.<ext>`` / ``extrafanart\\``,
以及旧刮削器 MDCx 不带前缀的 ``poster.jpg`` / ``fanart.jpg`` / ``thumb.jpg`` / ``trailer.<ext>``.
只读: 本模块不写盘; 复制由调用方经 ``library/fsops.py`` 完成.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from .. import task_issues  # (fork)
from ..enums import ActorGender
from ..media.file_type import detect_media_type, is_image_mime
from ..utils.path import path_key
from .path_templates import ResolvedPaths, resolve_companion_paths

if TYPE_CHECKING:
    from ..db.models import Library, Metadata

logger = structlog.get_logger()

IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")
TRAILER_EXTENSIONS = (".mp4", ".mkv", ".webm", ".m4v", ".mov", ".avi", ".flv", ".wmv", ".ts")
EXTRAFANART_DIRNAME = "extrafanart"

_DIGITS = re.compile(r"(\d+)")
VIDEO_EXTENSIONS = (
    ".mp4",
    ".mkv",
    ".avi",
    ".wmv",
    ".mov",
    ".m4v",
    ".ts",
    ".m2ts",
    ".mts",
    ".flv",
    ".webm",
    ".rmvb",
    ".rm",
    ".mpg",
    ".mpeg",
    ".vob",
    ".3gp",
    ".iso",
    ".strm",
)
# cd / part / pt 前必须是分隔符或数字: abcd123 与 abcd456 是两部片, ABC-123cd2 与 ABC-123 是同一部.
_SEGMENT_SUFFIX_RE = re.compile(r"(?i)(?:[-_. ](?:cd|part|pt)\d+|(?<=\d)(?:cd|part|pt)\d+|[-_. ](?:uc|ch|c|u))$")
SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".sub", ".vtt", ".idx")
_SIDECAR_SUFFIX_RE = re.compile(
    r"(?i)^(.+)-(?:poster|thumb|fanart|trailer|landscape|cover|folder|banner|logo|clearart)$"
)
# 字幕名里跟在片名后面的语言 / 属性标记 (X.chs.srt、X.zh.forced.srt): 只认这些, 剥到不剩为止.
_SUBTITLE_TAGS = frozenset(
    {
        "zh",
        "chs",
        "cht",
        "cn",
        "tw",
        "hk",
        "chi",
        "zho",
        "zh-cn",
        "zh-tw",
        "zh-hk",
        "zh-hans",
        "zh-hant",
        "sc",
        "tc",
        "ja",
        "jp",
        "jpn",
        "en",
        "eng",
        "ko",
        "kor",
        "forced",
        "sdh",
        "cc",
        "default",
        "hi",
    }
)
# 通用 NFO 名不属于某一部片.
_GENERIC_NFO_STEMS = frozenset({"movie", "folder", "tvshow", "season", "album", "artist", "index"})


def _subtitle_title_stem(stem: str) -> str:
    parts = stem.split(".")
    while len(parts) > 1 and parts[-1].lower() in _SUBTITLE_TAGS:
        parts.pop()
    return ".".join(parts)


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


def title_key(stem: str) -> str:
    """片名按番号归并后的键 (``_title_key`` 的公开入口)."""
    return _title_key(stem)


def subtitle_title_key(stem: str) -> str:
    """字幕文件主干去掉语言标记并归并后的片名键: ``X.zh.forced`` 与 ``X`` 同一部片."""
    return _title_key(_subtitle_title_stem(stem))


def _dotted(ext: str) -> str:
    ext = ext.strip().lower()
    return ext if ext.startswith(".") else f".{ext}"


def video_extension_set(configured: Iterable[str] = ()) -> frozenset[str]:
    """设置里的视频扩展名 ∪ 内置常见视频扩展名 (小写, 带点): 判断「目录里还有没有别的视频」要用并集, 设置里没列的
    格式 (``.MKV``、``.rmvb`` ...) 也是视频."""
    return frozenset({_dotted(ext) for ext in configured} | set(VIDEO_EXTENSIONS))


UNREAD_TITLES = "\x00unread"
"""(fork) 片名快照里表示「这个目录没读出来」: 不是任何片名, 有它时目录不算只有本片."""


def title_keys(
    directory: Path, video_extensions: Iterable[str] = (), subtitle_extensions: Iterable[str] = ()
) -> frozenset[str]:
    """目录里出现过的片 (按番号归并后的名字): 现有视频, 以及旧刮削留下的痕迹 -- ``X.nfo``、带前缀的
    ``X-poster`` / ``-thumb`` / ``-fanart`` / ``-trailer``、字幕 ``X.srt`` / ``X.zh.srt``. 视频被移走后
    痕迹还在, 所以后一部片不会因为目录里只剩自己而认领共用文件. (fork) 读不出抛 ``OSError``, 不当成空目录."""
    with os.scandir(directory) as entries:
        return title_keys_of(entries, video_extensions, subtitle_extensions)


def title_keys_of(
    entries: Iterable[os.DirEntry[str]],
    video_extensions: Iterable[str] = (),
    subtitle_extensions: Iterable[str] = (),
) -> frozenset[str]:
    """(fork) ``title_keys`` 的判定部分, 吃已经读出的目录项; 某一项读不出抛 ``OSError`` (不当作它不存在)."""
    exts = video_extension_set(video_extensions)
    sub_exts = {_dotted(e) for e in subtitle_extensions} | set(SUBTITLE_EXTENSIONS)
    keys: set[str] = set()
    for entry in entries:
        if not entry.is_file():
            continue
        name = Path(entry.name)
        stem, suffix = name.stem, name.suffix.lower()
        sidecar = _SIDECAR_SUFFIX_RE.match(stem)
        if sidecar is not None:
            keys.add(_title_key(sidecar.group(1)))
        elif suffix in sub_exts:
            keys.add(_title_key(_subtitle_title_stem(stem)))
        elif suffix == ".nfo" and stem.lower() in _GENERIC_NFO_STEMS:
            continue
        elif (suffix == ".nfo" or suffix in exts) and stem.lower() != "trailer":  # 无前缀 trailer.mp4 不是另一部片
            keys.add(_title_key(stem))
    return frozenset(keys)


def is_sole(keys: frozenset[str], video: Path, known: frozenset[str] = frozenset()) -> bool:
    """(fork) 目录里的片 (``keys`` 加上任务开始时的快照 ``known``) 是否只有 ``video`` 这一部."""
    own = {_title_key(video.stem)}
    return keys | known | own == own


def sole_title(
    directory: Path,
    video: Path,
    video_extensions: Iterable[str] = (),
    known: frozenset[str] = frozenset(),
    subtitle_extensions: Iterable[str] = (),
) -> bool:
    """目录里的片 (现有视频 + 旧刮削痕迹 + 任务开始时的快照 ``known``) 按番号归并后只有 ``video`` 这一部.
    读不了目录时按「不止一部」处理 (不认领共用文件), 并记下原因."""
    if not directory.is_dir():
        return False
    try:
        with os.scandir(directory) as entries:  # (fork) 只读一次: 两次读之间盘断开不能变成「只有本片」
            keys = title_keys_of(entries, video_extensions, subtitle_extensions)
    except OSError as exc:
        task_issues.warn("认领共用的旧文件 (目录读不出, 这次没认领)", directory.name, exc)
        return False
    return is_sole(keys, video, known)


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
    except FileNotFoundError:
        return []
    except OSError as exc:  # (fork) 读不出不是「没有旧图」
        task_issues.warn("找旧图 (目录读不出, 这次没用上)", directory.name, exc)
        return []
    return sorted(files, key=_natural_key)


def _templated_paths(
    video: Path,
    metadata: Metadata,
    source_library: Library | None,
    actor_genders: Mapping[str, ActorGender] | None,
) -> ResolvedPaths | None:
    """(fork) 按源库模板算旧文件应在的位置; 没有源库或模板用不了时为 None (只按常见文件名找)."""
    if source_library is None:
        return None
    try:
        return resolve_companion_paths(source_library, metadata, video, safe_dirs=None, actor_genders=actor_genders)
    except Exception as exc:  # 模板渲染失败只丢掉模板这一路, 常见命名照常找
        logger.warning("source library templates unusable for legacy assets", number=metadata.number, error=str(exc))
        task_issues.warn("找旧图 (源库模板用不了, 只按常见文件名找)", metadata.number or video.name, exc)  # (fork)
        return None


def _first_extrafanart(
    dirs: Sequence[Path], target_dir: Path | None, claimable: Callable[[Path], bool], skipped: list[str]
) -> list[Path]:
    """(fork) 依次看各剧照目录, 返回第一个认得下的目录里的图; 认不下的记进 ``skipped``."""
    seen: set[str] = set()
    for directory in dirs:
        key = path_key(directory)
        if key in seen:
            continue
        seen.add(key)
        images = _images_in(directory, target_dir)
        if not images:
            continue
        if claimable(directory):
            return images
        skipped.append(directory.name + "/")
    return []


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
    subtitle_extensions: Iterable[str] | None = None,
    actor_genders: Mapping[str, ActorGender] | None = None,
) -> LegacyAssets:
    """同步, 调用方放进线程. ``target_*`` 是新位置的路径, 与旧文件同一路径的候选被跳过.

    无前缀的名字 (``poster.jpg``、模板渲染出不含片名的路径、共用的 ``extrafanart\\``) 在一个目录放多部片时
    会被每部片认领, 所以只有该目录里按番号归并后只剩这一部片时才接受; 否则跳过并记一行日志.
    """
    directory = video.parent
    templated = _templated_paths(video, metadata, source_library, actor_genders)

    # 字幕扩展名: 调用方给的 (整理任务取库设置) 或源库的设置, 再并上内置清单.
    if subtitle_extensions is None:
        subtitle_extensions = source_library.subtitle_extensions if source_library is not None else ()
    subtitle_extensions = tuple(subtitle_extensions)
    sole_cache: dict[str, bool] = {}
    skipped_shared: list[str] = []

    def shared_ok(path: Path) -> bool:
        parent = path.parent
        key = path_key(parent)
        if key not in sole_cache:
            sole_cache[key] = sole_title(
                parent, video, video_extensions, (known_titles or {}).get(key, frozenset()), subtitle_extensions
            )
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
    assets.extrafanart = (
        _first_extrafanart(
            dirs,
            target_extrafanart_dir,
            lambda d: _names_title(d, video, metadata) or shared_ok(d),
            skipped_shared,
        )
        or assets.extrafanart
    )
    if skipped_shared:
        logger.info(
            "legacy assets skipped: source directory holds several titles",
            number=metadata.number,
            directory=str(directory),
            files=skipped_shared,
        )
    return assets


def snapshot_titles(
    directories: Iterable[Path], video_extensions: Iterable[str] = (), subtitle_extensions: Iterable[str] = ()
) -> dict[str, frozenset[str]]:
    """同步, 调用方放进线程: 每个目录里此刻的片 (见 ``title_keys``), 键是 ``path_key(目录)``.

    (fork) 读不出的目录记 ``UNREAD_TITLES``: 这次任务里不把它里面的共用文件认给任何一部片, 之后再读得出也一样
    (那时别的版本可能已经挪走)."""
    exts, sub_exts = tuple(video_extensions), tuple(subtitle_extensions)
    snapshot: dict[str, frozenset[str]] = {}
    for directory in directories:
        try:
            snapshot[path_key(directory)] = title_keys(directory, exts, sub_exts)
        except OSError as exc:
            snapshot[path_key(directory)] = frozenset({UNREAD_TITLES})
            if not isinstance(exc, FileNotFoundError):
                task_issues.warn("认领共用的旧文件 (目录读不出, 这次没认领)", directory.name, exc)
    return snapshot
