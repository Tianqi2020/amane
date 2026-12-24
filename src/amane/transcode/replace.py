"""用转好的文件换掉片库里的旧文件, 与换回去. 只由用户提交的任务调用 (``handlers/transcode.py``), 转码本身不动片库.

次序: 要换进来的复制到片库那个文件旁边, 重读核对 SHA-1 → 片库里的原地改名 → 换进来的改成正式名 → 改库 → 换出来的移走.
改名都在同一个文件夹里, 片库里的正被播放时第一步改名就失败, 什么都没变; 之后失败的按原路退回. 几个位置先写进 ``plan.swap``,
程序中途退出、网络盘断线后再做一次同样的任务会按磁盘上还有哪些文件接着做.
"""

from __future__ import annotations

import asyncio
import os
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

    async def replace(self, job: TranscodeJob) -> TranscodeJob:
        """换不了抛 ``CannotReplace``, 影片暂停处理时抛 ``TranscodeWaits``."""
        return await self._change(job, back=False)

    async def restore(self, job: TranscodeJob) -> TranscodeJob:
        """把换下来的旧文件换回去, 这一件回到「可以换」. 抛出的同 ``replace``."""
        return await self._change(job, back=True)

    async def _change(self, job: TranscodeJob, *, back: bool) -> TranscodeJob:
        media = await self._repo.get_media_file(job.media_file_id) if job.media_file_id is not None else None
        library = await self._repo.get_library(media.library_id) if media is not None else None
        if media is None or library is None:
            raise CannotReplace("片库里已经没有这个文件")
        root = Path(library.root_for(media.path))
        try:
            swap = plan_of(job).swap
            if swap is not None and swap.back is (job.replaced_at is None):  # 上次已经换好, 只差把换出来的移走
                job = await asyncio.shield(self._put_away(job, media, root, swap))
            if back is (job.replaced_at is not None):
                async with await self._locks.get(media.library_id):
                    media = await self._repo.get_media_file(media.id or 0) or media  # 拿到锁以后的才是定稿
                    job = await self._swap(job, media, root, back=back)
                if (swap := plan_of(job).swap) is not None:
                    job = await asyncio.shield(self._put_away(job, media, root, swap))
        except OSError as exc:
            raise CannotReplace(f"读写文件时出错: {exc}") from exc
        return job

    def _places(self, media: Path, source: Path, folder: str, *, back: bool) -> Swap:
        """(同步) 沿用片库里那个文件的名字, 与它同名的 NFO 和字幕因此不用动."""
        final = media.with_suffix(source.suffix)
        if final != media and _there(final):
            raise CannotReplace(f"{final} 已经有了")
        kept = next(
            path
            for order in range(1, _MAX_SAME_NAME)
            if not (path := self._keep / folder / _numbered(media, order)).exists()
        )
        return Swap(
            back=back,
            old=str(media),
            aside=str(media.with_name(media.name + _ASIDE)),
            fresh=str(final.with_name(final.name + _FRESH)),
            final=str(final),
            kept=str(kept),
        )

    @owned_by(media_arg(2))
    async def _swap(self, job: TranscodeJob, media: MediaFile, root: Path, *, back: bool) -> TranscodeJob:
        swap, path = plan_of(job).swap, Path(media.path)
        moved = swap is not None and await asyncio.to_thread(_there, Path(swap.aside))
        if swap is not None and moved and swap.back is not back:
            raise CannotReplace("上次换到一半, 要先接着做完" + ("换回旧文件" if swap.back else "换进片库"))
        if swap is None or not moved:  # 片库里的文件还没动过
            if swap is not None:
                await self._forget(job, swap)
            source, sha1 = await (restorable if back else replaceable)(self._repo, job, media)
            await ensure_free(self._repo, job.number, [media.path])
            swap = await asyncio.to_thread(self._places, path, source, job.number or path.stem, back=back)
            job = await self._save(job, swap)
            try:
                await self._bring(source, sha1, Path(swap.fresh))
                await ensure_free(self._repo, job.number, [media.path])
            except BaseException:
                await asyncio.shield(self._forget(job, swap))
                raise
        # 从这里起动片库里的文件, 不让取消打断
        return await asyncio.shield(self._commit(job, media, root, swap))

    async def _bring(self, source: Path, expected: str | None, fresh: Path) -> None:
        """``expected``: 该是多少 SHA-1; 不知道时先读一遍 ``source``."""
        cancel = threading.Event()

        def copy() -> None:
            fresh.unlink(missing_ok=True)  # 上次复制到一半的
            fsops.part_path(fresh).unlink(missing_ok=True)
            fsops.staged_copy(source, fresh)

        try:
            wanted = expected or await in_thread(cancel, sha1_of, source, cancel)
            await in_thread(cancel, copy)
            sha1 = await in_thread(cancel, sha1_of, fresh, cancel)
        except OSError as exc:
            raise CannotReplace(f"复制到片库时出错: {exc}") from exc
        if sha1.upper() != wanted.upper():
            raise CannotReplace("复制到片库以后再读一遍, 内容和要换进去的不一样")

    async def _commit(self, job: TranscodeJob, media: MediaFile, root: Path, swap: Swap) -> TranscodeJob:
        old, aside, fresh, final = Path(swap.old), Path(swap.aside), Path(swap.fresh), Path(swap.final)
        size = _size_of(job, swap)

        def rename() -> None:
            if not _there(aside):
                fsops.move(old, aside, library_root=root, mover=fsops.raw_move, kind=OutputKind.VIDEO)
            if _there(fresh):
                fsops.create(final, lambda: fsops.raw_move(fresh, final), library_root=root, kind=OutputKind.VIDEO)
            if _size(final) != size:  # 断线时上面两步都可能什么也没做
                raise OSError(f"{final} 没有放好")

        def undo() -> None:
            if not _there(aside):
                return
            if final.exists():
                fsops.remove(final, library_root=root, kind=OutputKind.VIDEO)
            fsops.move(aside, old, library_root=root, mover=fsops.raw_move, kind=OutputKind.VIDEO)

        async with get_watch_suspension().suspend([str(old.parent)]):
            try:
                await asyncio.to_thread(rename)
                await self._update(media, final, size)
                now = None if swap.back else datetime.now(UTC)
                changed = await self._repo.change_transcode_job(_id(job), replaced_at=now)
            except Exception as exc:
                logger.exception("replacing failed, putting the library file back", job=job.id)
                try:
                    await asyncio.to_thread(undo)
                except OSError as stuck:
                    raise CannotReplace(
                        f"没有换成, 片库里原来的文件也没能改回原名, 现在是 {aside}. 能读写以后再点一次会接着做完: {stuck}"
                    ) from exc
                await self._forget(job, swap)
                await self._as_before(media)
                raise CannotReplace(f"没有换成, 片库里的文件没有变: {exc}") from exc
        logger.info("library file replaced", job=job.id, media=media.id, back=swap.back)
        return changed

    async def _update(self, media: MediaFile, final: Path, size: int | None) -> None:
        assert media.id is not None
        if str(final) != media.path:
            written = await self._repo.update_media_file_path(media.id, str(final))
            if written.updated is None:
                raise CannotReplace(f"片库里已经登记了 {final}")
        picture = await probe_video_size(final)
        await self._repo.update_media_file(media.id, size=size, oshash=None, codec=None)
        if picture is not None:
            await self._repo.update_media_file(
                media.id,
                video_width=picture.width,
                video_height=picture.height,
                video_frame_rate=picture.frame_rate,
                duration=picture.duration,
            )

    async def _as_before(self, media: MediaFile) -> None:
        """文件退回以后, 库里登记的也退回."""
        assert media.id is not None
        await self._repo.update_media_file_path(media.id, media.path)
        await self._repo.update_media_file(
            media.id,
            size=media.size,
            oshash=media.oshash,
            codec=media.codec,
            video_width=media.video_width,
            video_height=media.video_height,
            video_frame_rate=media.video_frame_rate,
            duration=media.duration,
        )

    @owned_by(media_arg(2))
    async def _put_away(self, job: TranscodeJob, media: MediaFile, root: Path, swap: Swap) -> TranscodeJob:
        """换出来的移到用户选的文件夹. 移不走时留着改过的名字, 下次再试. 可能要跨盘复制很久, 不占着库的锁."""
        aside, kept, plan = Path(swap.aside), Path(swap.kept), plan_of(job)
        output = Path(job.output) if job.output is not None else None
        spare = swap.back and output is not None and await asyncio.to_thread(_size, output) == job.output_size
        try:
            await asyncio.to_thread(_leave, aside, None if spare else kept, root)
            if swap.back:
                await asyncio.to_thread(_drop_kept, plan.kept, Path(swap.final), _size_of(job, swap))
        except OSError as exc:
            logger.warning("replaced file not moved away", job=job.id, media=media.id, error=str(exc))
            raise CannotReplace(f"已经换好, 但换出来的文件没能移走, 还在 {aside}. 再点一次会接着移: {exc}") from exc
        if not swap.back:
            plan = plan.model_copy(update={"swap": None, "kept": swap.kept})
            return await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))
        compare = plan.compare.model_copy(update={"path": swap.final}) if plan.compare is not None else None
        plan = plan.model_copy(update={"swap": None, "kept": None, "compare": compare})
        return await self._repo.change_transcode_job(
            _id(job), plan=plan.model_dump(mode="json"), output=job.output if spare else swap.kept
        )

    async def _save(self, job: TranscodeJob, swap: Swap | None) -> TranscodeJob:
        plan = plan_of(job).model_copy(update={"swap": swap})
        return await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))

    async def _forget(self, job: TranscodeJob, swap: Swap) -> None:
        """没换成: 删掉复制过去的, 清掉记录."""
        with suppress(OSError):
            await asyncio.to_thread(Path(swap.fresh).unlink, missing_ok=True)
        await self._save(job, None)


async def replaceable(repo: Repository, job: TranscodeJob, media: MediaFile) -> tuple[Path, str | None]:
    """能换时返回要换进片库的文件与它的 SHA-1. 不该换的抛 ``CannotReplace``."""
    if job.status != TranscodeStatus.DONE:
        raise CannotReplace("还没有转好")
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
    return Path(job.output), job.output_sha1


async def restorable(_repo: Repository, job: TranscodeJob, media: MediaFile) -> tuple[Path, str | None]:
    """能换回时返回换下来的旧文件; 它的 SHA-1 没有记过. 不能换回的抛 ``CannotReplace``."""
    plan = plan_of(job)
    if await asyncio.to_thread(_size, Path(media.path)) != job.output_size:
        raise CannotReplace(f"换好以后片库里的文件又变过: {media.path}")
    size = await asyncio.to_thread(_size, Path(plan.kept)) if plan.kept is not None else None
    if plan.kept is None or plan.compare is None or size != plan.compare.size:
        raise CannotReplace(f"换下来的旧文件不在了或变过: {plan.kept}")
    return Path(plan.kept), None


def _leave(aside: Path, kept: Path | None, root: Path) -> None:
    """(同步) ``aside`` 移到 ``kept``; ``None`` = 别处已经有同样的一份, 移到回收站."""
    if not _there(aside):
        if kept is not None and not kept.exists():
            raise OSError(f"{kept} 不在")
        return  # 上次移好了, 没来得及记
    if kept is not None and _size(kept) != _size(aside):
        kept.parent.mkdir(parents=True, exist_ok=True)
        fsops.part_path(kept).unlink(missing_ok=True)  # 上次复制到一半的
        fsops.move(aside, kept, library_root=root, mover=fsops.staged_move, kind=OutputKind.VIDEO)
    else:
        fsops.remove(aside, library_root=root, kind=OutputKind.VIDEO)


def _drop_kept(kept: str | None, final: Path, size: int | None) -> None:
    """(同步) 旧文件换回片库以后, 删掉外面留着的那一份."""
    if kept is None:
        return
    if _size(final) != size:
        raise OSError(f"{final} 不在或变过")
    fsops.remove(Path(kept), missing_ok=True, kind=OutputKind.VIDEO)
    with suppress(OSError):
        Path(kept).parent.rmdir()


def _numbered(path: Path, order: int) -> str:
    return path.name if order == 1 else f"{path.stem} ({order}){path.suffix}"


def _size_of(job: TranscodeJob, swap: Swap) -> int | None:
    """换进片库的那个文件该是多大."""
    if not swap.back:
        return job.output_size
    compare = plan_of(job).compare
    return compare.size if compare is not None else None


def _there(path: Path) -> bool:
    """(同步) ``path`` 在不在. 网络盘断线时 ``exists`` 也返回假, 因此先读它所在的文件夹, 读不到时抛 ``OSError``."""
    with os.scandir(path.parent):
        return path.exists()


def _id(job: TranscodeJob) -> int:
    assert job.id is not None
    return job.id


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None
