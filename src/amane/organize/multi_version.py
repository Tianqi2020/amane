"""(fork) 同一部片的两份文件放进同一个番号文件夹 (重复审核里选「两个都留」): 第二份按 Emby 认得的多版本写法命名,
以及同文件夹多个视频时字幕归谁. 只做字符串判断, 不碰磁盘.
"""

from collections.abc import Collection, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ..parsing import ContentType, SubtitleIndex, effective_mosaic

if TYPE_CHECKING:
    from ..db.models import MediaFile

VERSION_SEPARATOR = " - "
"""Emby 多版本: 同一文件夹里名字以文件夹 (影片) 名开头, 后接 `` - 说明``."""
_NAME_BOUNDARY = frozenset(".-_ [(")
_MOSAIC_LABELS = {"uncensored": "无码", "cracked": "破解", "leaked": "流出"}


def version_label(
    second: MediaFile, first: MediaFile, taken: Collection[str] = (), *, content_type: ContentType | None = None
) -> str:
    """第二份相对第一份看得出差别的说明 (分辨率、字幕、来源); 看不出或已被占用时用「版本N」. ``taken`` 是已被别的文件用掉的说明."""
    parts: list[str] = []
    if second.definition and second.definition != first.definition:
        parts.append(second.definition)
    if second.has_subtitle != first.has_subtitle:
        parts.append("字幕" if second.has_subtitle else "无字幕")
    mine, theirs = effective_mosaic(second.mosaic, content_type), effective_mosaic(first.mosaic, content_type)
    if mine != theirs:
        parts.append(_MOSAIC_LABELS.get(mine.value, mine.value) if mine else "有码")
    used = {t.casefold() for t in taken}
    label = " ".join(parts)
    if label and label.casefold() not in used:
        return label
    n = 2
    while (candidate := f"{label} 版本{n}".strip()).casefold() in used:
        n += 1
    return candidate


def is_version_of(stem: str, base_stem: str) -> bool:
    """``stem`` 是不是 ``base_stem`` 的某个版本名."""
    return stem.casefold().startswith((base_stem + VERSION_SEPARATOR).casefold())


def owner_stem(name: str, video_stems: Iterable[str]) -> str | None:
    """文件名以哪个视频名开头 (取最长的那个); 都不是返回 None."""
    folded = name.casefold()
    owners = [
        stem
        for stem in video_stems
        if folded.startswith(stem.casefold()) and (folded[len(stem) : len(stem) + 1] or ".") in _NAME_BOUNDARY
    ]
    return max(owners, key=len, default=None)


def drop_owned_by_others(subtitle_names: Sequence[str], video_name: str, video_names: Iterable[str]) -> list[str]:
    """去掉名字明摆着属于同文件夹另一个视频的字幕 (以那个视频名开头, 且比本视频名更贴合)."""
    mine = Path(video_name).stem
    stems = [mine, *(Path(n).stem for n in video_names)]
    return [n for n in subtitle_names if (owner := owner_stem(n, stems)) is None or owner.casefold() == mine.casefold()]


def exclusive_subtitles(
    subtitle_names: Sequence[str], video_name: str, video_names: Sequence[str], extensions: Collection[str]
) -> list[str]:
    """只属于本视频的字幕: 回收一份视频时, 别的视频也用得上的 (共用字幕) 要留下."""
    mine = Path(video_name).stem.casefold()
    others = [n for n in video_names if n.casefold() != video_name.casefold()]
    index = SubtitleIndex(subtitle_names, extensions)
    shared = {name for other in others for name in index.find(other)}
    stems = [Path(n).stem for n in (video_name, *others)]
    return [n for n in subtitle_names if (owner_stem(n, stems) or "").casefold() == mine or n not in shared]
