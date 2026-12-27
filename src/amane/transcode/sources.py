"""可以转码的原档: 从 115 取回的、用户指定的.

取回时记下了 SHA-1 与来源 (``cloud115_jobs``), 转码沿用, 不必再读一遍文件.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ..cloud115.classify import match_key
from ..cloud115.jobs.records import plan_of as fetched_plan
from ..cloud115.parts import special_of
from ..concurrency.detached import Stalled, progressing, within
from ..db.cloud115_models import Cloud115JobKind
from ..db.transcode_models import TranscodeJob, TranscodeOrigin
from ..parsing import parse_file_info
from ..utils.path import path_is_under, path_key

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable, Iterable, Sequence

    from ..config import HotSettings
    from ..db.cloud115_models import Cloud115Job
    from ..db.repository import Repository


_LOOK_PATIENCE_S = 60.0
"""翻文件夹时这么久没有看到下一项, 算盘没有响应."""


@dataclass(frozen=True, slots=True)
class Fetched:
    """取回时记下的一个文件."""

    number: str
    variant: str
    sha1: str | None
    version: str | None
    transcoded: bool
    folder: str = ""
    """取回时所在的来源文件夹名."""


@dataclass(frozen=True, slots=True)
class Original:
    """一个可以转码的视频文件."""

    path: Path
    size: int
    mtime_ns: int
    number: str | None
    variant: str = ""
    cd: int | None = None
    fetched: Fetched | None = None

    def job(self, origin: TranscodeOrigin) -> TranscodeJob:
        return TranscodeJob(
            origin=origin,
            number=self.number,
            variant=self.variant,
            match_key=match_key(self.number) if self.number else "",
            cd=self.cd,
            source=str(self.path),
            source_size=self.size,
            source_mtime_ns=self.mtime_ns,
            source_sha1=self.fetched.sha1 if self.fetched is not None else None,
            version=self.fetched.version if self.fetched is not None else None,
            plan={"folder": self.fetched.folder} if self.fetched is not None and self.fetched.folder else {},
        )


async def _fetches(repo: Repository) -> list[Cloud115Job]:
    return await repo.cloud115_jobs_of(Cloud115JobKind.FETCH)


def _by_path(jobs: Iterable[Cloud115Job]) -> dict[tuple[str, int], Fetched]:
    """(位置, 大小) → 取回时记下的. 同一位置取回过几次时以最近的为准."""
    found: dict[tuple[str, int], Fetched] = {}
    for job in jobs:
        plan = fetched_plan(job)
        for item in plan.files:
            if item.local_path is not None:
                record = Fetched(job.number, job.variant, item.sha1, plan.version, plan.transcoded, plan.folder)
                found[path_key(item.local_path), item.size] = record
    return found


def _read(path: Path, fetched: dict[tuple[str, int], Fetched]) -> Original | None:
    """(同步)"""
    try:
        stat = path.stat()
    except OSError:
        return None
    record = fetched.get((path_key(path), stat.st_size))
    info = parse_file_info(path)
    special = special_of(path.stem)
    return Original(
        path=path,
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        number=record.number if record is not None else parse_file_info(text=path.stem).number,
        variant=record.variant if record is not None else "",
        cd=info.cd if special is None else special,
        fetched=record,
    )


def _videos(
    paths: Sequence[Path], extensions: frozenset[str], skip: Path | None, step: Callable[[], None]
) -> list[Path]:
    """(同步) 这些文件, 与这些文件夹里 (连同子文件夹) 的视频. 输出文件夹里的不算. ``step``: 每看过一项调一次."""
    found: dict[Path, None] = {}
    for path in paths:
        items = [path] if path.is_file() else path.rglob("*")
        for item in items:
            step()
            outside = skip is None or not path_is_under(item, skip)
            if item.suffix.lower() in extensions and outside and item.is_file():
                found[item] = None
    return sorted(found)


async def find_originals(repo: Repository, hot: HotSettings, paths: Sequence[Path]) -> list[Original]:
    """``paths`` 是文件或文件夹; 不存在的抛 ``FileNotFoundError``, 盘没有响应抛 ``Stalled``."""
    extensions = _video_extensions(hot)
    output = Path(hot.transcode.output_folder) if hot.transcode.output_folder else None
    fetched = _by_path(await _fetches(repo))

    def look(_stop: threading.Event, step: Callable[[], None]) -> list[Original]:
        for path in paths:
            if not path.exists():
                raise FileNotFoundError(str(path))
            step()
        found: list[Original] = []
        for path in _videos(paths, extensions, output, step):
            if (item := _read(path, fetched)) is not None:
                found.append(item)
            step()
        return found

    return await progressing(look, patience=_LOOK_PATIENCE_S, path=paths[0] if paths else None)


def _video_extensions(hot: HotSettings) -> frozenset[str]:
    return frozenset(item.lower() for item in hot.cloud115.video_extensions)


async def fetched_jobs(repo: Repository, hot: HotSettings) -> list[TranscodeJob]:
    """从 115 取回以后该自动排队的: 取回时选了要转码的, 以及设置里开着时全部. 排过的不再排, 用户取消过的也不排."""
    automatic, extensions = hot.transcode.auto_fetched, _video_extensions(hot)
    chosen = [
        job
        for job in await _fetches(repo)
        if (plan := fetched_plan(job)).files and not plan.transcoded and (automatic or plan.transcode)
    ]
    if not chosen:
        return []
    paths = [item.local_path for job in chosen for item in fetched_plan(job).files if item.local_path is not None]
    seen = await repo.transcoded_sources(paths)
    todo = [Path(path) for path in paths if path not in seen]
    fetched = _by_path(chosen)

    def look(path: Path) -> Original | None:
        return _read(path, fetched) if path.suffix.lower() in extensions and path.is_file() else None

    originals: list[Original] = []
    for path in todo:  # 一个文件限一次时, 文件多不会超时; 没有响应的盘, 它上面其余的立即跳过, 下一遍再看
        with suppress(Stalled):
            item = await within(partial(look, path), path=path)
            if item is not None and item.fetched is not None:
                originals.append(item)
    return [item.job(TranscodeOrigin.FOLDER) for item in originals]
