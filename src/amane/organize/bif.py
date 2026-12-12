"""整理时随视频带走媒体服务器生成的缩略图轨 (Emby 的 ``{视频名}-{宽}-{间隔}.bif``).

缩略图轨与视频一一对应, 名字以视频名开头; 视频改名后 Emby 按新名找不到它, 会再读一遍整个视频重新生成.
带走时只换掉视频名部分, 宽度与间隔段原样保留. 只认与视频同层、名字严格是 ``视频名-数字-数字.bif`` 的文件,
其它前缀相同的文件 (同名前缀的另一部片、分段) 不碰.
"""

import re
from pathlib import Path

import structlog

from ..enums import MoveMode
from ..utils.threads import in_thread
from .file import PlaceOutcome, execute_organize

logger = structlog.get_logger()

_BIF_TAIL = re.compile(r"-\d+-\d+\.bif", re.IGNORECASE)


@in_thread
def discover_bif(video_path: Path) -> list[Path]:
    """视频同层属于它的缩略图轨, 按文件名排序; 目录不存在时为空."""
    parent = video_path.parent
    if not parent.is_dir():
        return []
    stem = video_path.stem
    found = [
        child
        for child in parent.iterdir()
        if child.is_file()
        and child.name[: len(stem)].casefold() == stem.casefold()
        and _BIF_TAIL.fullmatch(child.name[len(stem) :])
    ]
    return sorted(found, key=lambda p: p.name.casefold())


@in_thread
def place_bif(
    sources: list[Path], video_source: Path, video_dest: Path, mode: MoveMode, library_root: Path | None
) -> list[Path]:
    """按视频的新名落到视频旁; 失败与冲突只记日志、源文件留在原处 (Emby 会重新生成), 返回没落盘的源."""
    left: list[Path] = []
    for source in sources:
        tail = source.name[len(video_source.stem) :]
        target = video_dest.parent / f"{video_dest.stem}{tail}"
        result = execute_organize.sync(
            source=source,
            target_dir=target.parent,
            target_stem=Path(target.name).stem,
            mode=mode,
            suffix=target.suffix,
            library_root=library_root,
        )
        if result.outcome is not PlaceOutcome.PLACED:
            logger.warning(
                "bif not carried", source=str(source), dest=str(target), outcome=str(result.outcome), error=result.error
            )
            left.append(source)
    return left
