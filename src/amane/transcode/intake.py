"""115 后台重新打包时, 把解开的原档留给转码, 免得同一部片下载两次.

- 只留片库里有的影片; 同一番号只留来源级别最高的一份, 级别相同的留分辨率高的.
- 整个文件夹改名移到临时文件夹的 ``TAKEN_FOLDER`` 里, 不复制, 不转的视频随即删掉. 先移再排队: 中间退出时文件夹没有主, 下次启动删掉, 115 上的原档不受影响.
- 转好了、跳过了、取消了或做不成就删掉. 占满 ``take_max_gb`` 或硬盘不够时, 重新打包先等着.
"""

from __future__ import annotations

import asyncio
import shutil
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..cloud115.parts import own_part
from ..cloud115.repack.inspect import is_image, is_video
from ..cloud115.repack.records import contents_of
from ..cloud115.stops import KEEP_FREE
from ..cloud115.versions import SUBTITLE, UNKNOWN_LEVEL, Versions
from ..db.cloud115_models import Cloud115OriginalStatus
from ..db.transcode_models import TranscodeJob, TranscodeOrigin, TranscodeProblem, TranscodeStatus, TranscodeStep
from .compare import copy_of

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from ..cloud115.repack.records import PackedFile
    from ..config import HotSettings
    from ..db.cloud115_models import Cloud115Original
    from ..db.models import MediaFile
    from ..db.repository import Repository

logger = structlog.get_logger()

TAKEN_FOLDER = "amane-to-transcode"
_GB = 1024**3
_SAME_LENGTH_S = 3.0
"""与片库里的那一份差得更多的是别的版本."""


def _needs_file(job: TranscodeJob) -> bool:
    """还要用到原档的. 做不成的多半是原档本身的问题, 留着只占地方."""
    if job.status == TranscodeStatus.PROBLEM:
        # 转好了、只差比较的 (程序反复卡死) 重试时还要原档.
        return job.problem == TranscodeProblem.TARGET_TAKEN or job.step == TranscodeStep.PLACED
    return job.status in (TranscodeStatus.PENDING, TranscodeStatus.WORKING, TranscodeStatus.WAITING)


class Intake:
    def __init__(self, repo: Repository, hot: Callable[[], HotSettings], data_dir: Path) -> None:
        self._repo = repo
        self._hot = hot
        self._data_dir = data_dir
        self._lock = asyncio.Lock()

    async def full(self, work: Path, spare: int) -> bool:
        """留下的占满了, 重新打包要先等. ``work``: 重新打包的临时文件夹; ``spare``: 它还可以再占多少字节."""
        config = self._hot().transcode
        if not config.take_repacked or not config.output_folder:
            return False
        used = sum(job.source_size for job in await self._waiting())
        if used == 0:
            return False
        free = await asyncio.to_thread(lambda: shutil.disk_usage(work).free)
        return used >= config.take_max_gb * _GB or free < spare + KEEP_FREE

    async def take(self, row: Cloud115Original, files: Path, work: Path) -> bool:
        """新包已经打好, ``files`` 里解开的原档要不要留下. 返回真 = 已经移走."""
        config = self._hot().transcode
        if not config.take_repacked or not config.output_folder or row.id is None or row.number is None:
            return False
        async with self._lock:
            copies = await self._repo.library_copies(row.number, "")
            chosen = _videos(row, copies, self._hot().cloud115.video_extensions)
            if not chosen or not await self._best(row):
                return False
            home, names = work.parent / TAKEN_FOLDER / str(row.id), [item.path for item, _ in chosen]
            others = [item.path for item in contents_of(row) if item.path not in names and self._is_film(item.name)]
            try:
                times = await asyncio.to_thread(_move, files, home, names, others)
            except OSError as exc:
                logger.warning("original not kept for transcoding", original=row.id, error=str(exc))
                return False
            await self._repo.add_transcode_jobs(
                [
                    TranscodeJob(
                        origin=TranscodeOrigin.REPACK,
                        number=row.number,
                        match_key=row.match_key or "",
                        cd=cd,
                        source=str(home / item.path),
                        source_size=item.size,
                        source_mtime_ns=mtime_ns,
                        source_sha1=item.sha1,
                        version=row.version,
                        original_id=row.id,
                    )
                    for (item, cd), mtime_ns in zip(chosen, times, strict=True)
                ]
            )
        logger.info("original kept for transcoding", original=row.id, files=len(chosen))
        return True

    async def release(self, job: TranscodeJob) -> None:
        """``job`` 做完或不做了: 这份原档没有别的要用时删掉."""
        if job.origin != TranscodeOrigin.REPACK or job.original_id is None:
            return
        async with self._lock:
            if any(item.original_id == job.original_id for item in await self._waiting()):
                return
            home = next((path for path in Path(job.source).parents if path.parent.name == TAKEN_FOLDER), None)
            if home is not None:
                await asyncio.to_thread(shutil.rmtree, home, ignore_errors=True)

    async def tidy(self) -> None:
        """启动时删掉没有主的."""
        chosen = self._hot().cloud115.repack_folder
        root = (Path(chosen) if chosen else self._data_dir) / TAKEN_FOLDER
        async with self._lock:
            kept = {str(job.original_id) for job in await self._waiting()}

            def clean() -> None:
                for path in root.iterdir() if root.is_dir() else ():
                    if path.name.isdigit() and path.name not in kept:
                        shutil.rmtree(path, ignore_errors=True)

            await asyncio.to_thread(clean)

    def _is_film(self, name: str) -> bool:
        return is_video(name, self._hot().cloud115.video_extensions) or is_image(name)

    async def _waiting(self) -> list[TranscodeJob]:
        return [job for job in await self._repo.transcodes_from(TranscodeOrigin.REPACK) if _needs_file(job)]

    async def _best(self, row: Cloud115Original) -> bool:
        """115 上没有更好的一份, 也没有用同样好的转过. 有问题的、用户说不管的不算."""
        if row.match_key is None:
            return False
        levels = Versions.from_config(self._hot().cloud115).levels

        def rank(version: str | None, height: int | None) -> tuple[int, int]:
            return levels.get(version or "", UNKNOWN_LEVEL), -(height or 0)

        mine = rank(row.version, row.height)
        others = {item.id: item for item in await self._repo.cloud115_film_originals(row.match_key)}
        lost = (Cloud115OriginalStatus.PROBLEM, Cloud115OriginalStatus.IGNORED)
        if any(
            rank(item.version, item.height) < mine
            for item in others.values()
            if item.status not in lost and item.version != SUBTITLE and item.cd == row.cd
        ):
            return False
        jobs, _ = await self._repo.query_transcode_jobs(list(TranscodeStatus), match_key=row.match_key, limit=1000)
        for job in jobs:
            if job.original_id == row.id:
                return False
            source = others.get(job.original_id) if job.original_id is not None else None
            if (source.cd if source is not None else job.cd) != row.cd:  # 别的段或特典不算
                continue
            used = rank(source.version, source.height) if source is not None else rank(job.version, None)
            better = used <= mine if source is not None else used[0] <= mine[0]
            if job.status != TranscodeStatus.CANCELED and better:
                return False
        return True


def _videos(
    row: Cloud115Original, copies: list[MediaFile], extensions: Collection[str]
) -> list[tuple[PackedFile, int | None]]:
    """要转的视频与各自的分集号: 与片库里的各个文件一一对应, 花絮之类对不上的不要."""
    found: dict[int, tuple[PackedFile, int | None]] = {}
    for item in contents_of(row):
        if not is_video(item.name, extensions) or is_image(item.name):
            continue
        cd = own_part(item.name) or row.cd
        probe = TranscodeJob(
            origin=TranscodeOrigin.REPACK, cd=cd, source=item.path, source_size=item.size, source_mtime_ns=0
        )
        copy = copy_of(probe, copies)
        if copy is None or copy.id is None:
            continue
        if copy.duration and item.duration_s and abs(copy.duration - item.duration_s) > _SAME_LENGTH_S:
            continue
        if copy.id not in found or found[copy.id][0].size < item.size:
            found[copy.id] = (item, cd)
    return list(found.values())


def _move(files: Path, home: Path, names: list[str], others: list[str]) -> list[int]:
    """(同步) 改名移过去, 返回 ``names`` 各自的修改时间. ``others``: 不转的视频, 删掉, 免得占着没有算进 ``take_max_gb`` 的空间."""
    times = [(files / name).stat().st_mtime_ns for name in names]
    home.parent.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(home, ignore_errors=True)
    files.rename(home)
    for name in others:
        with suppress(OSError):
            (home / name).unlink(missing_ok=True)
    return times
