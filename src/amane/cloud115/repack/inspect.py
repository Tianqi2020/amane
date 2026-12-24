"""检查解压出来的 (或直接下载的) 文件: 逐个算校验值、读视频信息, 与片库的番号和片长核对; 生成放进包里的清单."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import structlog
from pymediainfo import MediaInfo

from ...db.cloud115_models import Cloud115OriginalProblem
from ...library.pack_io import MEDIA_NAME, SUMS_NAME
from ...media.video_probe import UNTRUSTED_DURATION_SUFFIXES, media_report, probe_video_size
from ...parsing import parse_file_info
from ...parsing.duration import judge_duration_group
from ..classify import same_film
from .records import PackedFile, SourceFile

if TYPE_CHECKING:
    import threading
    from collections.abc import Collection, Iterable, Sequence

logger = structlog.get_logger()

MANIFEST_NAME = "amane-original.json"
MD5_NAME = "MD5SUMS"
_CHUNK = 4 * 1024 * 1024
_DISC_IMAGES = frozenset({".iso", ".img", ".mdf", ".nrg"})
"""整张光盘的镜像: 读不出时长与画面, 不算问题."""


class OriginalTrouble(Exception):
    """这一份有问题: 旧文件不动, 记下原因, 接着做下一份."""

    def __init__(self, problem: Cloud115OriginalProblem, detail: str = "") -> None:
        self.problem = problem
        self.detail = detail
        super().__init__(f"{problem.value}: {detail}")


@dataclass(frozen=True, slots=True)
class DurationRule:
    percent: float
    minutes: float


@dataclass(frozen=True, slots=True)
class Findings:
    contents: tuple[PackedFile, ...]
    videos: tuple[PackedFile, ...]

    @property
    def main(self) -> PackedFile | None:
        """画面信息取自最大的那个视频."""
        return max(self.videos, key=lambda item: item.size, default=None)

    @property
    def total_seconds(self) -> float | None:
        """全部视频的时长之和; 有一个读不出就没有."""
        seconds = [item.duration_s for item in self.videos]
        return None if not seconds or None in seconds else sum(value for value in seconds if value is not None)


_WRITTEN = frozenset(name.casefold() for name in (SUMS_NAME, MANIFEST_NAME, MD5_NAME, MEDIA_NAME))


def check_written_names(folder: Path) -> None:
    """刚解开的内容里不能有我们要写进新包的那几个文件名."""
    if taken := next((path.name for path in folder.iterdir() if path.name.casefold() in _WRITTEN), None):
        raise OriginalTrouble(Cloud115OriginalProblem.UNSUPPORTED, f"里面的 {taken} 与要写进新包的清单重名")


def list_files(folder: Path) -> list[Path]:
    """``folder`` 下的全部文件. 上次打包中断留下的清单先删掉 (``check_written_names`` 保证不是原来就有的)."""
    for path in list(folder.iterdir()):
        if path.name.casefold() in _WRITTEN:
            path.unlink()
    files = sorted(path for path in folder.rglob("*") if path.is_symlink() or not path.is_dir())
    if odd := next((path for path in files if path.is_symlink() or not path.is_file()), None):
        raise OriginalTrouble(Cloud115OriginalProblem.BAD_ARCHIVE, f"里面有链接或特殊文件: {odd.name}")
    if not files:
        raise OriginalTrouble(Cloud115OriginalProblem.BAD_ARCHIVE, "压缩包是空的")
    return files


def _digests(path: Path, cancel: threading.Event) -> tuple[str, str]:
    sha1 = hashlib.sha1(usedforsecurity=False)
    md5 = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            if cancel.is_set():
                raise InterruptedError("计算校验值时已停下")
            sha1.update(chunk)
            md5.update(chunk)
    return sha1.hexdigest().upper(), md5.hexdigest()


def _codec(path: Path) -> str | None:
    if path.suffix.lower() in UNTRUSTED_DURATION_SUFFIXES:  # 没有容器头, 会把整个文件读完
        return None
    try:
        tracks = MediaInfo.parse(str(path), parse_speed=0.0).video_tracks
    except OSError, RuntimeError, ValueError:
        logger.debug("codec probe failed", path=str(path), exc_info=True)
        return None
    codec = tracks[0].format if tracks else None
    return codec if isinstance(codec, str) else None


def read_file(path: Path, root: Path, video_extensions: Collection[str], cancel: threading.Event) -> PackedFile:
    """(同步, 大文件要读很久) 一个文件的校验值与视频信息."""
    sha1, md5 = _digests(path, cancel)
    folder = path.relative_to(root).parent.as_posix()
    size = probe_video_size.sync(path) if is_video(path.name, video_extensions) else None
    return PackedFile(
        name=path.name,
        folder="" if folder == "." else folder,
        size=path.stat().st_size,
        sha1=sha1,
        md5=md5,
        duration_s=size.duration if size is not None else None,
        width=size.width if size is not None else None,
        height=size.height if size is not None else None,
        frame_rate=size.frame_rate if size is not None else None,
        codec=_codec(path) if size is not None else None,
    )


def is_video(name: str, video_extensions: Collection[str]) -> bool:
    return PurePosixPath(name).suffix.lower() in video_extensions


def is_image(name: str) -> bool:
    return PurePosixPath(name).suffix.lower() in _DISC_IMAGES


def findings(contents: Sequence[PackedFile], video_extensions: Collection[str]) -> Findings:
    return Findings(tuple(contents), tuple(item for item in contents if is_video(item.name, video_extensions)))


def check_videos(found: Findings) -> None:
    """有视频, 而且读得出画面. 不符抛 ``OriginalTrouble``."""
    if not found.videos:
        raise OriginalTrouble(Cloud115OriginalProblem.NO_VIDEO, "里面没有视频文件")
    if broken := [item.name for item in found.videos if item.width is None and not is_image(item.name)]:
        raise OriginalTrouble(Cloud115OriginalProblem.NO_VIDEO, f"视频打不开: {', '.join(broken[:5])}")


def check_numbers(names: Iterable[str], number: str, video_extensions: Collection[str]) -> None:
    """视频文件名认出的番号里有这一部. ``names`` 是包内路径; 一个番号都认不出的不算不符."""
    videos = [PurePosixPath(name) for name in names if is_video(name, video_extensions)]
    inside = {inner for path in videos if (inner := parse_file_info(text=path.stem).number)}
    if inside and not any(same_film(number, value) for value in inside):
        raise OriginalTrouble(Cloud115OriginalProblem.NUMBER_MISMATCH, f"里面的视频是 {', '.join(sorted(inside)[:5])}")


@dataclass(frozen=True, slots=True)
class Nominal:
    """标称片长 (分钟) 与它的出处. 同番号有几部片时各部的都在, 查不到时为空."""

    minutes: tuple[int, ...] = ()
    source: str = "片库"


def check_duration(found: Findings, nominal: Nominal, siblings: Sequence[float | None], rule: DurationRule) -> bool:
    """时长与标称片长核对. 返回假表示没有可比的 (查不到标称片长、读不出时长、分集还没齐).

    ``siblings``: 同一版本其他分集的总时长, 还没做到的是空. 附带的花絮会让总和偏长, 因此总和与最长的一个有一样相符就算相符.
    同番号有几部片时, 与其中一部相符即可.
    """
    total = found.total_seconds
    expected = [minutes for minutes in nominal.minutes if minutes > 0]
    if total is None or not expected or None in siblings:
        return False
    others = [value for value in siblings if value is not None]
    longest = max(item.duration_s or 0.0 for item in found.videos)
    for minutes in expected:
        for own in (total, longest):
            if judge_duration_group(minutes, [own, *others], percent=rule.percent, minutes=rule.minutes) is None:
                return True
    seconds = total + sum(others)
    raise OriginalTrouble(
        Cloud115OriginalProblem.DURATION_MISMATCH,
        f"视频共 {seconds / 60:.0f} 分钟, {nominal.source}是 {'、'.join(str(value) for value in sorted(set(expected)))} 分钟",
    )


def manifest(number: str, version: str, sources: Sequence[SourceFile], contents: Sequence[PackedFile]) -> bytes:
    """放进包里的清单. 不含 115 的文件 id 与提取码."""
    data = {
        "number": number,
        "version": version,
        "files": [item.model_dump(mode="json", exclude_none=True) for item in contents],
        "from": [{"name": item.name, "size": item.size, "sha1": item.sha1, "path": item.path} for item in sources],
    }
    return json.dumps(data, ensure_ascii=False, indent=2).encode()


def md5_listing(contents: Sequence[PackedFile]) -> bytes:
    """``md5sum -c`` 与 HashCheck、TeraCopy 等工具都认的格式."""
    return "".join(f"{item.md5}  {item.path}\n" for item in contents).encode()


def media_listing(paths: Sequence[Path], contents: Sequence[PackedFile], video_extensions: Collection[str]) -> bytes:
    """(同步) 各个视频的媒体信息, 放进包里: 不解开整个视频就能知道编码、码率、帧率与音轨."""
    reports = [
        media_report(path, item.path) or f"{item.path}\n读不出媒体信息"
        for path, item in zip(paths, contents, strict=True)
        if is_video(item.name, video_extensions)
    ]
    return ("\n\n\n".join(reports) + "\n").encode()
