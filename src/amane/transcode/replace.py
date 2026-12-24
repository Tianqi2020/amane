"""用转好的文件换掉片库里的旧文件. 只由用户提交的任务调用 (``handlers/transcode.py``), 转码本身不动片库.

次序: 新文件复制到旧文件旁边, 重读核对 SHA-1 → 旧文件原地改名 → 新文件改成正式名 → 改库 → 旧文件移到用户选的文件夹.
改名都在同一个文件夹里, 旧文件正被播放时第一步改名就失败, 什么都没变; 之后失败的按原路退回. 几个位置先写进 ``plan.swap``,
程序中途退出后再做一次同样的任务会按磁盘上还有哪些文件接着做.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..db.cloud115_models import Cloud115OriginalStatus
from ..db.transcode_models import REPLACEABLE, TranscodeStatus
from ..library import fsops
from ..library.outputs import OutputKind, media_arg, owned_by
from ..library.pack_io import sha1_of
from ..library.watch_suspension import get_watch_suspension
from ..media.packs import in_thread
from ..media.video_probe import probe_video_size
from .records import Swap, ensure_free, plan_of

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.repository import Repository
    from ..db.transcode_models import TranscodeJob
    from ..handlers._common import LibraryTaskLocks

logger = structlog.get_logger()

_ASIDE, _FRESH = ".amane-old", ".amane-new"
_MAX_SAME_NAME = 100


class CannotReplace(Exception):
    """换不了, 旧文件没有动 (或已经退回). 说明给用户看."""


class Replacer:
    def __init__(self, repo: Repository, locks: LibraryTaskLocks, keep: Path) -> None:
        """``keep``: 换下来的旧文件放在哪个文件夹下."""
        self._repo = repo
        self._locks = locks
        self._keep = keep

    async def run(self, job: TranscodeJob) -> TranscodeJob:
        """换不了抛 ``CannotReplace``, 影片暂停处理时抛 ``TranscodeWaits``."""
        media = await self._repo.get_media_file(job.media_file_id) if job.media_file_id is not None else None
        library = await self._repo.get_library(media.library_id) if media is not None else None
        if media is None or library is None:
            raise CannotReplace("片库里已经没有这个文件")
        if job.replaced_at is None:
            async with await self._locks.get(media.library_id):
                media = await self._repo.get_media_file(media.id or 0) or media  # 拿到锁以后的才是定稿
                job = await self._swap(job, media, Path(library.root_for(media.path)))
        if (swap := plan_of(job).swap) is not None:
            job = await asyncio.shield(self._put_away(job, media, Path(library.root_for(media.path)), swap))
        return job

    def _places(self, job: TranscodeJob, old: Path) -> Swap:
        """(同步) 沿用旧文件的名字, 与它同名的 NFO 和字幕因此不用动."""
        assert job.output is not None
        final = old.with_suffix(Path(job.output).suffix)
        if final != old and final.exists():
            raise CannotReplace(f"{final} 已经有了")
        folder = self._keep / (job.number or old.stem)
        kept = next(
            path
            for order in range(1, _MAX_SAME_NAME)
            if not (path := folder / (old.name if order == 1 else f"{old.stem} ({order}){old.suffix}")).exists()
        )
        return Swap(
            old=str(old),
            aside=str(old.with_name(old.name + _ASIDE)),
            fresh=str(final.with_name(final.name + _FRESH)),
            final=str(final),
            kept=str(kept),
        )

    @owned_by(media_arg(2))
    async def _swap(self, job: TranscodeJob, media: MediaFile, root: Path) -> TranscodeJob:
        swap = plan_of(job).swap
        if swap is None or not await asyncio.to_thread(Path(swap.aside).exists):  # 旧文件还没动过
            await ensure_replaceable(self._repo, job, media)
            await ensure_free(self._repo, job.number, [media.path])
            swap = await asyncio.to_thread(self._places, job, Path(media.path))
            job = await self._save(job, swap)
            try:
                await self._bring(job, Path(swap.fresh))
                await ensure_free(self._repo, job.number, [media.path])
            except BaseException:
                await asyncio.shield(self._forget(job, swap))
                raise
        # 从这里起动旧文件, 不让取消打断
        return await asyncio.shield(self._commit(job, media, root, swap))

    async def _bring(self, job: TranscodeJob, fresh: Path) -> None:
        assert job.output is not None
        output, cancel = Path(job.output), threading.Event()

        def copy() -> None:
            fresh.unlink(missing_ok=True)  # 上次复制到一半的
            fsops.part_path(fresh).unlink(missing_ok=True)
            fsops.staged_copy(output, fresh)

        try:
            await in_thread(cancel, copy)
            sha1 = await in_thread(cancel, sha1_of, fresh, cancel)
        except OSError as exc:
            raise CannotReplace(f"复制到片库时出错: {exc}") from exc
        if sha1.upper() != job.output_sha1:
            raise CannotReplace("复制到片库以后再读一遍, 内容和转好的不一样")

    async def _commit(self, job: TranscodeJob, media: MediaFile, root: Path, swap: Swap) -> TranscodeJob:
        old, aside, fresh, final = Path(swap.old), Path(swap.aside), Path(swap.fresh), Path(swap.final)

        def rename() -> None:
            if not aside.exists():
                fsops.move(old, aside, library_root=root, mover=fsops.raw_move, kind=OutputKind.VIDEO)
            if fresh.exists():
                fsops.create(final, lambda: fsops.raw_move(fresh, final), library_root=root, kind=OutputKind.VIDEO)

        def undo() -> None:
            if not aside.exists():
                return
            if final.exists():
                fsops.remove(final, library_root=root, kind=OutputKind.VIDEO)
            fsops.move(aside, old, library_root=root, mover=fsops.raw_move, kind=OutputKind.VIDEO)

        async with get_watch_suspension().suspend([str(old.parent)]):
            try:
                await asyncio.to_thread(rename)
                await self._update(job, media, final)
                changed = await self._repo.change_transcode_job(_id(job), replaced_at=datetime.now(UTC))
            except Exception as exc:
                logger.exception("replacing failed, putting the old file back", job=job.id)
                try:
                    await asyncio.to_thread(undo)
                except OSError as stuck:
                    raise CannotReplace(f"没有换成, 旧文件也没能改回原名, 现在是 {aside}: {stuck}") from exc
                await self._forget(job, swap)
                raise CannotReplace(f"没有换成, 旧文件在原处没有变: {exc}") from exc
        logger.info("library file replaced", job=job.id, media=media.id)
        return changed

    async def _update(self, job: TranscodeJob, media: MediaFile, final: Path) -> None:
        assert media.id is not None
        if str(final) != media.path:
            written = await self._repo.update_media_file_path(media.id, str(final))
            if written.updated is None:
                raise CannotReplace(f"片库里已经登记了 {final}")
        picture = await probe_video_size(final)
        await self._repo.update_media_file(media.id, size=job.output_size, oshash=None, codec=None)
        if picture is not None:
            await self._repo.update_media_file(
                media.id,
                video_width=picture.width,
                video_height=picture.height,
                video_frame_rate=picture.frame_rate,
                duration=picture.duration,
            )

    @owned_by(media_arg(2))
    async def _put_away(self, job: TranscodeJob, media: MediaFile, root: Path, swap: Swap) -> TranscodeJob:
        """旧文件移到用户选的文件夹. 移不走时留着改过的名字, 下次再试. 可能要跨盘复制很久, 不占着库的锁."""
        aside, kept = Path(swap.aside), Path(swap.kept)

        def move() -> None:
            if aside.exists():
                kept.parent.mkdir(parents=True, exist_ok=True)
                fsops.move(aside, kept, library_root=root, mover=fsops.staged_move, kind=OutputKind.VIDEO)

        try:
            await asyncio.to_thread(move)
        except OSError as exc:
            logger.warning("replaced file not moved away", job=job.id, media=media.id, error=str(exc))
            raise CannotReplace(f"已经换成新的, 但旧文件没能移走, 还在 {aside}: {exc}") from exc
        plan = plan_of(job).model_copy(update={"swap": None, "kept": swap.kept})
        return await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))

    async def _save(self, job: TranscodeJob, swap: Swap | None) -> TranscodeJob:
        plan = plan_of(job).model_copy(update={"swap": swap})
        return await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))

    async def _forget(self, job: TranscodeJob, swap: Swap) -> None:
        """没换成: 删掉复制过去的, 清掉记录."""
        with suppress(OSError):
            await asyncio.to_thread(Path(swap.fresh).unlink, missing_ok=True)
        await self._save(job, None)


async def ensure_replaceable(repo: Repository, job: TranscodeJob, media: MediaFile) -> None:
    """不该换的抛 ``CannotReplace``."""
    if job.status != TranscodeStatus.DONE or job.replaced_at is not None:
        raise CannotReplace("还没有转好, 或已经换过了")
    if job.verdict not in REPLACEABLE:
        raise CannotReplace("新的不比片库里现有的好, 或没能比较")
    before = plan_of(job).compare
    path = Path(media.path)
    size = await asyncio.to_thread(_size, path)
    if before is None or before.path != media.path or size != before.size:
        raise CannotReplace(f"比较以后片库里的文件变过: {path}")
    if job.output is None or await asyncio.to_thread(_size, Path(job.output)) != job.output_size:
        raise CannotReplace(f"转好的文件不在了或变过: {job.output}")
    if job.original_id is not None:
        original = await repo.cloud115_original(job.original_id)
        if original is None or original.status != Cloud115OriginalStatus.VERIFIED:
            raise CannotReplace("原档还没有在 115 上核实过")


def _id(job: TranscodeJob) -> int:
    assert job.id is not None
    return job.id


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None
