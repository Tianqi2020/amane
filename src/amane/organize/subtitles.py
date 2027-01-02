from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..enums import ActorGender, MoveMode
from ..library.rules import MEDIA_EXTENSIONS
from ..parsing import FileInfo, SubtitleIndex
from ..utils.threads import in_thread, read_in_thread
from .file import PlaceOutcome, execute_organize
from .multi_version import drop_owned_by_others
from .path_templates import LEGACY_SUBTITLE_TEMPLATE_DEFAULT, resolve_subtitle_path

if TYPE_CHECKING:
    from ..db.models import Library, Metadata

logger = structlog.get_logger()


@read_in_thread
def discover_subtitles(video_path: Path, extensions: Sequence[str]) -> list[Path]:
    """视频同层 (不递归) 的关联字幕; 空扩展名列表不发现.

    判定见 `parsing.file_info.SubtitleIndex`, 与中字标记同源. 字幕只解析文件名 (`text=` 入参),
    否则 `chs.srt` 会被当成番号. 多个字幕全部返回, 不挑主字幕.
    """
    exts = {e.lower() for e in extensions}
    if not exts:
        return []
    parent = video_path.parent
    if not parent.is_dir():
        return []

    siblings = [child for child in parent.iterdir() if child.is_file()]
    matched = SubtitleIndex([child.name for child in siblings], exts).find(video_path)
    # (fork) 同文件夹多个视频 (两个都留的两个版本): 名字明摆着属于另一个视频的字幕不带走.
    matched = drop_owned_by_others(
        matched, video_path.name, [c.name for c in siblings if c.suffix.lower() in MEDIA_EXTENSIONS]
    )
    found = [parent / name for name in matched]
    found.sort(key=lambda p: p.name.casefold())
    return found


@dataclass(frozen=True, slots=True)
class SubtitleConflict:
    """一条未落盘的字幕: 源路径 + 被占用的目标路径."""

    source: Path
    target: Path


@dataclass(frozen=True, slots=True)
class SubtitleFailure:
    """(fork) 一条落盘出错的字幕: 源路径、目标路径与原因."""

    source: Path
    target: Path
    error: str


@in_thread
def place_subtitles(
    sources: Sequence[Path],
    video_source: Path,
    video_dest: Path,
    library: Library,
    metadata: Metadata,
    file_info: FileInfo,
    mode: MoveMode,
    safe_dirs: Sequence[Path] | None,
    link_dir: Path | None = None,
    link_name: str | None = None,
    actor_genders: Mapping[str, ActorGender] | None = None,
    failed: list[SubtitleFailure] | None = None,  # (fork)
) -> list[SubtitleConflict]:
    """失败与冲突不抛异常; 返回被占用而跳过的字幕源与其目标.

    (fork) 落盘出错的追加进 ``failed``, 由调用方记进任务结果与告警栏.
    """
    conflicted: list[SubtitleConflict] = []
    planned: set[str] = set()  # (fork) 本批已定下的目标 (不分大小写)

    def render(sub: Path, template: str | None = None) -> Path:
        return resolve_subtitle_path(
            library,
            metadata,
            sub,
            video_dir=video_dest.parent,
            link_dir=link_dir,
            video_name=video_dest.stem,
            video_dest=video_dest,
            link_name=link_name,
            source_path=video_source,
            file_info=file_info,
            safe_dirs=safe_dirs,
            actor_genders=actor_genders,
            template=template,  # (fork)
        )

    for sub in sources:  # (fork)
        dest = render(sub)
        if str(dest).casefold() in planned:
            # 新模板下与本批另一字幕撞名: 排序靠后的退回旧规则, 保留源字幕文件名; 仍撞才走冲突处理.
            dest = render(sub, LEGACY_SUBTITLE_TEMPLATE_DEFAULT)
        planned.add(str(dest).casefold())
        result = execute_organize.sync(
            source=sub,
            target_dir=dest.parent,
            target_stem=dest.stem,
            mode=mode,
            suffix=dest.suffix,
            library_root=Path(library.root_for(sub)),  # (fork)
        )
        match result.outcome:
            case PlaceOutcome.PLACED:
                pass
            case PlaceOutcome.CONFLICT:
                logger.warning("subtitle target occupied", source=str(sub), dest=str(dest))
                conflicted.append(SubtitleConflict(source=sub, target=dest))
            case PlaceOutcome.FAILED:
                logger.warning("subtitle organize failed", source=str(sub), dest=str(dest), error=result.error)
                if failed is not None:
                    failed.append(SubtitleFailure(source=sub, target=dest, error=result.error or "原因见日志"))
    return conflicted
