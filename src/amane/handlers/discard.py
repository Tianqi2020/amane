"""DISCARD / DISCARD_RESTORE: 弃置影片 (视频打成 rar 放进等待上传文件夹, 再从媒体库移走) 与撤销.

文件侧的预检、打包校验与暂存见 ``library/discard.py``, rar 调用见 ``library/rar.py``; 这里负责库锁、
数据库、NFO 标签与进度. 顺序是安全不变量: 全部 rar 校验通过并改成正式名之后才碰原文件, 原文件先改暂存名
(可整批放回), 数据库写成功之后才真正删除; 任何一步失败都回退到「原文件原样、压缩包撤掉」.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from pydantic import ValidationError

from ..config import DiscardConfig, HotSettings
from ..db.discard import DiscardedArchive, DiscardedMember, DiscardRecord
from ..db.models import Library, MediaFile, Metadata
from ..library import discard as files
from ..library.rar import RarError, RarTool, locate_rar, password_fingerprint, password_matches_fingerprint
from ..media.movie_nfo import MirrorOutcome, MirrorResult, ensure_movie_nfo, remove_movie_nfo
from ..media.nfo_marks import FileMarksNfoOutcome, FileMarksNfoResult, patch_nfo_discard_mark
from ..organize.subtitles import discover_subtitles
from ..utils.threads import existing_disk_path
from ._common import LibraryTaskLocks, finalize_media_file, register_media_file
from .duration_review import recheck_after_removal
from .models import DiscardPayload, DiscardRestorePayload, DiscardRestoreResult, DiscardResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..db.repository import Repository

logger = structlog.get_logger()

__all__ = [
    "DiscardHandler",
    "DiscardRestoreHandler",
    "MovieNfoBackfillEntry",
    "backfill_movie_nfo",
    "build_tool",
]


async def _in_thread[**P, R](stop: threading.Event, fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """放进线程池执行; 任务被取消时通知 rar 结束, 并等线程真正停下后才继续抛出取消 (之后的清理不会和它抢文件)."""
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        await asyncio.wait({task})
        raise


def build_tool(config: DiscardConfig) -> RarTool:
    """按设置组装 rar 调用; 找不到程序抛 ``RarError``."""
    return RarTool(exe=locate_rar(config.rar_path), password=config.password, recovery_percent=config.recovery_percent)


def _restore_tools(base: RarTool, config: DiscardConfig, archive: DiscardedArchive) -> tuple[RarTool, list[RarTool]]:
    """撤销时这个压缩包该用的 rar 工具: ``(确定的工具, 待逐个试的工具)``, 二者只有一个有内容.

    记录里有密码指纹就在「当前密码 + 历史密码」里找指纹相同的; 找不到不动压缩包, 直接报错.
    没有指纹 (未加密或旧记录) 就依次试当前密码、历史密码与空密码.
    """
    known = config.known_passwords()
    if archive.password_id is not None:
        for password in known:
            if password_matches_fingerprint(password, archive.password_id):
                return replace(base, password=password), []
        raise files.DiscardError(
            f"{Path(archive.archive_path).name}: 这个压缩包用的密码已不在设置里, 请把当时的密码填回 rar 密码后重试"
        )
    return base, [replace(base, password=password) for password in [*known, ""]]


async def _lock_libraries(stack: AsyncExitStack, locks: LibraryTaskLocks, library_ids: Sequence[int]) -> None:
    """按库 id 升序取库锁 (与 ORGANIZE / DELETE 共用, 避免死锁)."""
    for library_id in sorted(set(library_ids)):
        await stack.enter_async_context(await locks.get(library_id))


async def _nfo_mark(
    video: Path, library: Library | None, config: HotSettings, *, discarded: bool
) -> FileMarksNfoResult:
    """给视频旁的 NFO 加 / 去「弃置」标签; 失败只记日志 (NFO 不是弃置的前提)."""
    try:
        result = await patch_nfo_discard_mark(
            video,
            discarded=discarded,
            options=config.nfo,
            trailer_pattern=library.trailer_pattern if library is not None else None,
            library_root=Path(library.path) if library is not None else None,
        )
    except Exception:
        logger.warning("discard nfo mark failed", video=str(video), exc_info=True)
        return FileMarksNfoResult(outcome=FileMarksNfoOutcome.FAILED)
    if result.outcome is FileMarksNfoOutcome.FAILED:
        logger.warning("discard nfo mark failed", video=str(video), reason=result.reason)
    else:
        logger.info("discard nfo mark", video=str(video), outcome=str(result.outcome))
    return result


def _combine(results: Sequence[FileMarksNfoResult]) -> str:
    """多个 NFO 的结果合成一个取值: 有失败报失败, 有改动报改动, 否则取第一个 (没有 NFO 时为 no_nfo)."""
    outcomes = [result.outcome for result in results]
    for wanted in (FileMarksNfoOutcome.FAILED, FileMarksNfoOutcome.CHANGED):
        if wanted in outcomes:
            return str(wanted)
    return str(outcomes[0]) if outcomes else str(FileMarksNfoOutcome.NO_NFO)


def _combine_mirror(results: Sequence[MirrorResult]) -> str:
    """多个文件夹的 movie.nfo 结果合成一个取值: 失败 > 写入 > 第一个 (没有时为 no_nfo)."""
    outcomes = [result.outcome for result in results]
    for wanted in (MirrorOutcome.FAILED, MirrorOutcome.WRITTEN, MirrorOutcome.REMOVED):
        if wanted in outcomes:
            return str(wanted)
    return str(outcomes[0]) if outcomes else str(MirrorOutcome.NO_NFO)


def _mirror_notes(results: Sequence[MirrorResult]) -> list[str]:
    """没补上 movie.nfo 的原因与 Emby 自建 NFO 的提示 (去重, 保序)."""
    notes: list[str] = []
    for result in results:
        if result.reason and result.outcome not in (MirrorOutcome.WRITTEN, MirrorOutcome.UNCHANGED):
            notes.append(f"{result.path}: {result.reason}" if result.path else result.reason)
        notes.extend(result.warnings)
    return list(dict.fromkeys(notes))


async def _ensure_movie_nfos(
    pairs: Sequence[tuple[Path, Library | None, Path | None]],
) -> list[MirrorResult]:
    """每个影片文件夹补写一次 ``movie.nfo``; ``pairs`` 是 (原视频路径, 所属库, 刚处理过的 NFO). 失败只记日志."""
    results: list[MirrorResult] = []
    done: set[Path] = set()
    for video, library, source in pairs:
        if video.parent in done:
            continue
        done.add(video.parent)
        try:
            result = await ensure_movie_nfo(
                video,
                trailer_pattern=library.trailer_pattern if library is not None else None,
                library_root=Path(library.path) if library is not None else None,
                source=source,
            )
        except Exception:
            logger.warning("discard movie nfo failed", video=str(video), exc_info=True)
            result = MirrorResult(outcome=MirrorOutcome.FAILED, reason="补写 movie.nfo 出错, 详见日志")
        if result.emby_nfos:
            logger.warning("emby nfo blocks movie.nfo", folder=str(video.parent), nfos=result.emby_nfos)
        results.append(result)
    return results


async def _remove_movie_nfos(
    folders: Sequence[tuple[Path, Library | None]],
) -> list[MirrorResult]:
    """撤销弃置: 删掉每个影片文件夹里 Amane 写的 ``movie.nfo``. 失败只记日志 (副本不是撤销的前提)."""
    results: list[MirrorResult] = []
    done: set[Path] = set()
    for folder, library in folders:
        if folder in done:
            continue
        done.add(folder)
        try:
            results.append(await remove_movie_nfo(folder, library_root=Path(library.path) if library else None))
        except Exception:
            logger.warning("discard restore movie nfo failed", folder=str(folder), exc_info=True)
            results.append(MirrorResult(outcome=MirrorOutcome.FAILED, reason="删除 movie.nfo 出错, 详见日志"))
    return results


def _load_record(metadata: Metadata, *, strict: bool) -> DiscardRecord:
    """读出弃置记录; 记录损坏时只清状态的路径照常继续 (按空记录), 其余报错."""
    try:
        return DiscardRecord.model_validate(metadata.discard or {})
    except ValidationError as exc:
        if strict:
            raise files.DiscardError("弃置记录已损坏, 只能清除弃置状态") from exc
        return DiscardRecord()


class DiscardHandler(TaskHandler[DiscardPayload, DiscardResult]):
    def __init__(self, repo: Repository, hot: HotSettings, *, library_locks: LibraryTaskLocks | None = None) -> None:
        super().__init__(payload_t=DiscardPayload, result_t=DiscardResult)
        self._repo = repo
        self._hot = hot
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def handle(self, payload: DiscardPayload) -> TaskResult[DiscardResult]:
        try:
            return await self._discard(payload)
        except (files.DiscardError, RarError) as exc:
            logger.warning("discard refused", metadata_id=payload.metadata_id, error=str(exc))
            return TaskResult(False, error=str(exc))

    async def _collect(self, metadata: Metadata) -> tuple[list[MediaFile], dict[int, Library]]:
        assert metadata.id is not None
        media_files = await self._repo.get_media_by_metadata_id(metadata.id)
        if not media_files:
            raise files.DiscardError("该影片没有挂载的视频文件, 没有可弃置的内容")
        libraries: dict[int, Library] = {}
        for media in media_files:
            library = await self._repo.get_library(media.library_id)
            if library is None:
                raise files.DiscardError(f"视频所属的媒体库不存在: {media.path}")
            libraries[media.library_id] = library
        return media_files, libraries

    async def _sources(self, media_files: Sequence[MediaFile], libraries: dict[int, Library]) -> list[files.SourceFile]:
        sources: list[files.SourceFile] = []
        claimed: set[Path] = set()
        videos: list[tuple[MediaFile, Path]] = []
        for media in media_files:
            video = await existing_disk_path(Path(media.path))
            if video is None:
                raise files.DiscardError(f"视频不在磁盘上: {media.path}")
            videos.append((media, video))
        claimed.update(video for _, video in videos)
        for media, video in videos:
            library = libraries[media.library_id]
            subtitles = [
                sub for sub in await discover_subtitles(video, library.subtitle_extensions) if sub not in claimed
            ]
            claimed.update(subtitles)
            sources.append(
                files.SourceFile(
                    library_id=library.id or media.library_id,
                    library_root=Path(library.path),
                    video=video,
                    subtitles=tuple(subtitles),
                )
            )
        return sources

    async def _discard(self, payload: DiscardPayload) -> TaskResult[DiscardResult]:
        metadata = await self._repo.get_metadata(payload.metadata_id)
        if metadata is None:
            raise files.DiscardError(f"影片 {payload.metadata_id} 不存在")
        if metadata.discarded_at is not None:
            raise files.DiscardError("该影片已是弃置状态")
        config = self._hot.discard
        tool = build_tool(config)
        all_libraries = await self._repo.list_libraries()
        archive_root = await asyncio.to_thread(
            files.check_archive_root, config.archive_root, [Path(lib.path) for lib in all_libraries]
        )

        async with AsyncExitStack() as stack:
            # 先按库取锁再读文件行: 锁内看到的才是定稿.
            first = await self._repo.get_media_by_metadata_id(payload.metadata_id)
            await _lock_libraries(stack, self._locks, [m.library_id for m in first])
            media_files, libraries = await self._collect(metadata)
            sources = await self._sources(media_files, libraries)
            plans = await asyncio.to_thread(files.precheck_sources, sources, archive_root, config.recovery_percent)
            return await self._execute(payload, metadata, config, tool, archive_root, media_files, libraries, plans)

    async def _execute(
        self,
        payload: DiscardPayload,
        metadata: Metadata,
        config: DiscardConfig,
        tool: RarTool,
        archive_root: Path,
        media_files: Sequence[MediaFile],
        libraries: dict[int, Library],
        plans: list[files.PackPlan],
    ) -> TaskResult[DiscardResult]:
        total = len(plans)
        cancel = threading.Event()
        password_id = await asyncio.to_thread(password_fingerprint, tool.password)  # 慢哈希, 不在不可取消段里算
        try:
            for index, plan in enumerate(plans, start=1):
                await self.report_progress(index - 1, total, plan.source.video.name)
                logger.info("discard packing", video=str(plan.source.video), archive=str(plan.archive))
                messages: list[str] = []
                await _in_thread(
                    cancel, files.pack_and_verify, plan, archive_root, tool, cancel=cancel, log=messages.append
                )
                for line in messages:
                    logger.info("discard step", video=plan.source.video.name, detail=line)
            for plan in plans:
                await _in_thread(cancel, files.verify_sources_unchanged, plan)
            await _in_thread(cancel, files.finalize_archives, plans)
        except BaseException:
            # 走到这里原文件一个都没动: 撤掉临时 rar 与新建的空目录 (正式名的由 finalize 自己回退).
            await asyncio.shield(asyncio.to_thread(files.discard_all, plans))
            raise
        logger.info("discard archives ready", archives=[str(plan.archive) for plan in plans])
        # 从这里起动原文件: 整段不可被取消打断, 否则会停在「原文件已改名、数据库未记」的中间态.
        return await asyncio.shield(self._commit(payload, media_files, libraries, plans, password_id))

    async def _commit(
        self,
        payload: DiscardPayload,
        media_files: Sequence[MediaFile],
        libraries: dict[int, Library],
        plans: list[files.PackPlan],
        password_id: str | None,
    ) -> TaskResult[DiscardResult]:
        total = len(plans)
        staged: list[tuple[Path, Path]] = []
        committed = False
        try:
            staged = await asyncio.to_thread(files.stage_sources, plans)
            logger.info("discard sources staged", files=len(staged))
            record = DiscardRecord(
                reasons=payload.reasons,
                comment=payload.comment,
                archives=[self._archive_record(plan, password_id) for plan in plans],
            )
            media_ids = [m.id for m in media_files if m.id is not None]
            updated = await self._repo.apply_metadata_discard(payload.metadata_id, record, media_ids)
            if updated is None:
                raise files.DiscardError("写入弃置状态失败 (影片已被删除或已是弃置状态), 原文件已放回")
            committed = True
        except BaseException:
            if not committed:
                await asyncio.to_thread(self._rollback, staged, plans)
            raise
        # 文件行随弃置删掉 (连带删了挂在上面的片长审核): 这部影片若还剩没弃置的文件, 重判它们的片长.
        await recheck_after_removal(self._repo, self._hot.video_info, [payload.metadata_id])
        leftovers = await asyncio.to_thread(files.delete_staged, staged, plans)
        for problem in leftovers:
            logger.error("discard staged file not removed", detail=problem)
        marks = [
            await _nfo_mark(plan.source.video, libraries.get(plan.source.library_id), self._hot, discarded=True)
            for plan in plans
        ]
        # 正片挪走、NFO 加过标签之后, 影片文件夹里若只剩这一部片, 补一份 movie.nfo (Emby 才读得到完整元数据).
        mirrors = await _ensure_movie_nfos(
            [
                (plan.source.video, libraries.get(plan.source.library_id), mark.path)
                for plan, mark in zip(plans, marks, strict=True)
            ]
        )
        await self.report_progress(total, total, "")
        result = DiscardResult(
            metadata_id=payload.metadata_id,
            archives=[str(plan.archive) for plan in plans],
            moved_files=len(staged),
            bytes_moved=sum(plan.total_size for plan in plans),
            nfo=_combine(marks),
            movie_nfo=_combine_mirror(mirrors),
            notes=_mirror_notes(mirrors),
            leftovers=leftovers,
        )
        logger.info("discard done", metadata_id=payload.metadata_id, archives=len(plans), moved=len(staged))
        return TaskResult(True, result=result)

    @staticmethod
    def _archive_record(plan: files.PackPlan, password_id: str | None) -> DiscardedArchive:
        source = plan.source
        return DiscardedArchive(
            library_id=source.library_id,
            archive_path=str(plan.archive),
            video=DiscardedMember(path=str(source.video), size=plan.snapshots[source.video].size),
            subtitles=[DiscardedMember(path=str(sub), size=plan.snapshots[sub].size) for sub in source.subtitles],
            password_id=password_id,
        )

    @staticmethod
    def _rollback(staged: list[tuple[Path, Path]], plans: Sequence[files.PackPlan]) -> None:
        """数据库没写成: 暂存的原文件放回原名, 压缩包撤掉. 放不回的保留压缩包 (内容只剩这一份), 不撤."""
        stuck = files.unstage(staged, plans)
        if stuck:
            logger.error("discard rollback incomplete, archives kept", staged=[str(p) for p in stuck])
            return
        files.remove_archives(plans)


class DiscardRestoreHandler(TaskHandler[DiscardRestorePayload, DiscardRestoreResult]):
    def __init__(self, repo: Repository, hot: HotSettings, *, library_locks: LibraryTaskLocks | None = None) -> None:
        super().__init__(payload_t=DiscardRestorePayload, result_t=DiscardRestoreResult)
        self._repo = repo
        self._hot = hot
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def handle(self, payload: DiscardRestorePayload) -> TaskResult[DiscardRestoreResult]:
        try:
            return await self._restore(payload)
        except (files.DiscardError, RarError) as exc:
            logger.warning("discard restore refused", metadata_id=payload.metadata_id, error=str(exc))
            return TaskResult(False, error=str(exc))

    async def _restore(self, payload: DiscardRestorePayload) -> TaskResult[DiscardRestoreResult]:
        metadata = await self._repo.get_metadata(payload.metadata_id)
        if metadata is None:
            raise files.DiscardError(f"影片 {payload.metadata_id} 不存在")
        if metadata.discarded_at is None:
            raise files.DiscardError("该影片不是弃置状态")
        record = _load_record(metadata, strict=not payload.clear_only)
        libraries = {lib.id: lib for lib in await self._repo.list_libraries() if lib.id is not None}
        async with AsyncExitStack() as stack:
            await _lock_libraries(
                stack, self._locks, [a.library_id for a in record.archives if a.library_id in libraries]
            )
            if payload.clear_only:
                return await self._clear_only(payload, record, libraries)
            return await self._extract_and_place(payload, record, libraries)

    async def _clear_only(
        self, payload: DiscardRestorePayload, record: DiscardRecord, libraries: dict[int, Library]
    ) -> TaskResult[DiscardRestoreResult]:
        # 入口判断过压缩包, 但提交到执行之间可能变了 (包回来了、盘掉线了): 清状态前用同一套判断再核对一次,
        # 否则会清掉记录而留下没人指向的压缩包.
        archive_root = self._hot.discard.archive_root
        probe = files.RootProbe()
        for archive in record.archives:
            check = await asyncio.to_thread(files.check_archive, archive.archive_path, archive_root, probe)
            if check.state is files.ArchiveState.PRESENT:
                raise files.DiscardError(
                    f"压缩包仍在原位置, 不能只清除弃置状态, 请直接撤销弃置放回: {archive.archive_path}"
                )
            if check.state is not files.ArchiveState.MISSING:
                raise files.DiscardError(check.describe(archive.archive_path, archive_root))
        present = [
            archive for archive in record.archives if await asyncio.to_thread(Path(archive.video.path).parent.is_dir)
        ]
        # 先删 movie.nfo 副本, 再去标签: 反过来的话去标签会先把副本同步一遍.
        mirrors = await _remove_movie_nfos(
            [(Path(archive.video.path).parent, libraries.get(archive.library_id)) for archive in present]
        )
        marks = [
            await _nfo_mark(Path(archive.video.path), libraries.get(archive.library_id), self._hot, discarded=False)
            for archive in present
        ]
        await self._repo.clear_metadata_discard(payload.metadata_id)
        logger.info("discard state cleared without restoring files", metadata_id=payload.metadata_id)
        return TaskResult(
            True,
            result=DiscardRestoreResult(
                metadata_id=payload.metadata_id,
                cleared_only=True,
                nfo=_combine(marks),
                movie_nfo=_combine_mirror(mirrors) if mirrors else str(MirrorOutcome.NOT_FOUND),
            ),
        )

    async def _extract_and_place(
        self, payload: DiscardRestorePayload, record: DiscardRecord, libraries: dict[int, Library]
    ) -> TaskResult[DiscardRestoreResult]:
        if not record.archives:
            raise files.DiscardError("弃置记录里没有压缩包, 只能清除弃置状态")
        config = self._hot.discard
        base_tool = build_tool(config)
        resolved: list[tuple[RarTool, list[RarTool]]] = []
        for archive in record.archives:
            if archive.library_id not in libraries:
                raise files.DiscardError(f"视频原所属的媒体库已不存在: {archive.video.path}")
            if not await asyncio.to_thread(Path(archive.archive_path).is_file):
                raise files.DiscardError(f"压缩包不存在: {archive.archive_path}")
            if await self._repo.get_media_file_by_path(archive.video.path) is not None:
                raise files.DiscardError(f"原位置已有同路径的文件记录, 不覆盖: {archive.video.path}")
            # 指纹比对是慢哈希, 放进线程.
            resolved.append(await asyncio.to_thread(_restore_tools, base_tool, config, archive))
        cancel = threading.Event()
        temps: list[Path] = []
        total = len(record.archives)
        try:
            moves: list[tuple[Path, Path]] = []
            for index, (archive, (tool, probe)) in enumerate(zip(record.archives, resolved, strict=True), start=1):
                await self.report_progress(index - 1, total, archive.video.path)
                messages: list[str] = []
                temp = await _in_thread(
                    cancel,
                    files.extract_for_restore,
                    Path(archive.archive_path),
                    [(Path(m.path).name, m.size) for m in archive.members],
                    tool,
                    cancel=cancel,
                    log=messages.append,
                    probe=probe,
                )
                temps.append(temp)
                for line in messages:
                    logger.info("discard restore step", archive=archive.archive_path, detail=line)
                moves.extend((temp / Path(m.path).name, Path(m.path)) for m in archive.members)
            # 放回、登记与清状态不可被取消打断, 否则会停在「文件已放回、状态还是弃置」.
            return await asyncio.shield(self._place_and_finish(payload, record, libraries, moves))
        finally:
            for temp in temps:
                await asyncio.shield(asyncio.to_thread(files.remove_restore_dir, temp))

    async def _place_and_finish(
        self,
        payload: DiscardRestorePayload,
        record: DiscardRecord,
        libraries: dict[int, Library],
        moves: Sequence[tuple[Path, Path]],
    ) -> TaskResult[DiscardRestoreResult]:
        total = len(record.archives)
        library_roots = [Path(lib.path) for lib in libraries.values()]
        await asyncio.to_thread(files.place_back, moves, library_roots)
        logger.info("discard restore files placed", files=len(moves))
        restored: list[str] = []
        for archive in record.archives:
            await self._register(archive, libraries[archive.library_id], payload.metadata_id)
            restored.extend(member.path for member in archive.members)
        # 正片已放回: 先删 movie.nfo 副本 (正片在了, 不再需要), 再去标签.
        mirrors = await _remove_movie_nfos(
            [(Path(archive.video.path).parent, libraries[archive.library_id]) for archive in record.archives]
        )
        marks = [
            await _nfo_mark(Path(archive.video.path), libraries[archive.library_id], self._hot, discarded=False)
            for archive in record.archives
        ]
        await self._repo.clear_metadata_discard(payload.metadata_id)
        await self.report_progress(total, total, "")
        logger.info("discard restore done", metadata_id=payload.metadata_id, restored=len(restored))
        return TaskResult(
            True,
            result=DiscardRestoreResult(
                metadata_id=payload.metadata_id,
                restored=restored,
                nfo=_combine(marks),
                movie_nfo=_combine_mirror(mirrors),
            ),
        )

    async def _register(self, archive: DiscardedArchive, library: Library, metadata_id: int) -> None:
        """视频放回后重新登记 (外挂字幕随目录扫描识别); 登记失败只记日志, 文件已在原位, 下次刷新会登记."""
        video = Path(archive.video.path)
        try:
            media = await register_media_file(self._repo, archive.library_id, video, library=library)
            assert media.id is not None
            await finalize_media_file(self._repo, media.id, metadata_id)
        except Exception:
            logger.exception("discard restore register failed", video=str(video))


@dataclass(frozen=True, slots=True)
class MovieNfoBackfillEntry:
    """补齐 movie.nfo 时一部弃置片的一个文件夹的结果."""

    metadata_id: int
    number: str
    folder: str
    outcome: MirrorOutcome
    reason: str | None = None
    notes: list[str] = field(default_factory=list)


_BACKFILL_PAGE = 500


async def backfill_movie_nfo(repo: Repository, *, library_locks: LibraryTaskLocks) -> list[MovieNfoBackfillEntry]:
    """给弃置记录里仍处于弃置状态的影片补写 ``movie.nfo`` (只能由用户经接口触发; 不联网、不改数据库).

    逐部影片、逐个原视频所在文件夹处理, 规则同弃置当时的补写 (只剩这一部片才写、别人写的 movie.nfo 不覆盖).
    库里有整理 / 删除 / 弃置任务持锁时那个文件夹跳过并写明原因.
    """
    libraries: dict[int, Library | None] = {}
    entries: list[MovieNfoBackfillEntry] = []
    offset = 0
    while True:
        page, _ = await repo.list_metadata(discarded=True, offset=offset, limit=_BACKFILL_PAGE)
        if not page:
            break
        offset += len(page)
        for metadata in page:
            assert metadata.id is not None
            entries.extend(await _backfill_one(repo, library_locks, metadata, libraries))
        if len(page) < _BACKFILL_PAGE:
            break
    return entries


async def _backfill_one(
    repo: Repository,
    locks: LibraryTaskLocks,
    metadata: Metadata,
    libraries: dict[int, Library | None],
) -> list[MovieNfoBackfillEntry]:
    assert metadata.id is not None
    try:
        record = DiscardRecord.model_validate(metadata.discard or {})
    except ValidationError:
        return [
            MovieNfoBackfillEntry(
                metadata.id, metadata.number, "", MirrorOutcome.FAILED, reason="弃置记录已损坏, 不知道原视频位置"
            )
        ]
    entries: list[MovieNfoBackfillEntry] = []
    seen: set[Path] = set()
    for archive in record.archives:
        video = Path(archive.video.path)
        if video.parent in seen:
            continue
        seen.add(video.parent)
        if archive.library_id not in libraries:
            libraries[archive.library_id] = await repo.get_library(archive.library_id)
        library = libraries[archive.library_id]
        lock = await locks.get(archive.library_id)
        if lock.locked():
            entries.append(
                MovieNfoBackfillEntry(
                    metadata.id,
                    metadata.number,
                    str(video.parent),
                    MirrorOutcome.FAILED,
                    reason="该库有整理 / 删除 / 弃置任务正在执行, 已跳过, 请稍后重试",
                )
            )
            continue
        async with lock:
            results = await _ensure_movie_nfos([(video, library, None)])
        entries.extend(
            MovieNfoBackfillEntry(
                metadata.id, metadata.number, str(video.parent), result.outcome, result.reason, result.warnings
            )
            for result in results
        )
    if not entries:
        entries.append(
            MovieNfoBackfillEntry(metadata.id, metadata.number, "", MirrorOutcome.NO_NFO, reason="弃置记录里没有视频")
        )
    return entries
