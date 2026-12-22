"""DISCARD / DISCARD_RESTORE: 弃置影片 (视频打成 rar 放进等待上传文件夹, 再从媒体库移走) 与撤销.

文件侧的预检、打包校验与暂存见 ``library/discard.py``, rar 调用见 ``library/rar.py``; 这里负责库锁、
数据库、NFO 标签与进度. 顺序是安全不变量: 全部 rar 校验通过并改成正式名之后才碰原文件, 原文件先改暂存名
(可整批放回), 数据库写成功之后才真正删除; 任何一步失败都回退到「原文件原样、压缩包撤掉」.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from pydantic import ValidationError

from ..config import DiscardConfig, HotSettings
from ..config.manager import DiscardPackKind
from ..db.discard import DiscardedArchive, DiscardedMember, DiscardRecord, PackFile
from ..db.models import Library, MediaFile, Metadata, TaskErrorKind
from ..javlibrary_sync.codes import number_key
from ..library import discard as files
from ..library.discard_pack import internal_path_for, measure_pack, pack_stems, pack_tool
from ..library.outputs import output_owner
from ..library.pack_locate import recorded_name
from ..library.rar import RarError, RarTool, password_fingerprint
from ..media.discard_data import discard_film_resources, restore_film_resources
from ..media.discard_internal import PreparedRestore, apply_restore, pack_internal, prepare_restore
from ..media.movie_nfo import MirrorOutcome
from ..media.nfo import hash_value
from ..media.nfo_marks import FileMarksNfoOutcome, FileMarksNfoResult, patch_nfo_discard_mark
from ..organize.subtitles import discover_subtitles
from ..parsing.file_info import parse_file_info
from ..utils.threads import existing_disk_path
from ._common import LibraryTaskLocks, finalize_media_file, register_media_file
from .discard_data_pack import build_pack_material, write_data
from .discard_movie_nfo import combine_mirror, ensure_movie_nfos, mirror_notes, remove_movie_nfos
from .duration_review import recheck_after_removal
from .models import DiscardPayload, DiscardRestorePayload, DiscardRestoreResult, DiscardResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore

logger = structlog.get_logger()

__all__ = ["DiscardHandler", "DiscardRestoreHandler", "build_tool"]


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
    return pack_tool(config, DiscardPackKind.VIDEO)


def _restore_tools(base: RarTool, config: DiscardConfig, archive: DiscardedArchive) -> tuple[RarTool, list[RarTool]]:
    """撤销时这个视频包该用的 rar 工具: ``(确定的工具, 待逐个试的工具)``, 二者只有一个有内容.

    记录里有钥匙编号或密码指纹就按它找 (编号优先); 找不到不动压缩包, 直接报错, 不拿别的钥匙试.
    两样都没有 (未加密或早于指纹的旧记录) 依次试已知密码与空密码.
    """
    if archive.key_id is not None or archive.password_id is not None:
        password = config.find_password(archive.key_id, archive.password_id)
        if password is None:
            raise files.DiscardError(
                f"{Path(archive.archive_path).name}: 这个压缩包用的密码已不在设置里, 请把当时的密码填回 rar 密码后重试"
            )
        return replace(base, password=password), []
    return base, [replace(base, password=password) for password in [*config.known_passwords(), ""]]


async def _lock_libraries(stack: AsyncExitStack, locks: LibraryTaskLocks, library_ids: Sequence[int]) -> None:
    """按库 id 升序取库锁 (与 ORGANIZE / DELETE 共用, 避免死锁)."""
    for library_id in sorted(set(library_ids)):
        await stack.enter_async_context(await locks.get(library_id))


async def _nfo_mark(
    video: Path, library: Library | None, config: HotSettings, *, discarded: bool
) -> FileMarksNfoResult:
    """给视频旁的 NFO 加 / 去「弃置」标签; 失败只记日志 (NFO 不是弃置的前提)."""
    try:
        # 成果清单依据: 弃置标记只改 discarded 一个字段 (改前 = 相反的取值), 其余字段继承原来的.
        with output_owner(basis_patch={"discarded": (hash_value(not discarded), hash_value(discarded))}):
            result = await patch_nfo_discard_mark(
                video,
                discarded=discarded,
                options=config.nfo,
                trailer_pattern=library.trailer_pattern if library is not None else None,
                library_root=Path(library.root_for(video)) if library is not None else None,
            )
    except Exception:
        logger.warning("discard nfo mark failed", video=str(video), exc_info=True)
        return FileMarksNfoResult(outcome=FileMarksNfoOutcome.FAILED)
    if result.outcome is FileMarksNfoOutcome.FAILED:
        logger.warning("discard nfo mark failed", video=str(video), reason=result.reason)
    else:
        logger.info("discard nfo mark", video=str(video), outcome=str(result.outcome))
    return result


def _error_kind(exc: Exception) -> TaskErrorKind | None:  # (fork)
    """按异常类型给失败原因类别: 目标影片已不存在的永久性失败不给重试."""
    return TaskErrorKind.TARGET_MISSING if isinstance(exc, files.DiscardTargetMissing) else None


def _combine(results: Sequence[FileMarksNfoResult]) -> str:
    """多个 NFO 的结果合成一个取值: 有失败报失败, 有改动报改动, 否则取第一个 (没有 NFO 时为 no_nfo)."""
    outcomes = [result.outcome for result in results]
    for wanted in (FileMarksNfoOutcome.FAILED, FileMarksNfoOutcome.CHANGED):
        if wanted in outcomes:
            return str(wanted)
    return str(outcomes[0]) if outcomes else str(FileMarksNfoOutcome.NO_NFO)


def _load_record(metadata: Metadata, *, strict: bool) -> DiscardRecord:
    """读出弃置记录; 记录损坏时只清状态的路径照常继续 (按空记录), 其余报错."""
    try:
        return DiscardRecord.model_validate(metadata.discard or {})
    except ValidationError as exc:
        if strict:
            raise files.DiscardError("弃置记录已损坏, 只能清除弃置状态") from exc
        return DiscardRecord()


class DiscardHandler(TaskHandler[DiscardPayload, DiscardResult]):
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        library_locks: LibraryTaskLocks | None = None,
        resource_store: ResourceStore | None = None,
    ) -> None:
        super().__init__(payload_t=DiscardPayload, result_t=DiscardResult)
        self._repo = repo
        self._hot = hot
        self._store = resource_store  # (fork) 弃置片在数据目录里的文件挪进 discarded/; 测试里可不给
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def handle(self, payload: DiscardPayload) -> TaskResult[DiscardResult]:
        try:
            return await self._discard(payload)
        except (files.DiscardError, RarError) as exc:
            logger.warning("discard refused", metadata_id=payload.metadata_id, error=str(exc))
            return TaskResult(False, error=str(exc), error_kind=_error_kind(exc))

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
                    library_root=Path(library.root_for(video)),
                    video=video,
                    subtitles=tuple(subtitles),
                )
            )
        return sources

    async def _discard(self, payload: DiscardPayload) -> TaskResult[DiscardResult]:
        metadata = await self._repo.get_metadata(payload.metadata_id)
        if metadata is None:
            raise files.DiscardTargetMissing(f"影片 {payload.metadata_id} 不存在")
        if metadata.discarded_at is not None:
            raise files.DiscardError("该影片已是弃置状态")
        config = self._hot.discard
        tool = build_tool(config)
        all_libraries = await self._repo.list_libraries()
        archive_root = await asyncio.to_thread(
            files.check_archive_root, config.archive_root, [Path(r) for lib in all_libraries for r in lib.roots]
        )

        async with AsyncExitStack() as stack:
            # 先按库取锁再读文件行: 锁内看到的才是定稿.
            first = await self._repo.get_media_by_metadata_id(payload.metadata_id)
            await _lock_libraries(stack, self._locks, [m.library_id for m in first])
            media_files, libraries = await self._collect(metadata)
            sources = await self._sources(media_files, libraries)
            names = await self._pack_names(metadata, sources)
            plans = await asyncio.to_thread(
                files.precheck_sources, sources, archive_root, config.recovery_percent, names
            )
            reserved = await self._reserve_packs(metadata, config, plans)
            try:
                return await self._execute(payload, metadata, config, tool, archive_root, media_files, libraries, plans)
            finally:  # 正式登记过的占位已转正, 这里只撤没用上的
                await asyncio.shield(self._repo.release_discard_packs(reserved))

    async def _pack_names(self, metadata: Metadata, sources: Sequence[files.SourceFile]) -> list[str]:
        """(fork) 每个视频的包名 (规则见 ``pack_stems``); 避开这部片已经传到 115 的包名."""
        uploaded = {
            Path(recorded_name(pack.path)).stem
            for pack in await self._repo.list_discard_packs()
            if pack.uploaded_at is not None
            and pack.retired_at is None
            and (pack.number.casefold(), pack.variant) == (metadata.number.casefold(), metadata.variant)
        }
        cds = [parse_file_info(text=source.video.stem).cd for source in sources]
        return pack_stems(metadata.number, metadata.variant, cds, uploaded)

    async def _reserve_packs(
        self, metadata: Metadata, config: DiscardConfig, plans: Sequence[files.PackPlan]
    ) -> list[str]:
        """(fork) 打包前把要写的每个包的钥匙占住, 返回占位路径."""
        keys = {kind: config.key_id_for(config.password_for(kind)) for kind in DiscardPackKind}
        packs: list[tuple[str, str, str | None]] = []
        for plan in plans:
            packs.append(("video", str(plan.archive), keys[DiscardPackKind.VIDEO]))
            packs.append(("data", str(plan.data_path), keys[DiscardPackKind.DATA]))
            if self._store is not None:
                packs.append(("internal", str(internal_path_for(plan.archive)), keys[DiscardPackKind.INTERNAL]))
        await self._repo.reserve_discard_packs(metadata.number, metadata.variant, packs)
        return [path for _kind, path, _key in packs]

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
        # (fork) 每个 rar 旁再放一个 .data 包 (项目数据); 写不成就连 rar 一起撤掉, 原文件还没动
        discarded_at = datetime.now(UTC)
        writing = asyncio.ensure_future(self._write_data_packs(payload, metadata, plans, discarded_at))
        try:
            data_keys = await asyncio.shield(writing)
            packs = await self._measure_packs(plans, cancel)
        except BaseException as exc:
            # 取消时先等写包那一步做完, 否则撤 rar 之后它还会留下一个孤立的包
            await asyncio.wait({writing})
            await asyncio.shield(asyncio.to_thread(files.remove_archives, plans))
            if isinstance(exc, (OSError, ValueError, RarError)):
                raise files.DiscardError(f"写 .data 包失败, 已撤掉压缩包, 原文件未动: {exc}") from exc
            raise
        # 从这里起动原文件: 整段不可被取消打断, 否则会停在「原文件已改名、数据库未记」的中间态.
        keys = (password_id, config.key_id_for(tool.password), data_keys)
        return await asyncio.shield(self._commit(payload, media_files, libraries, plans, keys, discarded_at, packs))

    @staticmethod
    async def _measure_packs(plans: Sequence[files.PackPlan], cancel: threading.Event) -> dict[str, PackFile]:
        """(fork) 视频包与 ``.data`` 的大小和 SHA-1 (上传到 115 时用). 还没动原文件, 要读完整个大文件, 所以放在这里、可以取消."""
        packs: dict[str, PackFile] = {}
        for plan in plans:
            for path in (plan.archive, plan.data_path):
                packs[str(path)] = await _in_thread(cancel, measure_pack, path, cancel)
        return packs

    async def _commit(
        self,
        payload: DiscardPayload,
        media_files: Sequence[MediaFile],
        libraries: dict[int, Library],
        plans: list[files.PackPlan],
        keys: tuple[str | None, str | None, tuple[str | None, str | None]],
        discarded_at: datetime,
        packs: dict[str, PackFile],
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
                archives=[self._archive_record(plan, keys) for plan in plans],
            )
            media_ids = [m.id for m in media_files if m.id is not None]
            updated = await self._repo.apply_metadata_discard(
                payload.metadata_id, record, media_ids, at=discarded_at, packs=packs
            )
            if updated is None:
                raise files.DiscardError("写入弃置状态失败 (影片已被删除或已是弃置状态), 原文件已放回")
            committed = True
        except BaseException:
            if not committed:
                await asyncio.to_thread(self._rollback, staged, plans)
            raise
        # 文件行随弃置删掉 (连带删了挂在上面的片长审核): 这部影片若还剩没弃置的文件, 重判它们的片长.
        await recheck_after_removal(self._repo, self._hot.video_info, [payload.metadata_id])
        await self._move_cached_files(payload.metadata_id)
        pack_notes = await self._pack_cached_files(payload.metadata_id, record)
        leftovers = await asyncio.to_thread(files.delete_staged, staged, plans)
        for problem in leftovers:
            logger.error("discard staged file not removed", detail=problem)
        marks = [
            await _nfo_mark(plan.source.video, libraries.get(plan.source.library_id), self._hot, discarded=True)
            for plan in plans
        ]
        # 正片挪走、NFO 加过标签之后, 影片文件夹里若只剩这一部片, 补一份 movie.nfo (Emby 才读得到完整元数据).
        metadata = await self._repo.get_metadata(payload.metadata_id)
        mirrors = await ensure_movie_nfos(
            [
                (plan.source.video, libraries.get(plan.source.library_id), mark.path)
                for plan, mark in zip(plans, marks, strict=True)
            ],
            self._hot,
            number=metadata.number if metadata is not None else None,
        )
        await self.report_progress(total, total, "")
        result = DiscardResult(
            metadata_id=payload.metadata_id,
            archives=[str(plan.archive) for plan in plans],
            moved_files=len(staged),
            bytes_moved=sum(plan.total_size for plan in plans),
            nfo=_combine(marks),
            movie_nfo=combine_mirror(mirrors),
            notes=[*mirror_notes(mirrors), *pack_notes],
            leftovers=leftovers,
        )
        logger.info("discard done", metadata_id=payload.metadata_id, archives=len(plans), moved=len(staged))
        return TaskResult(True, result=result)

    async def _move_cached_files(self, metadata_id: int) -> None:
        """(fork) 数据目录里属于这部片的缓存文件挪进 ``discarded/``; 失败只记日志 (下次启动的对账会补挪), 不影响弃置."""
        if self._store is None:
            return
        try:
            meta = await self._repo.get_metadata(metadata_id)
            if meta is not None:
                await discard_film_resources(self._repo, self._store, meta)
        except Exception:
            logger.warning("discarded film resources move failed", metadata_id=metadata_id, exc_info=True)

    async def _pack_cached_files(self, metadata_id: int, record: DiscardRecord) -> list[str]:
        """(fork) 本机缓存打成 ``.internal`` 放到 rar 旁, 校验通过后删本机. 打不成文件留在 ``discarded/``, 提示用户补写."""
        if self._store is None:
            return []
        try:
            meta = await self._repo.get_metadata(metadata_id)
            if meta is not None:
                await pack_internal(self._repo, self._store, self._hot.discard, meta, record)
        except Exception as exc:
            logger.warning("discarded film cache not packed", metadata_id=metadata_id, error=str(exc))
            return [f"本机缓存文件还没打成 .internal (留在数据目录的 discarded/), 可在任务页补写: {exc}"]
        return []

    async def _write_data_packs(
        self, payload: DiscardPayload, metadata: Metadata, plans: Sequence[files.PackPlan], discarded_at: datetime
    ) -> tuple[str | None, str | None]:
        """(fork) 在每个 rar 旁写 ``.data`` 包: ``metadata.json`` (字段与来源、演员与别名、分类、弃置原因与评价与时间、项目版本、格式版本)、
        项目生成的 NFO、封面和海报. 各个 rar 旁的包内容相同, 靠文件名 (同 rar) 区分多版本. 返回 (密码指纹, 钥匙编号)."""
        material = await build_pack_material(
            self._repo,
            self._hot,
            self._store,
            metadata,
            reasons=payload.reasons,
            comment=payload.comment,
            discarded_at=discarded_at,
        )
        keys: tuple[str | None, str | None] = (None, None)
        for plan in plans:
            keys = await write_data(self._hot.discard, plan.data_path, material)
            plan.data_written = True
            logger.info("discard data pack written", path=str(plan.data_path), images=len(material.images))
        return keys

    @staticmethod
    def _archive_record(
        plan: files.PackPlan, keys: tuple[str | None, str | None, tuple[str | None, str | None]]
    ) -> DiscardedArchive:
        password_id, key_id, (data_password_id, data_key_id) = keys
        source = plan.source
        return DiscardedArchive(
            library_id=source.library_id,
            archive_path=str(plan.archive),
            data_path=str(plan.data_path) if plan.data_written else None,
            video=DiscardedMember(path=str(source.video), size=plan.snapshots[source.video].size),
            subtitles=[DiscardedMember(path=str(sub), size=plan.snapshots[sub].size) for sub in source.subtitles],
            password_id=password_id,
            key_id=key_id,
            data_password_id=data_password_id,
            data_key_id=data_key_id,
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
    def __init__(
        self,
        repo: Repository,
        hot: HotSettings,
        *,
        library_locks: LibraryTaskLocks | None = None,
        resource_store: ResourceStore | None = None,
    ) -> None:
        super().__init__(payload_t=DiscardRestorePayload, result_t=DiscardRestoreResult)
        self._repo = repo
        self._hot = hot
        self._store = resource_store  # (fork)
        self._locks = library_locks if library_locks is not None else LibraryTaskLocks()

    async def handle(self, payload: DiscardRestorePayload) -> TaskResult[DiscardRestoreResult]:
        try:
            return await self._restore(payload)
        except (files.DiscardError, RarError) as exc:
            logger.warning("discard restore refused", metadata_id=payload.metadata_id, error=str(exc))
            return TaskResult(False, error=str(exc), error_kind=_error_kind(exc))

    async def _restore(self, payload: DiscardRestorePayload) -> TaskResult[DiscardRestoreResult]:
        metadata = await self._repo.get_metadata(payload.metadata_id)
        if metadata is None:
            raise files.DiscardTargetMissing(f"影片 {payload.metadata_id} 不存在")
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

    async def _has_video(self, metadata_id: int) -> bool:
        """这部片在库里有视频文件 (重新下载到手)."""
        meta = await self._repo.get_metadata(metadata_id)
        if meta is None:
            return False
        info = (await self._repo.download_library_info([meta.number])).get(number_key(meta.number))
        return info is not None and info.has_video

    async def _clear_only(
        self, payload: DiscardRestorePayload, record: DiscardRecord, libraries: dict[int, Library]
    ) -> TaskResult[DiscardRestoreResult]:
        # 入口判断过压缩包, 但提交到执行之间可能变了 (包回来了、盘掉线了): 清状态前用同一套判断再核对一次,
        # 否则会清掉记录而留下没人指向的压缩包.
        archive_root = self._hot.discard.archive_root
        probe = files.RootProbe()
        # (fork) 重新下载到手 (这部片在库里又有视频了): 压缩包还在也允许只清状态, 压缩包不碰, 指向另记在下载请求表里
        redownloaded = await self._has_video(payload.metadata_id)
        sizes = await self._repo.discard_pack_sizes([a.archive_path for a in record.archives])
        for archive in record.archives:
            check = await asyncio.to_thread(
                files.check_archive, archive.archive_path, archive_root, probe, size=sizes.get(archive.archive_path)
            )
            if check.state is files.ArchiveState.PRESENT and redownloaded:
                continue
            if check.state is files.ArchiveState.PRESENT:
                raise files.DiscardError(f"压缩包还在, 不能只清除弃置状态, 请直接撤销弃置放回: {check.path}")
            if check.state is not files.ArchiveState.MISSING:
                raise files.DiscardError(check.describe(archive.archive_path, archive_root))
        present = [
            archive for archive in record.archives if await asyncio.to_thread(Path(archive.video.path).parent.is_dir)
        ]
        # 只清状态: 文件没放回, 影片仍是只剩预告片的样子, movie.nfo 副本保留 (Emby 靠它读元数据);
        # 下面去「弃置」标签时经 NFO 写出口把副本同步成不带标签的版本.
        marks = [
            await _nfo_mark(Path(archive.video.path), libraries.get(archive.library_id), self._hot, discarded=False)
            for archive in present
        ]
        if redownloaded and record.archives:
            meta = await self._repo.get_metadata(payload.metadata_id)
            if meta is not None:
                await self._repo.download_keep_archives(
                    meta.number, [a.model_dump(mode="json") for a in record.archives], datetime.now(UTC)
                )
        try:
            prepared, notes, pending = await self._prepare_internal(payload.metadata_id, record)
        except (files.DiscardError, RarError) as exc:
            prepared, notes, pending = None, [f".internal 里的缓存没有还原, 包仍保留, 可稍后补做: {exc}"], True
        try:
            applied, apply_failed = await self._apply_internal(prepared)
            notes = [*notes, *applied]
            await self._repo.clear_metadata_discard(payload.metadata_id)
            await self._move_cached_files_back(payload.metadata_id)
            await self._record_internal_state(payload.metadata_id, prepared, pending or apply_failed)
        finally:
            if prepared is not None:
                prepared.close()
        logger.info("discard state cleared without restoring files", metadata_id=payload.metadata_id)
        return TaskResult(
            True,
            result=DiscardRestoreResult(
                metadata_id=payload.metadata_id,
                cleared_only=True,
                nfo=_combine(marks),
                movie_nfo=str(MirrorOutcome.UNCHANGED),
                notes=notes,
            ),
        )

    async def _extract_and_place(
        self, payload: DiscardRestorePayload, record: DiscardRecord, libraries: dict[int, Library]
    ) -> TaskResult[DiscardRestoreResult]:
        if not record.archives:
            raise files.DiscardError("弃置记录里没有压缩包, 只能清除弃置状态")
        config = self._hot.discard
        base_tool = build_tool(config)
        resolved: list[tuple[Path, RarTool, list[RarTool]]] = []
        cancel = threading.Event()
        sizes = await self._repo.discard_pack_sizes([a.archive_path for a in record.archives])
        for archive in record.archives:
            if archive.library_id not in libraries:
                raise files.DiscardError(f"视频原所属的媒体库已不存在: {archive.video.path}")
            if await self._repo.get_media_file_by_path(archive.video.path) is not None:
                raise files.DiscardError(f"原位置已有同路径的文件记录, 不覆盖: {archive.video.path}")
            # 指纹比对是慢哈希, 放进线程.
            tool, probe = await asyncio.to_thread(_restore_tools, base_tool, config, archive)
            # (fork) 登记位置没有时按文件名在等待上传文件夹下找 (从 115 取回的)
            pack = await _in_thread(
                cancel,
                files.locate_archive,
                archive.archive_path,
                [(Path(m.path).name, m.size) for m in archive.members],
                probe or [tool],
                config.archive_root,
                sizes.get(archive.archive_path),
                cancel=cancel,
            )
            resolved.append((pack, tool, probe))
        temps: list[Path] = []
        total = len(record.archives)
        # (fork) .internal 先解开 (密码找不到就在动任何文件之前停下)
        prepared, notes, pending = await self._prepare_internal(payload.metadata_id, record)
        try:
            moves: list[tuple[Path, Path]] = []
            for index, (archive, (pack, tool, probe)) in enumerate(
                zip(record.archives, resolved, strict=True), start=1
            ):
                await self.report_progress(index - 1, total, archive.video.path)
                messages: list[str] = []
                temp = await _in_thread(
                    cancel,
                    files.extract_for_restore,
                    pack,
                    [(Path(m.path).name, m.size) for m in archive.members],
                    tool,
                    cancel=cancel,
                    log=messages.append,
                    probe=probe,
                )
                temps.append(temp)
                for line in messages:
                    logger.info("discard restore step", archive=str(pack), detail=line)
                moves.extend((temp / Path(m.path).name, Path(m.path)) for m in archive.members)
            # 放回、登记与清状态不可被取消打断, 否则会停在「文件已放回、状态还是弃置」.
            return await asyncio.shield(
                self._place_and_finish(payload, record, libraries, moves, prepared, notes, pending)
            )
        finally:
            if prepared is not None:
                prepared.close()
            for temp in temps:
                await asyncio.shield(asyncio.to_thread(files.remove_restore_dir, temp))

    async def _place_and_finish(
        self,
        payload: DiscardRestorePayload,
        record: DiscardRecord,
        libraries: dict[int, Library],
        moves: Sequence[tuple[Path, Path]],
        prepared: PreparedRestore | None,
        notes: list[str],
        pending: bool,
    ) -> TaskResult[DiscardRestoreResult]:
        total = len(record.archives)
        library_roots = [Path(root) for lib in libraries.values() for root in lib.roots]
        await asyncio.to_thread(files.place_back, moves, library_roots)
        logger.info("discard restore files placed", files=len(moves))
        restored: list[str] = []
        for archive in record.archives:
            await self._register(archive, libraries[archive.library_id], payload.metadata_id)
            restored.extend(member.path for member in archive.members)
        # 正片已放回: 先删 movie.nfo 副本 (正片在了, 不再需要), 再去标签.
        mirrors = await remove_movie_nfos(
            [(Path(archive.video.path).parent, libraries[archive.library_id]) for archive in record.archives]
        )
        marks = [
            await _nfo_mark(Path(archive.video.path), libraries[archive.library_id], self._hot, discarded=False)
            for archive in record.archives
        ]
        applied, failed = await self._apply_internal(prepared)
        notes = [*notes, *applied]
        await self._repo.clear_metadata_discard(payload.metadata_id)
        await self._move_cached_files_back(payload.metadata_id)
        await self._record_internal_state(payload.metadata_id, prepared, pending or failed)
        await self.report_progress(total, total, "")
        logger.info("discard restore done", metadata_id=payload.metadata_id, restored=len(restored))
        return TaskResult(
            True,
            result=DiscardRestoreResult(
                metadata_id=payload.metadata_id,
                restored=restored,
                nfo=_combine(marks),
                movie_nfo=combine_mirror(mirrors),
                notes=[*mirror_notes(mirrors), *notes],
            ),
        )

    async def _prepare_internal(
        self, metadata_id: int, record: DiscardRecord
    ) -> tuple[PreparedRestore | None, list[str], bool]:
        """(fork) 解开 ``.internal``, 返回 (内容, 提示, 是否要等以后补做). 包不在本机 (传到 115 后清了) 照常撤销, 标成待补:
        取回后在详情页补做. 密码找不到、包坏了抛错, 什么都不动."""
        meta = await self._repo.get_metadata(metadata_id)
        if self._store is None or meta is None:
            return None, [], False
        paths = [a.internal_path for a in record.archives if a.internal_path]
        sizes = await self._repo.discard_pack_sizes(paths)
        try:
            prepared = await asyncio.to_thread(
                prepare_restore, self._hot.discard, record, (meta.number, meta.variant), sizes
            )
        except FileNotFoundError as exc:
            return None, [f".internal 不在本机, 缓存的图片与预告没有还原, 取回后可在详情页补做: {exc}"], True
        except (OSError, ValueError, KeyError) as exc:
            raise files.DiscardError(f"读 .internal 包失败: {exc}") from exc
        return prepared, [], False

    async def _record_internal_state(self, metadata_id: int, prepared: PreparedRestore | None, pending: bool) -> None:
        """(fork) 没还原成的缓存包标成待补, 还原成的标回 ``active``; 没有缓存包可还原的不动."""
        meta = await self._repo.get_metadata(metadata_id)
        if meta is not None and (pending or prepared is not None):
            state = "restore_pending" if pending else "active"
            await self._repo.set_internal_pack_state(meta.number, meta.variant, state)

    async def _apply_internal(self, prepared: PreparedRestore | None) -> tuple[list[str], bool]:
        """返回 ``(提示, 是否没还原成)``."""
        if prepared is None or self._store is None:
            return [], False
        try:
            outcome = await apply_restore(self._store, prepared)
        except Exception as exc:
            logger.warning("internal pack restore failed", error=str(exc), exc_info=True)
            return [f"从 .internal 还原缓存文件失败, 包仍保留, 可在详情页补做: {exc}"], True
        if outcome.conflicts:
            return [f"{outcome.conflicts} 个缓存文件原位置已有不同内容或清单项不可用, 保留现有的"], False
        return [], False

    async def _move_cached_files_back(self, metadata_id: int) -> None:
        """(fork) 取消弃置: 数据目录里这部片的缓存文件从 ``discarded/`` 挪回原处; 失败只记日志 (下次启动的对账会补)."""
        if self._store is None:
            return
        try:
            meta = await self._repo.get_metadata(metadata_id)
            if meta is not None:
                await restore_film_resources(self._repo, self._store, meta)
        except Exception:
            logger.warning("discarded film resources restore failed", metadata_id=metadata_id, exc_info=True)

    async def _register(self, archive: DiscardedArchive, library: Library, metadata_id: int) -> None:
        """视频放回后重新登记 (外挂字幕随目录扫描识别); 登记失败只记日志, 文件已在原位, 下次刷新会登记."""
        video = Path(archive.video.path)
        try:
            media = await register_media_file(self._repo, archive.library_id, video, library=library)
            assert media.id is not None
            await finalize_media_file(self._repo, media.id, metadata_id)
        except Exception:
            logger.exception("discard restore register failed", video=str(video))
