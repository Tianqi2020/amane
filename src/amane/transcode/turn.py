"""替换一件走的步骤 (``plan.turn``): 旧的存到本机 → (传到 115) → 换进片库 → 写新刮削内容 → (传到 115 并核对) → 删本机的.

这里做动片库与本机文件的几步: 存、换、写、换回、删. 传与核对在 ``cloud115/jobs/transcoded_upload.py``.
旧的内容存好并核对过以前 (开着上传时是传到 115 核对过以前), 片库里的东西一样都不覆盖.
每一步做完才记下阶段, 中断后从记下的阶段接着做, 已经做好的不重做.
"""

from __future__ import annotations

import hashlib
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import structlog

from ..cloud115.jobs.local import film_folder
from ..cloud115.jobs.records import plan_of as fetch_plan
from ..concurrency.detached import Stalled, progressing, within
from ..db.cloud115_models import Cloud115JobKind
from ..db.transcode_models import SavedFile, TranscodeStatus, Turn, TurnStage
from ..library import fsops
from ..library.journal import get_journal
from ..library.pack_io import sha1_of
from ..library.rules import is_in_reserved_dir, is_work_file
from ..observability.recorder import get_task_id
from ..organize.path_templates import normalize_link_template
from .records import plan_of, turn_of
from .replace import CannotReplace, NotYet, Replacer, _id, _there, replaceable

if TYPE_CHECKING:
    from collections.abc import Awaitable, Collection, Sequence

    from ..config import HotSettings
    from ..db.models import Library, MediaFile, Metadata
    from ..db.repository import Repository
    from ..db.transcode_models import ReplaceRule, TranscodeJob
    from ..handlers._common import LibraryTaskLocks
    from ..handlers.file import CompanionTargets
    from ..media import ResourceStore
    from ..net.http import WebClient

logger = structlog.get_logger()

_PATIENCE_S = 600.0
"""复制、算 SHA-1 时这么久没有进展, 算盘没有响应."""
_SAVE_ROUNDS = 3
_MAX_SAME_NAME = 100
_SEPARATORS = "-._ "
_OUTSIDE = "_outside"
_SIDE_SUFFIXES = (".amane-old", ".amane-new", ".part", ".tmp")

RESTORABLE = (TurnStage.SWAPPED, TurnStage.WRITTEN, TurnStage.CONFIRMED)
ABANDONABLE = (TurnStage.SAVING, TurnStage.SAVED, TurnStage.ARCHIVED)
"""片库还没动过: 可以「不换了」."""
_MEDIAINFO = "-mediainfo.xml"
_EARLIEST = datetime.min.replace(tzinfo=UTC)
_CHANGED = "_changed"

_Listed = list[tuple[str, Path, int, int]]
"""(相对影片文件夹的名字, 位置, 大小, 修改时间)."""


def files_digest(files: list[SavedFile]) -> str:
    """刮削内容 (视频以外) 的摘要: 一样就不用重传."""
    items = sorted((item.name, item.size, item.sha1) for item in files if not item.video)
    return hashlib.sha1(repr(items).encode(), usedforsecurity=False).hexdigest() if items else ""


def _order(job: TranscodeJob) -> tuple[datetime, int]:
    """同片几碟存旧内容的先后."""
    return (turn_of(job).copied_at or _EARLIEST, job.id or 0)


def _spare_spot(folder: Path, parts: list[str], taken: set[str]) -> Path:
    """存「写之前变过的」附属文件的位置: ``_changed/<名>``, 被记录占着时 ``_changed-2/<名>``、``_changed-3/<名>``…

    ``taken``: 现有记录与 ``turn.stale`` 里的位置. 那里没有记录指着、却有文件的, 是上次复制到一半或复制完没来得及记的,
    照样盖掉. 前提: ``turn.folder`` 是这一件选定时就空着或新建的文件夹, ``_changed*`` 下面只有本程序写的东西.
    """
    for order in range(1, _MAX_SAME_NAME):
        top = _CHANGED if order == 1 else f"{_CHANGED}-{order}"
        path = folder.joinpath(top, *parts)
        if str(path) not in taken:
            return path
    raise CannotReplace(f"存放旧文件的文件夹里同名的太多: {folder / _CHANGED}")


def _in_library(job: TranscodeJob) -> bool:
    """片库里已经是 (或正在换成) 新影片: 记了 swapped 以后的阶段, 或换进片库以后、记阶段以前中断的 (阶段还在存的那几步)."""
    stage = turn_of(job).stage
    if stage in RESTORABLE:
        return True
    return stage in ABANDONABLE and (job.replaced_at is not None or plan_of(job).swap is not None)


type CompanionLocator = Callable[
    [Repository, MediaFile, Metadata, Library, Sequence[Path] | None], Awaitable[CompanionTargets]
]
"""``handlers.file.companion_targets``. 处理器依赖本模块, 所以由调用方传入."""


class CompanionWriter(Protocol):
    """``handlers.file.write_companions``. 处理器依赖本模块, 所以由调用方传入."""

    def __call__(
        self,
        repo: Repository,
        media_file_id: int,
        config: HotSettings,
        resource_store: ResourceStore,
        *,
        web_client: WebClient | None = None,
        safe_dirs: Sequence[Path] | None = (),
        watermark_dir: Path | None = None,
        mediainfo: bool = False,
        saved: Collection[Path] = (),
    ) -> Awaitable[str | None]: ...


class Turner:
    """用户点了替换 / 换回以后做的事."""

    def __init__(
        self,
        repo: Repository,
        locks: LibraryTaskLocks,
        replacer: Replacer,
        *,
        hot: HotSettings,
        replaced: Path,
        rule: ReplaceRule,
        write_companions: CompanionWriter,
        companion_targets: CompanionLocator,
        resource_store: ResourceStore | None,
        web_client: WebClient | None = None,
        safe_dirs: list[Path] | None = None,
        watermark_dir: Path | None = None,
    ) -> None:
        self._repo = repo
        self._locks = locks
        self._replacer = replacer
        self._hot = hot
        self._replaced = replaced
        self._rule = rule
        self._write_companions = write_companions
        self._companion_targets = companion_targets
        self._store = resource_store
        self._web = web_client
        self._safe_dirs = safe_dirs
        self._watermarks = watermark_dir

    async def replace(self, job: TranscodeJob) -> tuple[str, str]:
        """往下做到要等传输或做完为止. 返回 (停在哪: ``saved`` 等传 / ``replaced``, 附带说明).

        做不下去抛 ``CannotReplace``; 原因记在 ``turn.problem``.
        """
        if turn_of(job).back:
            raise CannotReplace("正在换回, 要先做完")
        try:
            return await self._forward(job)
        except Exception as exc:
            error = await self._trouble(job, exc)
            if error is exc:
                raise
            raise error from exc

    async def _trouble(self, job: TranscodeJob, exc: Exception) -> CannotReplace:
        """一部做不下去: 记下原因, 返回给任务结果用的异常."""
        if not isinstance(exc, CannotReplace):
            logger.warning("replacing step failed", job=job.id, exc_info=exc)
        reason = str(exc) or type(exc).__name__
        current = await self._repo.transcode_job(_id(job))
        if current is not None and turn_of(current).stage is not None and not isinstance(exc, NotYet):
            await self._repo.change_transcode_turn(_id(job), frm=None, problem=reason)
        return exc if isinstance(exc, NotYet) else CannotReplace(reason)

    async def _film(self, job: TranscodeJob) -> tuple[MediaFile, Library]:
        media = await self._repo.get_media_file(job.media_file_id) if job.media_file_id is not None else None
        library = await self._repo.get_library(media.library_id) if media is not None else None
        if media is None or library is None:
            raise CannotReplace("片库里已经没有这个文件")
        return media, library

    async def _reload(self, job: TranscodeJob) -> TranscodeJob:
        current = await self._repo.transcode_job(_id(job))
        if current is None:
            raise CannotReplace("这件转码已经删掉了")
        return current

    async def _forward(self, job: TranscodeJob) -> tuple[str, str]:
        upload = self._hot.transcode.upload_replaced
        note, rounds = "", 0
        while True:
            match turn_of(job).stage:
                case None:
                    job = await self._start(job, upload=upload)
                case TurnStage.SAVING:
                    rounds += 1
                    if rounds > _SAVE_ROUNDS:
                        raise CannotReplace("片库里这部片的文件一直在变, 没能存好")
                    job = await self._save_old(job)
                case TurnStage.SAVED if upload:
                    return "saved", note
                case TurnStage.SAVED | TurnStage.ARCHIVED:
                    job, changed = await self._swap(job)
                    note = changed or note
                case TurnStage.SWAPPED if upload and turn_of(job).owed:
                    return "saved", note
                case TurnStage.SWAPPED:
                    note = await self._write_new(job) or note
                    job = await self._reload(job)
                case _:
                    return "replaced", note

    async def _start(self, job: TranscodeJob, *, upload: bool) -> TranscodeJob:
        media, _ = await self._film(job)
        if job.replaced_at is not None:
            raise CannotReplace("已经换过了")
        await replaceable(self._repo, job, media, rule=self._rule)
        if upload and not job.match_key:
            raise CannotReplace("认不出番号, 传不到 115; 关掉「传到 115」再换")
        for other in await self._repo.transcodes_turning():
            if other.id == job.id or other.media_file_id != job.media_file_id:
                continue
            before = turn_of(other)
            settled = before.stage in (TurnStage.WRITTEN, TurnStage.CONFIRMED) and not before.back
            if upload or not settled or plan_of(other).swap is not None:
                raise CannotReplace("这个文件上一次换的还没走完, 走完再换")
            await self._repo.change_transcode_turn(_id(other), frm=(turn_of(other).stage,), stage=TurnStage.CLEARED)
        # 换回以后再替换: 上一轮传过的内容包不算这一轮已传; 视频包记录留着, 同样的视频不重传
        before = turn_of(job).old
        old = before.model_copy(update={"extras": None, "digest": ""}) if before is not None else None
        await self._repo.change_transcode_turn(
            _id(job),
            frm=(None,),
            stage=TurnStage.SAVING,
            back=False,
            task_id=get_task_id(),
            writing=False,
            owed=False,
            files=[],
            folder="",
            written=[],
            verified=[],
            copied_at=None,
            old=old,
            stale=[],
        )
        return await self._reload(job)

    async def _folder(self, job: TranscodeJob, media: MediaFile) -> Path:
        """本机放这一件旧文件的文件夹; 选定就先记下."""
        turn = turn_of(job)
        if turn.folder:
            return Path(turn.folder)
        place = plan_of(job).folder
        base = film_folder(self._replaced, job.number or Path(media.path).stem, job.variant, place)
        taken = await self._repo.transcode_turn_folders(besides=_id(job))

        def pick() -> Path:
            for order in range(1, _MAX_SAME_NAME):
                path = base if order == 1 else base.with_name(f"{base.name} ({order})")
                if str(path) not in taken and (not path.exists() or (path.is_dir() and not any(path.iterdir()))):
                    return path
            raise CannotReplace(f"存放旧文件的文件夹里同名的太多: {base}")

        folder = await within(pick, path=self._replaced)
        await self._repo.change_transcode_turn(_id(job), frm=(TurnStage.SAVING,), folder=str(folder))
        return folder

    async def _discs(self, job: TranscodeJob, media: MediaFile) -> list[tuple[TranscodeJob, MediaFile]]:
        """同一文件夹里同一部片别的文件上写过新内容的件."""
        folder = Path(media.path).parent
        found: list[tuple[TranscodeJob, MediaFile]] = []
        for other in await self._repo.transcodes_written(besides=_id(job)):
            film = await self._repo.get_media_file(other.media_file_id) if other.media_file_id is not None else None
            if (
                film is not None
                and film.id != media.id
                and film.metadata_id is not None
                and film.metadata_id == media.metadata_id
                and Path(film.path).parent == folder
            ):
                found.append((other, film))
        return found

    async def _siblings(self, job: TranscodeJob, media: MediaFile) -> set[tuple[str, int, int]]:
        """别的碟写下的附属文件: 要保的旧内容在那一件手里, 这一件不用再存."""
        return {entry for other, _ in await self._discs(job, media) for entry in turn_of(other).written}

    async def _current(self, job: TranscodeJob, media: MediaFile, library: Library) -> _Listed:
        """片库里现在归这一件存的."""
        video = Path(media.path)
        theirs = await self._siblings(job, media)
        listed = await library_files(
            self._repo, media, library, self._safe_dirs, companion_targets=self._companion_targets
        )
        return [item for item in listed if item[1] == video or (item[0], item[2], item[3]) not in theirs]

    async def _save_old(self, job: TranscodeJob) -> TranscodeJob:
        media, library = await self._film(job)
        film = media.id or 0
        if self._replacer.board.busy(film):
            raise CannotReplace("这部片上一次的读写还没停下 (盘没有响应), 稍后再试")
        folder = await self._folder(job, media)
        job = await self._reload(job)
        listed = await self._current(job, media, library)
        kept = {
            item.name: item
            for item in turn_of(job).files
            if not item.gone or await within(partial(_size, Path(item.path)), path=Path(item.path)) == item.size
        }
        for name, source, size, mtime_ns in listed:
            local = folder.joinpath(*(_OUTSIDE if part == ".." else part for part in name.split("/")))
            saved = kept.get(name)
            if (
                saved is None
                or saved.gone
                or (saved.size, saved.mtime_ns) != (size, mtime_ns)
                or await within(partial(_size, local), path=local) != size
            ):
                kept[name] = await self._store_one(film, name, source, local, size, mtime_ns, media)
                await self._repo.change_transcode_turn(
                    _id(job), frm=(TurnStage.SAVING,), files=list(kept.values()), copied_at=datetime.now(UTC)
                )
        if _stamps(await self._current(job, media, library)) != _stamps(listed):
            return job  # 存的工夫又变了, 再来一遍
        names = {name for name, *_ in listed}
        files = [item.model_copy(update={"gone": item.name not in names}) for item in kept.values()]
        video = next((item for item in files if item.video and not item.gone), None)
        if video is None:
            raise CannotReplace(f"片库里的影片不见了: {media.path}")
        plan = plan_of(job).model_copy(update={"kept": video.path})
        await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))
        await self._repo.change_transcode_turn(_id(job), frm=(TurnStage.SAVING,), stage=TurnStage.SAVED, files=files)
        return await self._reload(job)

    async def _store_one(
        self, film: int, name: str, source: Path, local: Path, size: int, mtime_ns: int, media: MediaFile
    ) -> SavedFile:
        sha1 = await self._copy(film, source, local)
        video = source == Path(media.path)
        return SavedFile(name=name, path=str(local), size=size, sha1=sha1, mtime_ns=mtime_ns, video=video)

    async def _copy(self, film: int, source: Path, local: Path) -> str:
        """复制到本机并重读核对, 返回 SHA-1."""
        digest = hashlib.sha1(usedforsecurity=False)

        def copy(_stop: threading.Event, step: Callable[[], None]) -> None:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.unlink(missing_ok=True)  # 上次复制到一半或过时的
            fsops.part_path(local).unlink(missing_ok=True)
            fsops.staged_copy(source, local, on_chunk=step, digest=digest)

        await self._replacer.board.write(film, copy, patience=_PATIENCE_S)
        wanted = digest.hexdigest().upper()
        if (await self._replacer.board.write(film, partial(sha1_of, local), patience=_PATIENCE_S)).upper() != wanted:
            raise CannotReplace(f"存到本机以后再读一遍, 内容和片库里的不一样: {local}")
        return wanted

    async def _swap(self, job: TranscodeJob) -> tuple[TranscodeJob, str]:
        media, library = await self._film(job)
        turn = turn_of(job)
        video = Path(media.path)
        root = Path(library.root_for(media.path))
        swap = plan_of(job).swap
        half = swap is not None and await within(partial(_there, Path(swap.aside), root), path=Path(swap.aside))
        if job.replaced_at is None and not half:  # 片库里的还没动过: 存了以后没变过才换
            listed = await self._current(job, media, library)
            expected = sorted((f.name, f.size, f.mtime_ns) for f in turn.files if not f.gone)
            intact = await within(partial(_all_there, turn.files), path=self._replaced)
            if not intact or _stamps(listed) != expected:
                await self._repo.change_transcode_turn(_id(job), frm=(turn.stage,), stage=TurnStage.SAVING)
                logger.info("library files changed after saving, saving again", job=job.id, video=video.name)
                return await self._reload(job), "存好以后片库里的文件变过, 重新存了一遍"
        await self._replacer.replace(job)
        await self._repo.change_transcode_turn(
            _id(job), frm=(TurnStage.SAVED, TurnStage.ARCHIVED), stage=TurnStage.SWAPPED
        )
        return await self._reload(job), ""

    async def _write_new(self, job: TranscodeJob) -> str:
        """在影片现在的位置写新刮削内容. 返回附带说明."""
        media, library = await self._film(job)
        if self._store is None:
            raise CannotReplace("没有图片缓存, 写不了刮削内容")
        lock = await self._locks.get(library.id or 0)
        async with lock:
            job = await self._reload(job)
            turn = turn_of(job)
            upload = self._hot.transcode.upload_replaced
            if not turn.writing:
                await self._keep_changed(job, media, library)
                turn = turn_of(await self._reload(job))
                sent = turn.old
                others = any(not item.video for item in turn.files)
                if upload and sent is not None and others and sent.digest != files_digest(turn.files):
                    await self._repo.change_transcode_turn(
                        _id(job), frm=(TurnStage.SWAPPED,), owed=True, moved_at=datetime.now(UTC)
                    )
                    return "换进去以后片库里的附属文件改过, 传上去以后再写新的"
                await self._repo.change_transcode_turn(_id(job), frm=(TurnStage.SWAPPED,), writing=True, owed=False)
            names = [item.name for item in turn.files]
            names += [name for name, _, _ in await self._siblings(job, media)]
            skipped = await self._write_companions(
                self._repo,
                media.id or 0,
                self._hot,
                self._store,
                web_client=self._web,
                safe_dirs=self._safe_dirs,
                watermark_dir=self._watermarks,
                saved=[Path(os.path.normpath(Path(media.path).parent / item.name)) for item in turn.files],
                mediainfo=any(name.endswith(_MEDIAINFO) for name in names),
            )
            media, library = await self._film(job)
            own = {item.name for item in turn.files if not item.gone}
            listed = {
                name: (name, size, mtime_ns)
                for name, path, size, mtime_ns in await library_files(
                    self._repo, media, library, self._safe_dirs, companion_targets=self._companion_targets
                )
                if path != Path(media.path)
            }
            theirs: set[str] = set()
            for other, _ in await self._discs(job, media):
                entries = turn_of(other).written
                theirs.update(name for name, _, _ in entries)
                # 别的碟新写的又被这次写过: 记的大小和时间跟着改, 它换回时才认得出
                fresh = [
                    listed.get(name, (name, size, at)) if name not in own else (name, size, at)
                    for name, size, at in entries
                ]
                if fresh != entries:
                    await self._repo.change_transcode_turn(_id(other), frm=(turn_of(other).stage,), written=fresh)
            written = [entry for name, entry in listed.items() if name in own or name not in theirs]
        await self._repo.change_transcode_turn(
            _id(job), frm=(TurnStage.SWAPPED,), only_back=False, stage=TurnStage.WRITTEN, writing=False, written=written
        )
        return skipped or ""

    async def _keep_changed(self, job: TranscodeJob, media: MediaFile, library: Library) -> None:
        """写之前片库里的附属文件和存下的不一样了: 把变了的、多出来的存下."""
        turn = turn_of(job)
        video = Path(media.path)
        folder = Path(turn.folder)
        files = {item.name: item for item in turn.files}
        stale = list(turn.stale)
        # 看存下的这份传没传到 115, 不看现在的开关: 关着开关换进、再打开时, 本机那份仍是仅有的
        sent = turn.old is not None and turn.old.digest == files_digest(turn.files)
        for name, source, size, mtime_ns in await self._current(job, media, library):
            if source == video:
                continue
            saved = files.get(name)
            if saved is not None and not saved.gone and (saved.size, saved.mtime_ns) == (size, mtime_ns):
                continue
            parts = [_OUTSIDE if part == ".." else part for part in name.split("/")]
            before = f"_previous/{name}"
            if not sent and saved is not None and before not in files:  # 还没传: 原来那份另记一条, 照样传、照样清
                files[before] = saved.model_copy(update={"name": before, "gone": True})
            taken = {item.path for item in files.values()} | {path for path, _ in stale}
            local = _spare_spot(folder, parts, taken)  # 不往记录指着的文件上写
            files[name] = await self._store_one(media.id or 0, name, source, local, size, mtime_ns, media)
            if saved is not None and saved.path not in {item.path for item in files.values()}:
                stale.append((saved.path, saved.size))
            await self._repo.change_transcode_turn(
                _id(job),
                frm=(TurnStage.SWAPPED,),
                files=list(files.values()),
                stale=stale,
                copied_at=datetime.now(UTC),
            )
        if gone := await _drop_stale(list(files.values()), stale):
            left = [entry for entry in stale if entry[0] not in gone]
            await self._repo.change_transcode_turn(_id(job), frm=(TurnStage.SWAPPED,), stale=left)

    async def restore(self, job: TranscodeJob) -> None:
        """换回: 旧影片与旧刮削内容放回片库, 这一件回到「可以换」. 片库还没动过的是「不换了」."""
        try:
            turn = turn_of(job)
            if turn.stage in ABANDONABLE and job.replaced_at is None:
                await self._abandon(job)
                return
            if (found := await self._restore_blocker(job)) is not None:
                raise _wait_for(*found)
            if turn.stage in ABANDONABLE:
                await self._repo.change_transcode_turn(_id(job), frm=ABANDONABLE, stage=TurnStage.SWAPPED)
            if (
                await self._repo.change_transcode_turn(
                    _id(job), frm=RESTORABLE, back=True, problem="", task_id=get_task_id()
                )
                is None
            ):
                raise CannotReplace("现在不能换回")
            job = await self._reload(job)
            if job.replaced_at is not None or plan_of(job).swap is not None:
                await self._replacer.restore(job)
                job = await self._reload(job)
            await self._put_back(job)
        except Exception as exc:
            error = await self._trouble(job, exc)
            current = await self._repo.transcode_job(_id(job))
            if current is not None and current.replaced_at is not None and plan_of(current).swap is None:
                # 一样都还没动: 不算换回到一半, 用户可以另作打算
                await self._repo.change_transcode_turn(_id(job), frm=RESTORABLE, back=False)
            if error is exc:
                raise
            raise error from exc

    async def hold(self, job_id: int, blocked: NotYet) -> None:
        """换回一轮下来还被别的碟挡着: 记成这一件的问题, 写明挡着的是哪一碟、该点哪个按钮. 有问题的 follow 不自动往前."""
        current = await self._repo.transcode_job(job_id)
        if current is None or (turn := turn_of(current)).stage is None:
            return
        if turn.back:
            button = "「接着做」接着换回"
        elif turn.stage in RESTORABLE:
            button = "「换回」"
        else:  # 已换进片库、还没记 ``swapped``: 这时没有「换回」
            button = "「接着做」, 做完再点「换回」"
        text = f"同一部片后换的 {blocked.blocker} 要先换回: 换回它以后再点这一件的{button}"
        await self._repo.change_transcode_turn(job_id, frm=None, problem=text)

    async def _restore_blocker(self, job: TranscodeJob) -> tuple[TranscodeJob, MediaFile] | None:
        """先换回这一件会让共用的旧文件丢掉时, 返回要先换回的那一件和它的影片 (挡着的里面最后存的), 否则空.

        同片几碟按 ``_order`` 排先后. 一件开始写以后不再存, 所以先存的那件存下的不含后存那件写的; 后存的那件存下的
        可能是先存那件写了一半的, 也可能没存共用文件. 只有后存的、还在换着的件会挡: 它在写到一半 (接着写不再比对,
        会盖掉放回去的旧文件), 或它存的同名附属文件和这一件存的内容不同 (它换回时会把它那份放回去盖掉).
        """
        job = await self._reload(job)
        media = await self._repo.get_media_file(job.media_file_id) if job.media_file_id is not None else None
        if media is None or media.metadata_id is None:
            return None
        mine = {item.name: item.sha1 for item in turn_of(job).files if not item.video and not item.gone}
        folder, key = Path(media.path).parent, _order(job)
        found: tuple[tuple[datetime, int], TranscodeJob, MediaFile] | None = None
        for other in await self._repo.transcodes_turning():
            turn = turn_of(other)
            if other.id == job.id or other.media_file_id is None or not _in_library(other) or _order(other) <= key:
                continue
            film = await self._repo.get_media_file(other.media_file_id)
            if (
                film is None
                or film.id == media.id
                or film.metadata_id != media.metadata_id
                or Path(film.path).parent != folder
            ):
                continue
            differs = any(
                mine.get(item.name, item.sha1) != item.sha1 for item in turn.files if not item.video and not item.gone
            )
            if (turn.writing or differs) and (found is None or _order(other) > found[0]):
                found = (_order(other), other, film)
        return found[1:] if found is not None else None

    async def _abandon(self, job: TranscodeJob) -> None:
        """不换了: 片库里一样都不碰, 只删本机存的那一份."""
        media, library = await self._film(job)
        swap = plan_of(job).swap
        root = Path(library.root_for(media.path))
        if swap is not None and await within(partial(_there, Path(swap.aside), root), path=Path(swap.aside)):
            raise CannotReplace("换到一半了, 要先接着做完")
        # 先标上, 传输看到就不再动这一件
        if await self._repo.change_transcode_turn(_id(job), frm=ABANDONABLE, back=True, task_id=get_task_id()) is None:
            raise CannotReplace("现在不能取消")
        if swap is not None:
            await self._replacer._forget(job, media.id or 0, root, swap)
        job = await self._reload(job)
        turn = turn_of(job)
        for index, item in enumerate(turn.files):  # 片库里已经没有或变过的, 本机这份可能是仅有的
            target = Path(media.path) if item.video else Path(os.path.normpath(Path(media.path).parent / item.name))
            if not item.gone and not await within(partial(_still, target, item.size, root), path=target):
                turn.files[index] = item.model_copy(update={"gone": True})
        await self._drop_saved(turn, videos=True)
        if turn.folder:
            await within(partial(_prune, Path(turn.folder)), path=self._replaced)
        plan = plan_of(job).model_copy(update={"kept": None})
        await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))
        await self._repo.change_transcode_turn(
            _id(job),
            frm=ABANDONABLE,
            stage=None,
            back=False,
            files=[],
            folder="",
            task_id=None,
            owed=False,
            copied_at=None,
            stale=[],
        )

    async def _drop_saved(self, turn: Turn, *, videos: bool) -> None:
        """删本机存的. 片库里早没了的 (``gone``) 只有本机这一份, 已在 v00 里才删."""
        old = turn.old
        for item in turn.files:
            sent = old is not None and (
                old.content == item.sha1 if item.video else old.digest == files_digest(turn.files)
            )
            if (videos or not item.video) and (sent or not item.gone):
                await within(partial(_unlink_sized, Path(item.path), item.size), path=Path(item.path))
        await _drop_stale(turn.files, turn.stale)

    async def _remove_new(self, job: TranscodeJob, media: MediaFile, root: Path) -> None:
        """换回时这次新写出来、写完没动过的移进回收目录. 别的碟还换着时共用的交给它, 它换回时再移."""
        turn = turn_of(job)
        video = Path(media.path)
        had = {item.name for item in turn.files if not item.gone}
        originals = {(item.name, item.size, item.mtime_ns) for item in turn.files}
        others = [
            other
            for other, _ in await self._discs(job, media)
            if turn_of(other).stage not in (None, TurnStage.SAVING, TurnStage.SAVED, TurnStage.ARCHIVED)
            and not turn_of(other).back
        ]
        handed: list[tuple[str, int, int]] = []
        for name, size, mtime_ns in turn.written:
            if name in had or (name, size, mtime_ns) in originals:
                continue
            if others and not Path(name).name.casefold().startswith(video.stem.casefold()):
                handed.append((name, size, mtime_ns))
                continue
            target = Path(os.path.normpath(video.parent / name))
            await self._replacer.board.write(
                media.id or 0, partial(_remove_as_written, target, size, mtime_ns, root), patience=_PATIENCE_S
            )
        if handed:
            other = others[0]
            merged = {entry[0]: entry for entry in [*handed, *turn_of(other).written]}
            await self._repo.change_transcode_turn(
                _id(other), frm=(turn_of(other).stage,), written=list(merged.values())
            )

    async def _put_back(self, job: TranscodeJob) -> None:
        """视频以外的放回去: 内容不一样才换, 换掉的进回收目录. 放好以后删本机存的.

        清进度也在锁里, 释放锁以后别的碟比对时不会再把这一件的 ``written`` 当成别碟的.
        """
        media, library = await self._film(job)
        turn = turn_of(job)
        folder, root = Path(media.path).parent, Path(library.root_for(media.path))
        others = [item for item in turn.files if not item.video and not item.gone]
        lock = await self._locks.get(media.library_id)
        async with lock:
            # 判过以后别的碟可能动过 (并发调大、换 worker 时)
            if (found := await self._restore_blocker(job)) is not None:
                raise _wait_for(*found)
            for item in others:
                target = Path(os.path.normpath(folder / item.name))
                await self._replacer.board.write(media.id or 0, partial(_put, item, target, root), patience=_PATIENCE_S)
            await self._remove_new(job, media, root)
            await self._drop_saved(turn, videos=False)
            await self._repo.change_transcode_turn(
                _id(job),
                frm=RESTORABLE,
                stage=None,
                back=False,
                files=[],
                folder="",
                task_id=None,
                written=[],
                owed=False,
                copied_at=None,
                stale=[],
            )
        if turn.folder:
            await within(partial(_prune, Path(turn.folder)), path=self._replaced)


async def _drop_stale(files: list[SavedFile], stale: list[tuple[str, int]]) -> set[str]:
    """尽力删不再有记录指着的旧件 (不用留的副本), 删不掉只记日志. 返回删掉了或已经不在的路径."""
    kept = {item.path for item in files}
    gone: set[str] = set()
    for path, size in stale:
        if path in kept:
            continue
        try:
            if await within(partial(_unlink_stale, Path(path), size), path=Path(path)):
                gone.add(path)
        except OSError, Stalled:
            logger.warning("superseded copy not removed", path=path, exc_info=True)
    return gone


def _who(job: TranscodeJob, film: MediaFile) -> str:
    """挡着的那一碟: 有碟号写「第 N 碟」, 都带文件名."""
    name = Path(film.path).name
    return f"第 {job.cd} 碟 {name}" if job.cd else name


def _wait_for(job: TranscodeJob, film: MediaFile) -> NotYet:
    """要先换回 ``film`` 那一碟. 任务里先做别的, 回头再试."""
    who = _who(job, film)
    return NotYet(
        f"同一部片后换的 {who} 还没换回: 先换回它再换回这一件 (反过来共用的旧图片、NFO 会被它盖掉); "
        "几碟一起选中点「换回」会按先后自动换",
        blocker=who,
    )


async def library_files(
    repo: Repository,
    media: MediaFile,
    library: Library,
    safe_dirs: list[Path] | None,
    *,
    companion_targets: CompanionLocator,
) -> _Listed:
    """片库里这部片的影片与附属文件."""
    video = Path(media.path)
    folder, root = video.parent, Path(library.root_for(media.path))
    registered = await repo.list_media_files_under(media.library_id, str(folder))
    videos = {Path(item.path) for item in registered} | {video}
    shared = folder == root or any(
        item.metadata_id is None or item.metadata_id != media.metadata_id for item in registered if item.id != media.id
    )
    targets: list[Path] = [video.with_name(video.stem + _MEDIAINFO)]
    metadata = await repo.get_metadata(media.metadata_id) if media.metadata_id is not None else None
    if metadata is not None and normalize_link_template(library.link_template) is None:
        paths = (await companion_targets(repo, media, metadata, library, safe_dirs)).paths
        targets += [paths.thumb, paths.poster, paths.fanart, paths.nfo, paths.trailer, paths.extrafanart_dir]
    return await within(partial(_listing, video, videos, targets, shared=shared), path=video)


def _listing(video: Path, videos: set[Path], targets: list[Path], *, shared: bool) -> list[tuple[str, Path, int, int]]:
    """(同步) ``video`` 所在文件夹里归它的文件, 加上会写到别处的现有文件 (``targets``).

    ``shared``: 文件夹里还有别的片, 只取名字以本片视频名开头 (按最长的视频名归属) 的.
    """
    folder = video.parent
    stems = sorted({path.stem.casefold() for path in videos}, key=len, reverse=True)
    mine = video.stem.casefold()

    def owned(name: str) -> bool:
        name = name.casefold()
        owner = next(
            (s for s in stems if name.startswith(s) and (len(name) == len(s) or name[len(s)] in _SEPARATORS)),
            None,
        )
        return owner == mine if shared else owner in (None, mine)

    def walk(top: Path) -> list[Path]:
        found: list[Path] = []
        with os.scandir(top) as entries:
            for entry in entries:
                path = Path(entry.path)
                if entry.is_symlink() or is_in_reserved_dir(
                    path.relative_to(folder) if path.is_relative_to(folder) else path
                ):
                    continue
                if entry.is_dir():
                    found += walk(path)
                else:
                    found.append(path)
        return found

    chosen = {video}
    for path in walk(folder):
        if owned(path.relative_to(folder).parts[0]):
            chosen.add(path)
    for target in targets:
        if target.is_dir():
            chosen.update(walk(target))
        elif target.is_file():
            chosen.add(target)
    listed: list[tuple[str, Path, int, int]] = []
    for path in chosen:
        if path != video and (path in videos or _leftover(path)):
            continue
        stat = path.stat()
        listed.append((os.path.relpath(path, folder).replace(os.sep, "/"), path, stat.st_size, stat.st_mtime_ns))
    return sorted(listed)


def _leftover(path: Path) -> bool:
    return is_work_file(path) or path.name.casefold().endswith(_SIDE_SUFFIXES)


def _stamps(listed: list[tuple[str, Path, int, int]]) -> list[tuple[str, int, int]]:
    return sorted((name, size, mtime) for name, _, size, mtime in listed)


def _all_there(files: list[SavedFile]) -> bool:
    return all(_size(Path(item.path)) == item.size for item in files)


def _remove_as_written(
    target: Path, size: int, mtime_ns: int, root: Path, _stop: threading.Event, _step: Callable[[], None]
) -> None:
    """(同步) 还是写完时那个样子的移进回收目录."""
    if _there(target, root):
        stat = target.stat()
        if (stat.st_size, stat.st_mtime_ns) == (size, mtime_ns):
            fsops.remove(target, library_root=root)


def _put(item: SavedFile, target: Path, root: Path, _stop: threading.Event, step: Callable[[], None]) -> None:
    """(同步) 把存下的一个文件放回 ``target``."""
    if _size(target) == item.size and sha1_now(target) == item.sha1:
        return
    local = Path(item.path)
    if _size(local) != item.size or sha1_now(local) != item.sha1:
        raise CannotReplace(f"存下的旧文件不在了或变过: {local}")
    if _there(target, root):
        fsops.remove(target, library_root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    fsops.part_path(target).unlink(missing_ok=True)
    fsops.create(target, lambda: fsops.staged_copy(local, target, on_chunk=step), library_root=root)
    if sha1_now(target) != item.sha1:
        raise CannotReplace(f"放回片库以后再读一遍, 内容不一样: {target}")


def sha1_now(path: Path) -> str:
    """(同步) 大写 SHA-1."""
    return sha1_of(path, threading.Event()).upper()


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def _still(path: Path, size: int, root: Path) -> bool:
    """(同步) 片库里还有这个大小的文件. 读不到盘时抛 ``OSError``."""
    return _there(path, root) and _size(path) == size


def _unlink_sized(path: Path, size: int) -> None:
    """(同步) 大小和记下的一样才删."""
    if _size(path) == size:
        path.unlink()


def _unlink_stale(path: Path, size: int) -> bool:
    """(同步) 同 ``_unlink_sized``; 返回现在是不是已经不在了."""
    _unlink_sized(path, size)
    try:
        path.stat()
    except FileNotFoundError:
        return True
    return False


def _prune(top: Path, *, above: int = 0) -> None:
    """(同步) 删掉 ``top`` 里空了的文件夹和它自己, 再往上 ``above`` 层; 不空的留着."""
    if top.is_dir():
        for folder, _, _ in sorted(os.walk(top), key=lambda item: len(item[0]), reverse=True):
            try:
                Path(folder).rmdir()
            except OSError:
                continue
    for parent in list(top.parents)[:above]:
        try:
            parent.rmdir()
        except OSError:
            return


async def clear_local(repo: Repository, job: TranscodeJob, hot: HotSettings) -> None:
    """新旧两份都在 115 上核对过 (``CONFIRMED``): 删掉本机的原视频、转好的与旧的. 不动片库.

    只删记下的、大小和记下的一样的; 不认识的留着, 文件夹不空就留. 做不了时原因记在 ``turn.problem``.
    """
    turn = turn_of(job)
    if get_journal().active or turn.back or turn.stage not in (TurnStage.CONFIRMED, TurnStage.CLEARING):
        return  # 测试模式下不删: 撤回时找不回来
    media = await repo.get_media_file(job.media_file_id) if job.media_file_id is not None else None

    async def stop(reason: str) -> None:
        await repo.change_transcode_turn(_id(job), frm=(turn.stage,), problem=reason)

    if media is None:
        await stop("片库里已经没有这个文件, 本机的都留着")
        return
    video = Path(media.path)
    try:
        if await within(partial(_size, video), path=video) != job.output_size:
            await stop(f"片库里的新文件不在了或大小不对, 本机的都留着: {video}")
            return
        if turn.stage == TurnStage.CONFIRMED:
            sha1 = await progressing(partial(sha1_of, video), patience=_PATIENCE_S, path=video)
            if job.output_sha1 is None or sha1.upper() != job.output_sha1.upper():
                await stop(f"片库里的新文件内容和转好的不一样, 本机的都留着: {video}")
                return
            # 上面要算一两分钟, 期间用户点了「换回」(换了 ``task_id``) 就不删, 下一轮再看
            if (
                await repo.change_transcode_turn(
                    _id(job),
                    frm=(TurnStage.CONFIRMED,),
                    only_back=False,
                    only_task=(turn.task_id,),
                    stage=TurnStage.CLEARING,
                )
                is None
            ):
                return
        await _delete_local(repo, job, hot)
    except (Stalled, OSError) as exc:
        current = await repo.transcode_job(_id(job))
        if current is not None:
            await repo.change_transcode_turn(_id(job), frm=(turn_of(current).stage,), problem=f"删本机的时出错: {exc}")
        return
    plan = plan_of(job).model_copy(update={"kept": None, "extras": [], "extra_sizes": {}})
    await repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"), output=None)
    await repo.change_transcode_turn(_id(job), frm=(TurnStage.CLEARING,), stage=TurnStage.CLEARED)
    logger.info("local files of a replaced film removed", job=job.id)


async def _delete_local(repo: Repository, job: TranscodeJob, hot: HotSettings) -> None:
    turn = turn_of(job) or Turn()
    plan = plan_of(job)
    for item in turn.files:
        await within(partial(_unlink_sized, Path(item.path), item.size), path=Path(item.path))
    await _drop_stale(turn.files, turn.stale)
    if turn.folder:
        folder = Path(turn.folder)
        above = 1 if plan.folder else 0
        await within(partial(_prune, folder, above=above), path=folder.parent)
    converted = [(Path(path), plan.extra_sizes.get(path)) for path in plan.extras]
    if job.output is not None and job.output_size is not None:
        converted.append((Path(job.output), job.output_size))
    for path, size in converted:
        if size is not None:
            await within(partial(_unlink_sized, path, size), path=path)
    if job.output is not None:
        output = Path(job.output).parent
        await within(partial(_prune, output, above=1 if plan.folder else 0), path=output.parent)
    await _delete_original(repo, job, hot)


async def _delete_original(repo: Repository, job: TranscodeJob, hot: HotSettings) -> None:
    """原视频只在为转码取回的文件夹下面才删. 同一次取回的字幕等, 那次取回的影片都删完、
    文件都没有别的件在用、且那条取回记录在 115 上核对过才删.
    """
    root = hot.transcode.source_folder
    source = Path(job.source)
    if not root or not source.is_relative_to(root) or job.source_size is None:
        return
    if await _in_use(repo, job.source, besides=_id(job)):
        return
    await within(partial(_unlink_sized, source, job.source_size), path=source)
    fetched = await repo.cloud115_done_jobs(job.match_key, Cloud115JobKind.FETCH) if job.match_key else []
    extensions = {item.lower() for item in hot.cloud115.video_extensions}
    checked = set(turn_of(job).verified)
    for record in fetched:
        files = [(Path(item.local_path), item.size) for item in fetch_plan(record).files if item.local_path]
        if record.id not in checked or source not in [path for path, _ in files]:
            continue
        videos = [path for path, _ in files if path.suffix.lower() in extensions]
        if await within(partial(_any_left, videos), path=source):
            continue
        busy = [await _in_use(repo, str(path), besides=_id(job)) for path, _ in files]
        if any(busy):
            continue
        for path, size in files:
            await within(partial(_unlink_sized, path, size), path=path)
    levels = len(source.parent.relative_to(root).parts)
    await within(partial(_prune, source.parent, above=max(levels - 1, 0)), path=source.parent.parent)


async def _in_use(repo: Repository, path: str, *, besides: int) -> bool:
    """别的件没转完或替换没走完, 还要用这个文件."""
    return any(
        other.status not in (TranscodeStatus.DONE, TranscodeStatus.CANCELED)
        or turn_of(other).stage not in (None, TurnStage.CLEARED)
        for other in await repo.transcodes_using(path, besides=besides)
    )


def _any_left(paths: list[Path]) -> bool:
    return any(path.exists() for path in paths)
