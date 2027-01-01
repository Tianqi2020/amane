"""用转好的文件换掉片库里的旧文件, 与换回去. 只由用户提交的任务调用 (``handlers/transcode.py``), 转码本身不动片库.

次序: 要换进来的复制到片库那个文件旁边, 重读核对 SHA-1 → 片库里的原地改名 → 换进来的改成正式名 → 改库 → 换出来的移走.
改名都在同一个文件夹里, 片库里的正被播放时第一步改名就失败, 什么都没变; 之后失败的按原路退回. 几个位置先写进 ``plan.swap``,
程序中途退出、网络盘断线后再做一次同样的任务会按磁盘上还有哪些文件接着做.

盘没有响应时: 只看的操作限时放下. 写盘在单独的守护线程里: 复制、算 SHA-1、移走旧文件按有没有进展判断;
改名与改库不打断, 等得太久就让它带着库锁在后台做完. 任务被取消 (用户取消、程序关闭) 时最多等几秒.
放下时 ``plan.swap`` 保持原样; 线程停下之前同一部片不能再换 (``ReplaceBoard.busy``).
"""

from __future__ import annotations

import asyncio
import os
import threading
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from ..concurrency import stall  # (fork, Q425)
from ..concurrency.detached import Stalled, progressing, within
from ..db.cloud115_models import Cloud115OriginalStatus
from ..db.transcode_models import TranscodeStatus, TranscodeVerdict
from ..library import fsops
from ..library.journal import get_journal
from ..library.outputs import OutputKind, media_arg, owned_by
from ..library.pack_io import sha1_of
from ..library.presence import Presence, RootState, probe_path, probe_root
from ..library.watch_suspension import get_watch_suspension
from ..media.video_probe import probe_video_size
from .records import Swap, plan_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..db.models import MediaFile
    from ..db.repository import Repository
    from ..db.transcode_models import ReplaceRule, TranscodeJob
    from ..handlers._common import LibraryTaskLocks

logger = structlog.get_logger()

_ASIDE, _FRESH = ".amane-old", ".amane-new"
_MAX_SAME_NAME = 100
_LEAVE_S = 5.0
"""取消以后最多等正在写盘的操作多久: 能读写时改名马上完成、复制在下一块停下, 再久就是盘没有响应; 也不能让程序关不掉."""
_FORGET_S = 30.0
"""删复制了一半的文件最多多久."""
_COPY_PATIENCE_S = 600.0
"""复制、算 SHA-1、移走旧文件时这么久没有进展, 算盘没有响应."""
_COMMIT_PATIENCE_S = 600.0
"""改名与改库这几步最多等多久; 过了让它在后台自己做完, 任务接着做下一部."""


class CannotReplace(Exception):
    """换不了, 旧文件没有动 (或已经退回). 说明给用户看."""


class NotYet(CannotReplace):
    """要先换回同一部片的别的碟: 只是先后不对. 任务里先做别的, 回头再试; 一轮下来还被挡才记成这一件的问题."""

    def __init__(self, message: str, *, blocker: str = "") -> None:
        super().__init__(message)
        self.blocker = blocker
        """挡着的那一碟 (碟号与文件名), 给 ``Turner.hold`` 写问题用."""


def _report(done: asyncio.Future[Any]) -> None:
    """放下以后出的错没有人接."""
    if not done.cancelled() and (error := done.exception()) is not None:
        logger.warning("replacing step failed", error=str(error))


class ReplaceBoard:
    """换文件时还没停下的读写, 跨任务记着: 整个应用一份, 由 ``TranscodeReplaceHandler`` 的构造参数传入."""

    def __init__(self) -> None:
        self._running: dict[int, list[Callable[[], bool]]] = {}
        """媒体文件 id → 还在读写它的线程与收尾, 各是「停了没有」."""
        self.left: dict[asyncio.Lock, asyncio.Future[Any]] = {}
        """库锁 → 放下不等、还拿着它的改名. 同一个库里后面的几部直接说换不了, 不排队等锁."""

    def busy(self, film: int) -> bool:
        if left := [done for done in self._running.get(film, ()) if not done()]:
            self._running[film] = left
            return True
        self._running.pop(film, None)
        return False

    def track(self, film: int, done: Callable[[], bool]) -> None:
        """这部片又有一件在读写; ``done()`` 为真之前算忙着."""
        self._running.setdefault(film, []).append(done)

    async def write[R](
        self,
        film: int,
        fn: Callable[[threading.Event, Callable[[], None]], R],
        *,
        patience: float | None = None,
        leave: float | None = None,
    ) -> R:
        """在守护线程里读写; 线程返回之前这部片算忙着."""
        returned = threading.Event()
        self.track(film, returned.is_set)

        def run(stop: threading.Event, step: Callable[[], None]) -> R:
            try:
                return fn(stop, step)
            finally:
                returned.set()

        return await progressing(run, patience=patience, leave=_LEAVE_S if leave is None else leave)

    async def finish[R](self, film: int, work: Awaitable[R], *, lock: asyncio.Lock | None = None) -> R:
        """动片库里文件的步骤不让取消打断; 取消后最多等 ``_LEAVE_S``, 没做完的留它自己继续, 这部片算忙着.

        ``lock``: 交给这一步的库锁, 它真正结束才放开; 这时最多等 ``_COMMIT_PATIENCE_S``, 过了抛 ``CannotReplace``.
        """
        task = asyncio.ensure_future(work)
        self.track(film, task.done)
        task.add_done_callback(_report)
        if lock is not None:
            task.add_done_callback(lambda _: lock.release())
        try:
            done, _ = await asyncio.wait({task}, timeout=None if lock is None else _COMMIT_PATIENCE_S)
        except asyncio.CancelledError:
            await asyncio.wait({task}, timeout=_LEAVE_S)
            if lock is not None and not task.done():
                self.left[lock] = task
            raise
        if not done:
            assert lock is not None
            self.left[lock] = task
            raise CannotReplace("盘没有响应: 换文件的最后几步还在后台, 盘恢复以后会自己做完, 之后再点一次")
        return task.result()


class _Held:
    """拿着的库锁. 交给改名那一步以后由它结束时放开."""

    def __init__(self, lock: asyncio.Lock) -> None:
        self.lock = lock
        self.handed = False


class Replacer:
    def __init__(
        self, repo: Repository, locks: LibraryTaskLocks, keep: Path, rule: ReplaceRule, *, board: ReplaceBoard
    ) -> None:
        """``keep``: 换下来的旧文件放在哪个文件夹下; ``rule``: 哪些结论能换进片库."""
        self._rule = rule
        self._repo = repo
        self._locks = locks
        self._keep = keep
        self.board = board

    async def replace(self, job: TranscodeJob) -> TranscodeJob:
        """换不了抛 ``CannotReplace``."""
        return await self._change(job, back=False)

    async def restore(self, job: TranscodeJob) -> TranscodeJob:
        """把换下来的旧文件换回去, 这一件回到「可以换」. 抛出的同 ``replace``."""
        return await self._change(job, back=True)

    async def _change(self, job: TranscodeJob, *, back: bool) -> TranscodeJob:
        media = await self._repo.get_media_file(job.media_file_id) if job.media_file_id is not None else None
        library = await self._repo.get_library(media.library_id) if media is not None else None
        if media is None or library is None:
            raise CannotReplace("片库里已经没有这个文件")
        film = media.id or 0
        if self.board.busy(film):
            raise CannotReplace("这部片上一次的读写还没停下 (盘没有响应), 稍后再试")
        root = Path(library.root_for(media.path))
        try:
            swap = plan_of(job).swap
            if swap is not None and swap.back is (job.replaced_at is None):  # 上次已经换好, 只差把换出来的移走
                job = await self.board.finish(film, self._put_away(job, media, root, swap))
            if back is (job.replaced_at is not None):
                if stall.held_up(library.roots):  # (fork, Q425)
                    raise CannotReplace("这个库有读写卡住 (盘没有响应), 稍后再试")
                lock = await self._locks.get(media.library_id)
                if (left := self.board.left.get(lock)) is not None and not left.done():
                    raise CannotReplace("这个库里上一部片换文件的最后几步还没做完 (盘没有响应), 稍后再试")
                await lock.acquire()
                held = _Held(lock)
                try:
                    media = await self._repo.get_media_file(media.id or 0) or media  # 拿到锁以后的才是定稿
                    job = await self._swap(job, media, root, held, back=back)
                finally:
                    if not held.handed:
                        lock.release()
                if (swap := plan_of(job).swap) is not None:
                    job = await self.board.finish(film, self._put_away(job, media, root, swap))
        except Stalled as exc:
            raise CannotReplace(str(exc)) from exc
        except OSError as exc:
            raise CannotReplace(f"读写文件时出错: {exc}") from exc
        return job

    def _free_kept(self, folder: str, media: Path) -> Path:
        """(同步) 放换下来的旧文件的位置, 不覆盖以前放的."""
        return next(
            path
            for order in range(1, _MAX_SAME_NAME)
            if not (path := self._keep / folder / _numbered(media, order)).exists()
        )

    def _places(self, media: Path, source: Path, kept: Path, root: Path, *, back: bool) -> Swap:
        """(同步) 沿用片库里那个文件的名字, 与它同名的 NFO 和字幕因此不用动."""
        final = media.with_suffix(source.suffix)
        if final != media and _there(final, root):
            raise CannotReplace(f"{final} 已经有了")
        aside = media.with_name(media.name + _ASIDE)
        if _there(aside, root):  # 当成自己改过名会把它当作旧文件
            raise CannotReplace(f"上一次换下来的文件还没移走: {aside}. 先把那一件接着做完")
        return Swap(
            back=back,
            old=str(media),
            aside=str(aside),
            fresh=str(final.with_name(final.name + _FRESH)),
            final=str(final),
            kept=str(kept),
        )

    @owned_by(media_arg(2))
    async def _swap(self, job: TranscodeJob, media: MediaFile, root: Path, held: _Held, *, back: bool) -> TranscodeJob:
        swap, path = plan_of(job).swap, Path(media.path)
        film = media.id or 0
        moved = swap is not None and await within(partial(_there, Path(swap.aside), root), path=Path(swap.aside))
        if swap is not None and moved and swap.back is not back:
            raise CannotReplace("上次换到一半, 要先接着做完" + ("换回旧文件" if swap.back else "换进片库"))
        if swap is None or not moved:  # 片库里的文件还没动过
            if swap is not None:
                await self._forget(job, film, root, swap)
            if (other := await self._repo.transcode_swapping(film, besides=_id(job))) is not None:
                raise CannotReplace(f"这部片的第 {other} 件转码换到一半, 要先接着做完那一件")
            check = restorable if back else partial(replaceable, rule=self._rule)
            source, sha1 = await check(self._repo, job, media)
            turn = plan_of(job).turn
            saved = None
            if not back and turn is not None and turn.stage is not None:  # 旧的已经存好在那里
                saved = next((Path(item.path) for item in turn.files if item.video), None)
            kept = saved or await within(partial(self._free_kept, job.number or path.stem, path), path=self._keep)
            swap = await within(partial(self._places, path, source, kept, root, back=back), path=path)
            job = await self._save(job, swap)
            try:
                await self._bring(film, source, sha1, Path(swap.fresh))
            except BaseException:
                if not self.board.busy(film):  # 还在写的不删, 记录留着
                    await self._give_up(job, film, root, swap)
                raise
        # 从这里起动片库里的文件, 不让取消打断
        commit = self._commit(job, media, root, swap)
        held.handed = True
        return await self.board.finish(film, commit, lock=held.lock)

    async def _give_up(self, job: TranscodeJob, film: int, root: Path, swap: Swap) -> None:
        """换进来的还没就位就停下了: 清掉记录. 取消已经发生过, 因此这里自己限时, 不能让关闭等着没有响应的盘."""
        task = asyncio.create_task(self._forget(job, film, root, swap))
        self.board.track(film, task.done)
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        if (await asyncio.wait({task}, timeout=_LEAVE_S))[0] and not isinstance(task.exception(), Stalled | None):
            task.result()

    async def _bring(self, film: int, source: Path, expected: str | None, fresh: Path) -> None:
        """``expected``: 该是多少 SHA-1; 不知道时先读一遍 ``source``."""

        def copy(_stop: threading.Event, step: Callable[[], None]) -> None:
            fresh.unlink(missing_ok=True)  # 上次复制到一半的
            fsops.part_path(fresh).unlink(missing_ok=True)
            fsops.staged_copy(source, fresh, on_chunk=step)

        try:
            wanted = expected or await self.board.write(film, partial(sha1_of, source), patience=_COPY_PATIENCE_S)
            await self.board.write(film, copy, patience=_COPY_PATIENCE_S)
            sha1 = await self.board.write(film, partial(sha1_of, fresh), patience=_COPY_PATIENCE_S)
        except OSError as exc:
            raise CannotReplace(f"复制到片库时出错: {exc}") from exc
        if sha1.upper() != wanted.upper():
            raise CannotReplace("复制到片库以后再读一遍, 内容和要换进去的不一样")

    async def _commit(self, job: TranscodeJob, media: MediaFile, root: Path, swap: Swap) -> TranscodeJob:
        old, aside, fresh, final = Path(swap.old), Path(swap.aside), Path(swap.fresh), Path(swap.final)
        size, film = _size_of(job, swap), media.id or 0

        def rename(*_: object) -> None:
            if not _there(aside, root):
                fsops.move(old, aside, library_root=root, mover=fsops.raw_move, kind=OutputKind.VIDEO)
            if _there(fresh, root):
                fsops.create(final, lambda: fsops.raw_move(fresh, final), library_root=root, kind=OutputKind.VIDEO)
            if _size(final) != size:  # 断线时上面两步都可能什么也没做
                raise OSError(f"{final} 没有放好")

        def undo(*_: object) -> None:
            if not _there(aside, root):
                return
            if final.exists():
                fsops.remove(final, library_root=root, kind=OutputKind.VIDEO)
            fsops.move(aside, old, library_root=root, mover=fsops.raw_move, kind=OutputKind.VIDEO)

        async with get_watch_suspension().suspend([str(old.parent)]):
            try:
                await self.board.write(film, rename, leave=0)
                await self._update(media, final, size)
                now = None if swap.back else datetime.now(UTC)
                changed = await self._repo.change_transcode_job(_id(job), replaced_at=now)
            except Stalled as exc:  # 文件已经换过去了, 不往回改; 记录留着, 下次接着做
                raise CannotReplace(f"换到一半{exc}") from exc
            except Exception as exc:
                logger.exception("replacing failed, putting the library file back", job=job.id)
                try:
                    await self.board.write(film, undo, leave=0)
                except OSError as stuck:
                    raise CannotReplace(
                        f"没有换成, 片库里原来的文件也没能改回原名, 现在是 {aside}. 能读写以后再点一次会接着做完: {stuck}"
                    ) from exc
                with suppress(Stalled):
                    await self._forget(job, film, root, swap)
                await self._as_before(media, final)
                raise CannotReplace(f"没有换成, 片库里的文件没有变: {exc}") from exc
        logger.info("library file replaced", job=job.id, media=media.id, back=swap.back)
        return changed

    async def _update(self, media: MediaFile, final: Path, size: int | None) -> None:
        assert media.id is not None
        if str(final) != media.path:
            written = await self._repo.update_media_file_path(media.id, str(final))
            if written.updated is None:
                raise CannotReplace(f"片库里已经登记了 {final}")
        picture = await within(partial(probe_video_size.sync, final), path=final)
        await self._repo.update_media_file(media.id, size=size, oshash=None, codec=None)
        if picture is not None:
            await self._repo.update_media_file(
                media.id,
                video_width=picture.width,
                video_height=picture.height,
                video_frame_rate=picture.frame_rate,
                duration=picture.duration,
            )

    async def _as_before(self, media: MediaFile, final: Path) -> None:
        """文件退回以后, 库里登记的也退回. 登记的已经是别处 (被别的任务移走过) 时不动."""
        assert media.id is not None
        now = await self._repo.get_media_file(media.id)
        if now is None or now.path not in (media.path, str(final)):
            return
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
        aside = Path(swap.aside)
        output = Path(job.output) if job.output is not None else None
        film = media.id or 0
        spare = (
            swap.back and output is not None and await within(partial(_size, output), path=output) == job.output_size
        )

        current = await self._repo.get_media_file(film)  # 可能已经被整理移走
        now = Path(current.path if current is not None else swap.final)
        try:
            if not spare:
                job, swap = await self._keep_elsewhere(job, root, swap)
            kept, plan = Path(swap.kept), plan_of(job)

            def leave(_stop: threading.Event, step: Callable[[], None]) -> None:
                _leave(aside, None if spare else kept, root, step)

            def drop(stop: threading.Event, step: Callable[[], None]) -> None:
                _drop_kept(plan.kept, now, _size_of(job, swap), stop, step)

            await self.board.write(film, leave, patience=_COPY_PATIENCE_S, leave=0)
            if swap.back:
                await self.board.write(film, drop, patience=_COPY_PATIENCE_S, leave=0)
        except (OSError, Stalled) as exc:
            logger.warning("replaced file not moved away", job=job.id, media=media.id, error=str(exc))
            raise CannotReplace(
                f"已经换好, 但换出来的文件没能移到 {swap.kept}, 还在 {aside}. 再点一次会接着移; "
                f"那个位置不能用了就在设置里换一个文件夹: {exc}"
            ) from exc
        if not swap.back:
            plan = plan.model_copy(update={"swap": None, "kept": swap.kept})
            return await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))
        compare = plan.compare.model_copy(update={"path": str(now)}) if plan.compare is not None else None
        plan = plan.model_copy(update={"swap": None, "kept": None, "compare": compare})
        return await self._repo.change_transcode_job(
            _id(job), plan=plan.model_dump(mode="json"), output=job.output if spare else swap.kept
        )

    async def _keep_elsewhere(self, job: TranscodeJob, root: Path, swap: Swap) -> tuple[TranscodeJob, Swap]:
        """记下的存放位置不能用、而用户换过设置时, 改用现在的文件夹并记下. 拿不准就照旧.

        只改记录: 换出来的文件移到新位置、大小核对过以后才删. 原位置没有响应时抛 ``Stalled``: 那边可能有拷到一半或拷完的一份.
        """
        aside, kept = Path(swap.aside), Path(swap.kept)
        if kept.is_relative_to(self._keep) or not await within(partial(_there, aside, root), path=aside):
            return job, swap
        if not await within(partial(_spot_given_up, kept), path=kept):
            return job, swap
        old = Path(swap.old)
        fresh = await within(partial(self._free_kept, job.number or old.stem, old), path=self._keep)
        swap = swap.model_copy(update={"kept": str(fresh)})
        logger.warning("kept folder changed for a half finished replacement", job=job.id, was=str(kept))
        return await self._save(job, swap), swap

    async def _save(self, job: TranscodeJob, swap: Swap | None) -> TranscodeJob:
        plan = plan_of(job).model_copy(update={"swap": swap})
        return await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))

    async def _forget(self, job: TranscodeJob, film: int, root: Path, swap: Swap) -> None:
        """没换成: 删掉复制过去的, 清掉记录. 删不掉时记录留着, 下次再删; 盘没有响应时抛 ``Stalled``."""
        fresh = Path(swap.fresh)

        def clear(*_: object) -> None:
            for path in (fresh, fsops.part_path(fresh)):
                if _there(path, root):  # 断线时抛 OSError, 不当成已经没有
                    path.unlink(missing_ok=True)

        try:
            await self.board.write(film, clear, patience=_FORGET_S, leave=0)
        except OSError as exc:
            logger.warning("half copied file not removed", job=job.id, error=str(exc))
            return
        await self._save(job, None)


async def replaceable(
    repo: Repository, job: TranscodeJob, media: MediaFile, *, rule: ReplaceRule
) -> tuple[Path, str | None]:
    """能换时返回要换进片库的文件与它的 SHA-1. 不该换的抛 ``CannotReplace``."""
    if job.status != TranscodeStatus.DONE:
        raise CannotReplace("还没有转好")
    if not rule.allows(job):
        if job.verdict == TranscodeVerdict.WORSE:
            raise CannotReplace("新的不比片库里现有的好; 要换就在画质档位里关掉「比片库现有的好一点」")
        raise CannotReplace("没能和片库现有的比较")
    before = plan_of(job).compare
    path = Path(media.path)
    size = await within(partial(_size, path), path=path)
    if before is None or before.path != media.path or size != before.size:
        raise CannotReplace(f"比较以后片库里的文件变过: {path}")
    output = Path(job.output) if job.output is not None else None
    if output is None or await within(partial(_size, output), path=output) != job.output_size:
        raise CannotReplace(f"转好的文件不在了或变过: {job.output}")
    if job.original_id is not None:
        original = await repo.cloud115_original(job.original_id)
        if original is None or original.status != Cloud115OriginalStatus.VERIFIED:
            raise CannotReplace("原档还没有在 115 上核实过")
    return output, job.output_sha1


async def restorable(_repo: Repository, job: TranscodeJob, media: MediaFile) -> tuple[Path, str | None]:
    """能换回时返回换下来的旧文件; 它的 SHA-1 没有记过. 不能换回的抛 ``CannotReplace``."""
    plan = plan_of(job)
    path = Path(media.path)
    if await within(partial(_size, path), path=path) != job.output_size:
        raise CannotReplace(f"换好以后片库里的文件又变过: {media.path}")
    size = None
    if plan.kept is not None:
        size = await within(partial(_size, Path(plan.kept)), path=Path(plan.kept))
    if plan.kept is None or plan.compare is None or size != plan.compare.size:
        raise CannotReplace(f"换下来的旧文件不在了或变过: {plan.kept}")
    return Path(plan.kept), None


def _leave(aside: Path, kept: Path | None, root: Path, step: Callable[[], None]) -> None:
    """(同步) ``aside`` 移到 ``kept``; ``None`` = 别处已经有同样的一份, 移到回收站."""
    if not _there(aside, root):
        if kept is not None and not kept.exists():
            raise OSError(f"{kept} 不在")
        return  # 上次移好了, 没来得及记
    if kept is not None and (_size(kept) is None or _size(kept) != _size(aside)):  # 两边都读不到不算一样
        kept.parent.mkdir(parents=True, exist_ok=True)
        fsops.part_path(kept).unlink(missing_ok=True)  # 上次复制到一半的
        mover = partial(fsops.staged_move, on_chunk=step)
        fsops.move(aside, kept, library_root=root, mover=mover, kind=OutputKind.VIDEO)
    else:
        fsops.remove(aside, library_root=root, kind=OutputKind.VIDEO)


def _drop_kept(
    kept: str | None, final: Path, size: int | None, stop: threading.Event, step: Callable[[], None]
) -> None:
    """(同步) 旧文件换回片库以后, 删掉外面留着的那一份."""
    if kept is None:
        return
    if _size(final) != size:
        raise OSError(f"{final} 不在或变过")
    copy = Path(kept)
    if get_journal().active:  # 测试模式里可能要撤回
        fsops.remove(copy, missing_ok=True, kind=OutputKind.VIDEO)
    elif copy.exists():
        if sha1_of(final, stop, step) != sha1_of(copy, stop, step):
            raise OSError(f"{final} 和存着的旧文件内容不一样, 存着的留着")
        copy.unlink()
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


def _there(path: Path, root: Path) -> bool:
    """(同步) ``path`` 在不在. 网络盘断线时 ``exists`` 也返回假, 因此先读它所在的文件夹, 读不到时抛 ``OSError``.

    文件夹本身不在而 ``root`` (片库根目录) 可读时就是不在 (用户整理后旧文件夹删掉了). 根目录读不出、是空的,
    或上面有指向别处的链接时仍抛: 可能只是盘或链到的地方没接上.
    """
    try:
        with os.scandir(path.parent):
            return path.exists()
    except FileNotFoundError, NotADirectoryError:
        if probe_root(root) is not RootState.READABLE or _behind_link(path.parent):
            raise
        return False


def _behind_link(folder: Path) -> bool:
    """(同步) 还在的最近一层是不是在链接 (或联接) 之下."""
    return any(part.is_symlink() or part.is_junction() for part in (folder, *folder.parents))


def _spot_given_up(kept: Path) -> bool:
    """(同步) 设置改过以后, 原来记下的存放位置能不能不要了: 它的盘根读不出, 或确实没有这个文件."""
    if probe_root(kept.anchor or ".") is not RootState.READABLE:
        return True
    return probe_path(kept) is Presence.ABSENT


def _id(job: TranscodeJob) -> int:
    assert job.id is not None
    return job.id


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None
