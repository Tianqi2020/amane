"""DISCARD / DISCARD_RESTORE: 弃置影片 (视频打成 rar 放进等待上传文件夹, 再从媒体库移走) 与撤销.

文件侧的预检、打包校验与暂存见 ``library/discard.py``, rar 调用见 ``library/rar.py``; 这里负责库锁、
数据库、NFO 标签与进度. 顺序是安全不变量: 全部 rar 校验通过并改成正式名之后才碰原文件, 原文件先改暂存名
(可整批放回), 数据库写成功之后才真正删除; 任何一步失败都回退到「原文件原样、压缩包撤掉」.
"""

from __future__ import annotations

import asyncio
import os
import threading
from contextlib import AsyncExitStack
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from pydantic import ValidationError

from .. import task_issues  # (fork)
from ..cloud115.parts import special_of
from ..config import DiscardConfig, HotSettings
from ..config.manager import DiscardPackKind
from ..db.discard import DiscardedArchive, DiscardedMember, DiscardRecord, PackFile
from ..db.holds import HELD_LABEL, ProcessingHeld
from ..db.models import Library, MediaFile, Metadata, TaskErrorKind
from ..javlibrary_sync.codes import number_key
from ..library import discard as files
from ..library import op_intents
from ..library.discard_pack import pack_stems, pack_tool
from ..library.outputs import output_owner
from ..library.pack_io import MEDIA_NAME, verify_unchanged
from ..library.pack_locate import recorded_name
from ..library.rar import RarError, RarTool, locate_rar
from ..media.discard_data import discard_film_resources, restore_film_resources
from ..media.discard_internal import PreparedRestore, apply_restore, pack_internal, prepare_restore
from ..media.movie_nfo import MirrorOutcome
from ..media.nfo import hash_value
from ..media.nfo_marks import FileMarksNfoOutcome, FileMarksNfoResult, patch_nfo_discard_mark
from ..media.packs import Packed, PackJob, in_thread, pack_files, withdraw_packs
from ..media.video_probe import media_report, probe_video_size
from ..organize.subtitles import discover_subtitles
from ..parsing.file_info import parse_file_info
from ..utils.path import path_key
from ..utils.settle import settle_before_cancel  # (fork)
from ..utils.threads import existing_disk_path
from ._common import LibraryTaskLocks, finalize_media_file, register_media_file
from .discard_data_pack import build_pack_material, data_job
from .discard_leftovers import find_leftovers
from .discard_movie_nfo import combine_mirror, ensure_movie_nfos, mirror_notes, remove_movie_nfos
from .duration_review import recheck_after_removal
from .models import DiscardPayload, DiscardRestorePayload, DiscardRestoreResult, DiscardResult
from .protocol import TaskHandler, TaskResult

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..db.repository import Repository
    from ..media.resource_store import ResourceStore
    from ..parsing.file_info import VideoSize

logger = structlog.get_logger()


def _has_size(path: str, size: int) -> bool:
    try:
        return Path(path).stat().st_size == size
    except OSError:
        return False


__all__ = ["DiscardHandler", "DiscardRestoreHandler", "build_tool"]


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
        except ProcessingHeld:  # (fork) 执行途中才加的标记: 包已撤掉, 原文件未动
            return TaskResult(True, result=DiscardResult(metadata_id=payload.metadata_id, held=1, notes=[HELD_LABEL]))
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

    async def _held_discard(self, metadata_id: int) -> TaskResult[DiscardResult] | None:
        """(fork) 暂停处理: 不打包、不移走、不删."""
        if not await self._repo.held_metadata_ids([metadata_id]):
            return None
        logger.info("discard skipped, processing hold", metadata_id=metadata_id)
        return TaskResult(True, result=DiscardResult(metadata_id=metadata_id, held=1, notes=[HELD_LABEL]))

    async def _discard(self, payload: DiscardPayload) -> TaskResult[DiscardResult]:
        if (skipped := await self._held_discard(payload.metadata_id)) is not None:  # (fork)
            return skipped
        metadata = await self._repo.get_metadata(payload.metadata_id)
        if metadata is None:
            raise files.DiscardTargetMissing(f"影片 {payload.metadata_id} 不存在")
        if metadata.discarded_at is not None:
            raise files.DiscardError("该影片已是弃置状态")
        config = self._hot.discard
        await asyncio.to_thread(locate_rar, config.rar_path)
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
            # (fork) 上次弃置后撤销留下的包: 沿用或移进回收目录
            old = await find_leftovers(self._repo, config, metadata, sources, archive_root, names)
            plans = await asyncio.to_thread(
                files.precheck_sources, sources, archive_root, config.recovery_percent, names, old.replaceable
            )
            await old.clear(archive_root)
            return await self._execute(
                payload, metadata, config, archive_root, media_files, libraries, plans, old.reuse
            )

    async def _pack_names(self, metadata: Metadata, sources: Sequence[files.SourceFile]) -> list[str]:
        """(fork) 每个视频的包名 (规则见 ``pack_stems``); 避开这部片没退役、又已传到 115 或本机已经没有的包名 (可能传走了没回填)."""
        packs = [
            pack
            for pack in await self._repo.list_discard_packs()
            if pack.retired_at is None
            and pack.state != "writing"
            and (pack.number.casefold(), pack.variant) == (metadata.number.casefold(), metadata.variant)
        ]
        taken = await asyncio.to_thread(
            lambda: {
                Path(recorded_name(pack.path)).stem
                for pack in packs
                if pack.uploaded_at is not None or not Path(pack.path).is_file()
            }
        )
        cds = [  # 特典记负号, 不占分集号
            special
            if (special := special_of(source.video.stem)) is not None
            else parse_file_info(text=source.video.stem).cd
            for source in sources
        ]
        return pack_stems(metadata.number, metadata.variant, cds, taken)

    async def _execute(
        self,
        payload: DiscardPayload,
        metadata: Metadata,
        config: DiscardConfig,
        archive_root: Path,
        media_files: Sequence[MediaFile],
        libraries: dict[int, Library],
        plans: list[files.PackPlan],
        reused: Mapping[Path, Packed],
    ) -> TaskResult[DiscardResult]:
        discarded_at = datetime.now(UTC)
        packed: list[Packed] = []
        # (fork) 动手前记下: 强杀后启动时按它收尾或退回 (handlers/op_recovery.py). 下面的包与原文件都还没写 / 动.
        token = op_intents.begin(
            "discard",
            metadata_id=payload.metadata_id,
            number=metadata.number,
            # 只记本次新写的包 (视频包与 .data): 位置上已经有的 (以前留下的) 恢复时绝不删.
            packs=await asyncio.to_thread(
                lambda: [str(x) for p in plans for x in (p.archive, p.data_path) if not os.path.lexists(x)]
            ),
            videos=[str(plan.archive) for plan in plans],
            archive_root=str(archive_root),
            partials=[str(path) for plan in plans for path in (plan.archive, plan.data_path)],
            members=[
                {"path": str(m), "size": plan.snapshots[m].size, "library_root": str(plan.source.library_root)}
                for plan in plans
                for m in plan.source.members
            ],
        )
        pictures = {plan.archive: await probe_video_size(plan.source.video) for plan in plans}  # (fork)
        try:
            fresh = [plan for plan in plans if plan.archive not in reused]  # (fork)
            packed = await self._pack_videos(metadata, config, archive_root, fresh) if fresh else []
            logger.info("discard archives ready", archives=[str(plan.archive) for plan in plans])
            packed += await self._pack_data(payload, metadata, config, plans, discarded_at)
            for plan in plans:  # 预检之后原文件一直没变过, 才能移走
                await asyncio.to_thread(verify_unchanged, plan.snapshots)
            await self._repo.ensure_not_held([metadata.number])  # (fork) 动原文件前紧挨着再查一次
        except BaseException as exc:
            # 走到这里原文件一个都没动: 写出的包全部撤掉
            await withdraw_packs(self._repo, packed)
            op_intents.done(token)
            if isinstance(exc, (OSError, ValueError, RarError)):
                raise files.DiscardError(f"打包失败, 已撤掉写出的包, 原文件未动: {exc}") from exc
            raise
        # 从这里起动原文件: 整段不可被取消打断, 否则会停在「原文件已改名、数据库未记」的中间态.
        return await settle_before_cancel(
            self._commit(payload, media_files, libraries, plans, discarded_at, packed, pictures, token, reused)
        )

    async def _pack_videos(
        self, metadata: Metadata, config: DiscardConfig, archive_root: Path, plans: Sequence[files.PackPlan]
    ) -> list[Packed]:
        async def on_start(index: int, job: PackJob) -> None:
            video = plans[index].source.video
            await self.report_progress(index, len(plans), video.name)
            logger.info("discard packing", video=str(video), archive=str(job.path))

        reports = [await asyncio.to_thread(media_report, plan.source.video, plan.source.video.name) for plan in plans]
        jobs = [
            PackJob(
                kind=DiscardPackKind.VIDEO,
                path=plan.archive,
                members=(
                    *((member.name, member) for member in plan.source.members),
                    *([(MEDIA_NAME, f"{report}\n".encode())] if report is not None else []),
                ),
                number=metadata.number,
                variant=metadata.variant,
                root=archive_root,
            )
            for plan, report in zip(plans, reports, strict=True)
        ]
        return await pack_files(
            self._repo,
            config,
            jobs,
            register=False,  # 随弃置状态在同一个事务里登记
            on_start=on_start,
            log=lambda line: logger.info("discard step", detail=line),
        )

    async def _commit(
        self,
        payload: DiscardPayload,
        media_files: Sequence[MediaFile],
        libraries: dict[int, Library],
        plans: list[files.PackPlan],
        discarded_at: datetime,
        packed: Sequence[Packed],
        pictures: Mapping[Path, VideoSize | None],
        token: str | None = None,
        reused: Mapping[Path, Packed] | None = None,
    ) -> TaskResult[DiscardResult]:
        total = len(plans)
        staged: list[tuple[Path, Path]] = []
        committed = False
        by_path = {**(reused or {}), **{pack.path: pack for pack in packed}}
        try:
            staged = await asyncio.to_thread(files.stage_sources, plans, token)
            logger.info("discard sources staged", files=len(staged))
            record = DiscardRecord(
                reasons=payload.reasons,
                comment=payload.comment,
                archives=[self._archive_record(plan, by_path, pictures[plan.archive]) for plan in plans],
            )
            media_ids = [m.id for m in media_files if m.id is not None]
            updated = await self._repo.apply_metadata_discard(
                payload.metadata_id,
                record,
                media_ids,
                at=discarded_at,
                packs={str(pack.path): pack.file for pack in packed},  # (fork) 沿用的旧包没重写, 不算新写
            )
            if updated is None:
                raise files.DiscardError("写入弃置状态失败 (影片已被删除或已是弃置状态), 原文件已放回")
            committed = True
        except files.StageStuck:
            raise  # 原文件有的还叫暂存名: 包和意图记录都留着, 下次启动接着放回
        except BaseException:
            if not committed and await self._rollback(staged, plans, packed):
                op_intents.done(token)
            raise
        # 文件行随弃置删掉 (连带删了挂在上面的片长审核): 这部影片若还剩没弃置的文件, 重判它们的片长.
        await recheck_after_removal(self._repo, self._hot.video_info, [payload.metadata_id])
        await self._move_cached_files(payload.metadata_id)
        pack_notes = await self._pack_cached_files(payload.metadata_id, record)
        leftovers = await asyncio.to_thread(files.delete_staged, staged, plans)
        for problem in leftovers:
            logger.error("discard staged file not removed", detail=problem)
        if not leftovers:  # (fork) 删不掉的暂存文件留着记录, 下次启动再删
            op_intents.done(token)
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
        except Exception as exc:
            task_issues.warn("挪走弃置影片的缓存 (下次启动会补挪)", f"影片 {metadata_id}", exc)  # (fork)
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

    async def _pack_data(
        self,
        payload: DiscardPayload,
        metadata: Metadata,
        config: DiscardConfig,
        plans: Sequence[files.PackPlan],
        discarded_at: datetime,
    ) -> list[Packed]:
        """(fork) 在每个 rar 旁写 ``.data`` 包: ``metadata.json`` (字段与来源、演员与别名、分类、弃置原因与评价与时间、项目版本、格式版本)、
        项目生成的 NFO、封面和海报. 各个 rar 旁的包内容相同, 靠文件名 (同 rar) 区分多版本."""
        material = await build_pack_material(
            self._repo,
            self._hot,
            self._store,
            metadata,
            reasons=payload.reasons,
            comment=payload.comment,
            discarded_at=discarded_at,
        )
        jobs = [data_job(metadata, plan.data_path, material) for plan in plans]
        packed = await pack_files(self._repo, config, jobs, register=False)
        logger.info("discard data packs written", paths=[str(p.path) for p in packed], images=len(material.images))
        return packed

    @staticmethod
    def _archive_record(
        plan: files.PackPlan, packed: dict[Path, Packed], picture: VideoSize | None
    ) -> DiscardedArchive:
        video, data = packed[plan.archive], packed[plan.data_path]
        source = plan.source
        return DiscardedArchive(
            library_id=source.library_id,
            archive_path=str(plan.archive),
            data_path=str(plan.data_path),
            video=DiscardedMember(path=str(source.video), size=plan.snapshots[source.video].size),
            subtitles=[DiscardedMember(path=str(sub), size=plan.snapshots[sub].size) for sub in source.subtitles],
            password_id=video.password_id,
            key_id=video.key_id,
            data_password_id=data.password_id,
            data_key_id=data.key_id,
            picture=picture,
        )

    async def _rollback(
        self, staged: list[tuple[Path, Path]], plans: Sequence[files.PackPlan], packed: Sequence[Packed]
    ) -> bool:
        """数据库没写成: 暂存的原文件放回原名, 压缩包撤掉. 放不回的保留压缩包 (内容只剩这一份) 和它占着的钥匙, 不撤."""
        stuck = await asyncio.to_thread(files.unstage, staged, plans)
        if stuck:
            logger.error("discard rollback incomplete, archives kept", staged=[str(p) for p in stuck])
            return False
        await withdraw_packs(self._repo, packed)
        return True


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
        except ProcessingHeld:  # (fork) 等锁或解包期间才加的标记: 没有放回任何文件
            return TaskResult(
                True,
                result=DiscardRestoreResult(metadata_id=payload.metadata_id, held=1, notes=[HELD_LABEL]),
            )
        except (files.DiscardError, RarError) as exc:
            logger.warning("discard restore refused", metadata_id=payload.metadata_id, error=str(exc))
            return TaskResult(False, error=str(exc), error_kind=_error_kind(exc))

    async def _restore(self, payload: DiscardRestorePayload) -> TaskResult[DiscardRestoreResult]:
        if await self._repo.held_metadata_ids([payload.metadata_id]):  # (fork) 暂停处理: 不解包、不放回
            logger.info("discard restore skipped, processing hold", metadata_id=payload.metadata_id)
            return TaskResult(
                True,
                result=DiscardRestoreResult(metadata_id=payload.metadata_id, held=1, notes=[HELD_LABEL]),
            )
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
            await self._repo.ensure_not_held([metadata.number])  # (fork) 等锁期间可能才加的标记
            if payload.clear_only:
                return await self._clear_only(payload, record, libraries)
            return await self._extract_and_place(payload, record, libraries, metadata)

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
        known = await self._repo.discard_pack_files([a.archive_path for a in record.archives])
        for archive in record.archives:
            size = known.get(archive.archive_path, PackFile()).size
            check = await asyncio.to_thread(files.check_archive, archive.archive_path, archive_root, probe, size=size)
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
        self, payload: DiscardRestorePayload, record: DiscardRecord, libraries: dict[int, Library], metadata: Metadata
    ) -> TaskResult[DiscardRestoreResult]:
        if not record.archives:
            raise files.DiscardError("弃置记录里没有压缩包, 只能清除弃置状态")
        config = self._hot.discard
        base_tool = build_tool(config)
        resolved: list[tuple[Path, RarTool, list[RarTool]]] = []
        cancel = threading.Event()
        known = await self._repo.discard_pack_files([a.archive_path for a in record.archives])
        for archive in record.archives:
            if archive.library_id not in libraries:
                raise files.DiscardError(f"视频原所属的媒体库已不存在: {archive.video.path}")
            existing = await self._repo.get_media_file_by_path(archive.video.path)
            # (fork) 没绑影片、大小相符的记录 (扫描把放回来的原文件又登记了一次) 由本次接管
            if existing is not None and not (existing.metadata_id is None and existing.size == archive.video.size):
                raise files.DiscardError(f"原位置已有同路径的文件记录, 不覆盖: {archive.video.path}")
            # 指纹比对是慢哈希, 放进线程.
            tool, probe = await asyncio.to_thread(_restore_tools, base_tool, config, archive)
            # (fork) 登记位置没有时按文件名在等待上传文件夹下找 (从 115 取回的)
            pack = await in_thread(
                cancel,
                files.locate_archive,
                archive.archive_path,
                [(Path(m.path).name, m.size) for m in archive.members],
                probe or [tool],
                config.archive_root,
                known.get(archive.archive_path, PackFile()).size,
                cancel=cancel,
            )
            resolved.append((pack, tool, probe))
        temps: list[Path] = []
        total = len(record.archives)
        # (fork) .internal 先解开 (密码找不到就在动任何文件之前停下)
        prepared, notes, pending = await self._prepare_internal(payload.metadata_id, record)
        token: str | None = None
        try:
            # (fork) 动手前记下 (原位置上现在都没有文件才记: 恢复时只会收走这次放回去的)
            targets = [m for a in record.archives for m in a.members]
            if not await asyncio.to_thread(lambda: any(os.path.lexists(m.path) for m in targets)):
                token = op_intents.begin(
                    "restore",
                    metadata_id=payload.metadata_id,
                    number=metadata.number,
                    packs=[str(pack) for pack, _, _ in resolved],
                    archive_root=config.archive_root,
                    members=[
                        {"path": m.path, "size": m.size, "library_root": libraries[a.library_id].root_for(m.path)}
                        for a in record.archives
                        for m in a.members
                    ],
                )
            moves: list[tuple[Path, Path]] = []
            for index, (archive, (pack, tool, probe)) in enumerate(
                zip(record.archives, resolved, strict=True), start=1
            ):
                await self.report_progress(index - 1, total, archive.video.path)
                messages: list[str] = []
                temp = await in_thread(
                    cancel,
                    files.extract_for_restore,
                    pack,
                    [(Path(m.path).name, m.size) for m in archive.members],
                    tool,
                    cancel=cancel,
                    log=messages.append,
                    probe=probe,
                    require_sums=known.get(archive.archive_path, PackFile()).has_sums,
                    name=None if token is None else f"{token}-{index - 1}",
                )
                temps.append(temp)
                for line in messages:
                    logger.info("discard restore step", archive=str(pack), detail=line)
                moves.extend((temp / Path(m.path).name, Path(m.path)) for m in archive.members)
            await self._repo.ensure_not_held([metadata.number])  # (fork) 放回前紧挨着再查一次
            # 放回、登记与清状态不可被取消打断, 否则会停在「文件已放回、状态还是弃置」.
            return await settle_before_cancel(
                self._place_and_finish(payload, record, libraries, moves, prepared, notes, pending)
            )
        finally:
            # (fork) 走到这里进程没被杀: 放回失败时 place_back 自己退回, 记录不再需要
            op_intents.done(token)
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

    async def after_test_undo(self, restored: set[str]) -> None:
        """(fork) 测试模式撤回只退文件不退数据库: 这次撤回放回了原文件的弃置片, 一并取消弃置状态、重新登记.

        ``restored`` 是撤回过的路径 (``path_key``). 原文件不齐、大小不符或片在暂停处理的不动.
        """
        libraries = {lib.id: lib for lib in await self._repo.list_libraries() if lib.id is not None}
        for metadata_id in await self._repo.list_discarded_ids():
            label = str(metadata_id)
            try:
                meta = await self._repo.get_metadata(metadata_id)
                if meta is None:
                    continue
                label = meta.number
                record = DiscardRecord.model_validate(meta.discard or {})
                members = [m for a in record.archives for m in a.members]
                if not any(path_key(m.path) in restored for m in members):
                    continue
                if any(a.library_id not in libraries for a in record.archives):
                    continue
                if not await asyncio.to_thread(lambda ms=members: all(_has_size(m.path, m.size) for m in ms)):
                    continue
                await self._repo.ensure_not_held([meta.number])
                rows = [await self._repo.get_media_file_by_path(a.video.path) for a in record.archives]
                if any(row is not None and row.metadata_id not in (None, metadata_id) for row in rows):
                    task_issues.warn("撤回后取消弃置状态", label, "原位置的文件记录已归别的影片, 没有接管")
                    continue
                try:
                    prepared, _, pending = await self._prepare_internal(metadata_id, record)
                except (files.DiscardError, RarError) as exc:
                    task_issues.warn("还原缓存 (可在详情页补做)", meta.number, exc)
                    prepared, pending = None, True
                try:
                    for archive in record.archives:
                        await self._register(archive, libraries[archive.library_id], metadata_id)
                    _, failed = await self._apply_internal(prepared)
                    await self._repo.clear_metadata_discard(metadata_id)
                    await self._move_cached_files_back(metadata_id)
                    await self._record_internal_state(metadata_id, prepared, pending or failed)
                finally:
                    if prepared is not None:
                        prepared.close()
                logger.info("discard state cleared by test mode undo", metadata_id=metadata_id)
            except Exception as exc:  # 一部出错 (数据库忙等) 不能断了整个撤回任务和别的片
                task_issues.warn("撤回后取消弃置状态", label, exc)
                logger.warning("discard state not cleared by test mode undo", metadata_id=metadata_id, exc_info=True)

    async def _prepare_internal(
        self, metadata_id: int, record: DiscardRecord
    ) -> tuple[PreparedRestore | None, list[str], bool]:
        """(fork) 解开 ``.internal``, 返回 (内容, 提示, 是否要等以后补做). 包不在本机 (传到 115 后清了) 照常撤销, 标成待补:
        取回后在详情页补做. 密码找不到、包坏了抛错, 什么都不动."""
        meta = await self._repo.get_metadata(metadata_id)
        if self._store is None or meta is None:
            return None, [], False
        paths = [a.internal_path for a in record.archives if a.internal_path]
        known = await self._repo.discard_pack_files(paths)
        try:
            prepared = await asyncio.to_thread(
                prepare_restore, self._hot.discard, record, (meta.number, meta.variant), known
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
        except Exception as exc:
            task_issues.warn("挪回影片的缓存 (下次启动会补)", f"影片 {metadata_id}", exc)  # (fork)
            logger.warning("discarded film resources restore failed", metadata_id=metadata_id, exc_info=True)

    async def _register(self, archive: DiscardedArchive, library: Library, metadata_id: int) -> None:
        """视频放回后重新登记 (外挂字幕随目录扫描识别); 登记失败只记日志, 文件已在原位, 下次刷新会登记."""
        video = Path(archive.video.path)
        try:
            media = await self._repo.get_media_file_by_path(str(video))  # (fork) 已有记录直接接管
            if media is None:
                media = await register_media_file(self._repo, archive.library_id, video, library=library)
            assert media.id is not None
            await finalize_media_file(self._repo, media.id, metadata_id)
        except Exception as exc:
            task_issues.warn("视频已放回但没能重新登记 (刷新该库会补上)", video.name, exc)  # (fork)
            logger.exception("discard restore register failed", video=str(video))
