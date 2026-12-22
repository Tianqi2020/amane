"""弃置片的 ``movie.nfo`` 副本 (见 ``media/movie_nfo.py``) 在弃置 / 撤销里的调用, 以及给已弃置影片一次性补齐的任务.

``DISCARD_MOVIE_NFO`` 只经 ``POST /metadata/discard/movie-nfo/backfill`` 由用户触发: 对弃置记录里仍处于弃置状态的影片
逐个文件夹补写, 不联网、不改数据库; 有进度、可取消, 结果留在任务记录里.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from pydantic import ValidationError

from ..config import HotSettings
from ..db.discard import DiscardRecord
from ..db.models import Library, Metadata, MetadataSortField, SortOrder
from ..library.trash import TrashBatch, TrashBatchKind
from ..media.movie_nfo import MirrorOutcome, MirrorResult, ensure_movie_nfo, remove_movie_nfo
from ._common import LibraryTaskLocks
from .models import (
    DISCARD_MOVIE_NFO_ITEM_LIMIT,
    DiscardMovieNfoItem,
    DiscardMovieNfoPayload,
    DiscardMovieNfoResult,
)
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = [
    "DiscardMovieNfoHandler",
    "combine_mirror",
    "ensure_movie_nfos",
    "mirror_notes",
    "remove_movie_nfos",
]

_PAGE = 500


def combine_mirror(results: Sequence[MirrorResult]) -> str:
    """多个文件夹的 movie.nfo 结果合成一个取值: 失败 > 写入 > 删除 > 第一个 (没有时为 no_nfo)."""
    outcomes = [result.outcome for result in results]
    for wanted in (MirrorOutcome.FAILED, MirrorOutcome.WRITTEN, MirrorOutcome.REMOVED):
        if wanted in outcomes:
            return str(wanted)
    return str(outcomes[0]) if outcomes else str(MirrorOutcome.NO_NFO)


def mirror_notes(results: Sequence[MirrorResult]) -> list[str]:
    """没补上 / 没删掉 movie.nfo 的原因与 Emby 自建 NFO 的提示 (去重, 保序)."""
    notes: list[str] = []
    for result in results:
        if result.reason and result.outcome not in (MirrorOutcome.WRITTEN, MirrorOutcome.UNCHANGED):
            notes.append(f"{result.path}: {result.reason}" if result.path else result.reason)
        notes.extend(result.warnings)
    return list(dict.fromkeys(notes))


async def _ensure_one(
    video: Path, library: Library | None, hot: HotSettings, *, source: Path | None, number: str | None
) -> MirrorResult:
    try:
        result = await ensure_movie_nfo(
            video,
            trailer_pattern=library.trailer_pattern if library is not None else None,
            library_root=Path(library.root_for(video)) if library is not None else None,
            source=source,
            video_extensions=hot.watcher.media_extensions,
            number=number,
        )
    except Exception:
        logger.warning("discard movie nfo failed", video=str(video), exc_info=True)
        return MirrorResult(outcome=MirrorOutcome.FAILED, reason="补写 movie.nfo 出错, 详见日志")
    if result.emby_nfos:
        logger.warning("emby nfo blocks movie.nfo", folder=str(video.parent), nfos=result.emby_nfos)
    return result


async def ensure_movie_nfos(
    pairs: Sequence[tuple[Path, Library | None, Path | None]], hot: HotSettings, *, number: str | None
) -> list[MirrorResult]:
    """每个影片文件夹补写一次 ``movie.nfo``; ``pairs`` 是 (原视频路径, 所属库, 刚处理过的 NFO). 失败只记日志."""
    results: list[MirrorResult] = []
    done: set[Path] = set()
    for video, library, source in pairs:
        if video.parent in done:
            continue
        done.add(video.parent)
        results.append(await _ensure_one(video, library, hot, source=source, number=number))
    return results


async def remove_movie_nfos(folders: Sequence[tuple[Path, Library | None]]) -> list[MirrorResult]:
    """撤销弃置: 删掉每个影片文件夹里 Amane 写的 ``movie.nfo`` (挪进库里的回收目录). 失败只记日志 (副本不是撤销的前提)."""
    batch = TrashBatch.start(TrashBatchKind.DISCARD)
    results: list[MirrorResult] = []
    done: set[Path] = set()
    for folder, library in folders:
        if folder in done:
            continue
        done.add(folder)
        try:
            results.append(
                await remove_movie_nfo(
                    folder, library_root=Path(library.root_for(folder)) if library else None, batch=batch
                )
            )
        except Exception:
            logger.warning("discard restore movie nfo failed", folder=str(folder), exc_info=True)
            results.append(MirrorResult(outcome=MirrorOutcome.FAILED, reason="删除 movie.nfo 出错, 详见日志"))
    return results


class DiscardMovieNfoHandler(TaskHandler[DiscardMovieNfoPayload, DiscardMovieNfoResult]):
    def __init__(self, repo: Repository, hot: HotSettings, *, library_locks: LibraryTaskLocks | None = None) -> None:
        super().__init__(payload_t=DiscardMovieNfoPayload, result_t=DiscardMovieNfoResult)
        self._repo = repo
        self._hot = hot
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def handle(self, payload: DiscardMovieNfoPayload) -> TaskResult[DiscardMovieNfoResult]:
        del payload
        result = DiscardMovieNfoResult()
        libraries: dict[int, Library | None] = {}
        # 先一次取全部弃置记录, 再逐个处理: 运行中别的任务改了更新时间也不会让分页漏掉或重复.
        discarded: list[Metadata] = []
        while True:
            page, _total = await self._repo.list_metadata(
                discarded=True,
                offset=len(discarded),
                limit=_PAGE,
                sort_by=MetadataSortField.CREATED_AT,
                order=SortOrder.ASC,
            )
            discarded.extend(page)
            if len(page) < _PAGE:
                break
        total = len(discarded)
        for index, metadata in enumerate(discarded):
            await self.report_progress(index, total, metadata.number)
            if await self._repo.is_held(metadata.number):  # (fork) 暂停处理
                result.held += 1
                continue
            for item in await self._one(metadata, libraries):
                self._add(result, item)
            if await self._repo.is_held(metadata.number):  # (fork) 处理途中才加的标记
                result.held += 1
        await self.report_progress(total, total, "")
        logger.info(
            "discard movie nfo backfilled",
            written=result.written,
            unchanged=result.unchanged,
            skipped=result.skipped,
            skipped_busy=result.skipped_busy,
            failed=result.failed,
        )
        return TaskResult(True, result=result)

    @staticmethod
    def _add(result: DiscardMovieNfoResult, item: DiscardMovieNfoItem) -> None:
        match item.outcome:
            case MirrorOutcome.WRITTEN:
                result.written += 1
            case MirrorOutcome.UNCHANGED:
                result.unchanged += 1
            case MirrorOutcome.SKIPPED_BUSY:
                result.skipped_busy += 1
            case MirrorOutcome.FAILED:
                result.failed += 1
            case _:
                result.skipped += 1
        if item.outcome is MirrorOutcome.SKIPPED_FOREIGN:
            result.foreign_folders += 1
        if item.notes:
            result.emby_nfo_folders += 1
        # 补写了或已是最新、又没有提示的不逐条列, 免得结果动辄上千行.
        if item.outcome in (MirrorOutcome.WRITTEN, MirrorOutcome.UNCHANGED) and not item.notes:
            return
        if len(result.items) < DISCARD_MOVIE_NFO_ITEM_LIMIT:
            result.items.append(item)
        else:
            result.truncated = True

    async def _one(self, metadata: Metadata, libraries: dict[int, Library | None]) -> list[DiscardMovieNfoItem]:
        assert metadata.id is not None
        try:
            record = DiscardRecord.model_validate(metadata.discard or {})
        except ValidationError:
            return [
                DiscardMovieNfoItem(
                    metadata_id=metadata.id,
                    number=metadata.number,
                    outcome=MirrorOutcome.FAILED,
                    reason="弃置记录已损坏, 不知道原视频位置",
                )
            ]
        items: list[DiscardMovieNfoItem] = []
        seen: set[Path] = set()
        for archive in record.archives:
            video = Path(archive.video.path)
            if video.parent in seen:
                continue
            seen.add(video.parent)
            if archive.library_id not in libraries:
                libraries[archive.library_id] = await self._repo.get_library(archive.library_id)
            lock = await self._locks.get(archive.library_id)
            if lock.locked():
                outcome = MirrorOutcome.SKIPPED_BUSY
                reason = "该库有整理 / 删除 / 弃置任务正在执行, 已跳过, 请稍后重试"
                items.append(
                    DiscardMovieNfoItem(
                        metadata_id=metadata.id,
                        number=metadata.number,
                        folder=str(video.parent),
                        outcome=outcome,
                        reason=reason,
                    )
                )
                continue
            async with lock:
                if await self._repo.is_held(metadata.number):  # (fork) 写之前紧挨着再查
                    break
                mirror = await _ensure_one(
                    video, libraries[archive.library_id], self._hot, source=None, number=metadata.number
                )
            items.append(
                DiscardMovieNfoItem(
                    metadata_id=metadata.id,
                    number=metadata.number,
                    folder=str(video.parent),
                    outcome=mirror.outcome,
                    reason=mirror.reason,
                    notes=mirror.warnings,
                )
            )
        if not items:
            items.append(
                DiscardMovieNfoItem(
                    metadata_id=metadata.id,
                    number=metadata.number,
                    outcome=MirrorOutcome.NO_NFO,
                    reason="弃置记录里没有视频",
                )
            )
        return items
