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
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import structlog

from ..cloud115.jobs.local import film_folder
from ..cloud115.jobs.records import plan_of as fetch_plan
from ..concurrency.detached import Stalled, progressing, within
from ..db.cloud115_models import Cloud115JobKind
from ..db.transcode_models import SavedFile, TranscodeStatus, Turn, TurnStage
from ..library import MEDIA_EXTENSIONS, fsops
from ..library.journal import get_journal
from ..library.pack_io import sha1_of
from ..library.rules import is_in_reserved_dir, is_work_file
from ..organize.path_templates import normalize_link_template, resolve_companion_paths
from ..parsing import parse_file_info
from .records import ensure_free, plan_of, turn_of
from .replace import CannotReplace, Replacer, _busy, _id, _there, _write, replaceable

if TYPE_CHECKING:
    from ..config import HotSettings
    from ..db.models import Library, MediaFile
    from ..db.repository import Repository
    from ..db.transcode_models import ReplaceRule, TranscodeJob
    from ..handlers._common import LibraryTaskLocks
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


def files_digest(files: list[SavedFile]) -> str:
    """刮削内容 (视频以外) 的摘要: 一样就不用重传."""
    items = sorted((item.name, item.size, item.sha1) for item in files if not item.video)
    return hashlib.sha1(repr(items).encode(), usedforsecurity=False).hexdigest() if items else ""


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
        self._store = resource_store
        self._web = web_client
        self._safe_dirs = safe_dirs
        self._watermarks = watermark_dir

    async def replace(self, job: TranscodeJob) -> tuple[str, str]:
        """往下做到要等传输或做完为止. 返回 (停在哪: ``saved`` 等传 / ``replaced``, 附带说明).

        做不下去抛 ``CannotReplace``, 影片暂停处理时抛 ``TranscodeWaits``; 原因记在 ``turn.problem``.
        """
        if turn_of(job).back:
            raise CannotReplace("正在换回, 要先做完")
        try:
            return await self._forward(job)
        except (CannotReplace, Stalled, OSError, RuntimeError) as exc:
            await self._trouble(job, exc)
            raise CannotReplace(str(exc)) from exc

    async def _trouble(self, job: TranscodeJob, exc: Exception) -> None:
        current = await self._repo.transcode_job(_id(job))
        if current is not None and turn_of(current).stage is not None:
            await self._repo.change_transcode_turn(_id(job), frm=None, problem=str(exc) or type(exc).__name__)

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
        await ensure_free(self._repo, job.number, [media.path])
        if upload and not job.match_key:
            raise CannotReplace("认不出番号, 传不到 115; 关掉「传到 115」再换")
        await self._repo.change_transcode_turn(_id(job), frm=(None,), stage=TurnStage.SAVING, back=False)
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

    async def _save_old(self, job: TranscodeJob) -> TranscodeJob:
        media, library = await self._film(job)
        await ensure_free(self._repo, job.number, [media.path])
        film = media.id or 0
        if _busy(film):
            raise CannotReplace("这部片上一次的读写还没停下 (盘没有响应), 稍后再试")
        folder = await self._folder(job, media)
        job = await self._reload(job)
        listed = await library_files(self._repo, media, library, self._safe_dirs)
        kept = {item.name: item for item in turn_of(job).files}
        files: list[SavedFile] = []
        for name, source, size, mtime_ns in listed:
            local = folder.joinpath(*(_OUTSIDE if part == ".." else part for part in name.split("/")))
            saved = kept.get(name)
            if (
                saved is None
                or (saved.size, saved.mtime_ns) != (size, mtime_ns)
                or await within(partial(_size, local), path=local) != size
            ):
                sha1 = await self._copy(film, source, local)
                saved = SavedFile(
                    name=name,
                    path=str(local),
                    size=size,
                    sha1=sha1,
                    mtime_ns=mtime_ns,
                    video=source == Path(media.path),
                )
                kept[name] = saved
                await self._repo.change_transcode_turn(_id(job), frm=(TurnStage.SAVING,), files=list(kept.values()))
            files.append(saved)
        if _stamps(await library_files(self._repo, media, library, self._safe_dirs)) != _stamps(listed):
            return job  # 存的工夫又变了, 再来一遍
        names = {item.name for item in files}
        for item in kept.values():
            if item.name not in names:  # 片库里已经没有的, 存的这份也不要了
                await within(partial(_unlink_sized, Path(item.path), item.size), path=Path(item.path))
        video = next((item for item in files if item.video), None)
        if video is None:
            raise CannotReplace(f"片库里的影片不见了: {media.path}")
        plan = plan_of(job).model_copy(update={"kept": video.path})
        await self._repo.change_transcode_job(_id(job), plan=plan.model_dump(mode="json"))
        old = turn_of(job).old
        same = old is not None and old.content == video.sha1 and old.digest == files_digest(files)
        stage = TurnStage.ARCHIVED if same and self._hot.transcode.upload_replaced else TurnStage.SAVED
        await self._repo.change_transcode_turn(_id(job), frm=(TurnStage.SAVING,), stage=stage, files=files)
        return await self._reload(job)

    async def _copy(self, film: int, source: Path, local: Path) -> str:
        """复制到本机并重读核对, 返回 SHA-1."""
        digest = hashlib.sha1(usedforsecurity=False)

        def copy(_stop: threading.Event, step: Callable[[], None]) -> None:
            local.parent.mkdir(parents=True, exist_ok=True)
            local.unlink(missing_ok=True)  # 上次复制到一半或过时的
            fsops.part_path(local).unlink(missing_ok=True)
            fsops.staged_copy(source, local, on_chunk=step, digest=digest)

        await _write(film, copy, patience=_PATIENCE_S)
        wanted = digest.hexdigest().upper()
        if (await _write(film, partial(sha1_of, local), patience=_PATIENCE_S)).upper() != wanted:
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
            listed = await library_files(self._repo, media, library, self._safe_dirs)
            intact = await within(partial(_all_there, turn.files), path=self._replaced)
            if not intact or _stamps(listed) != sorted((f.name, f.size, f.mtime_ns) for f in turn.files):
                await self._repo.change_transcode_turn(_id(job), frm=(turn.stage,), stage=TurnStage.SAVING)
                logger.info("library files changed after saving, saving again", job=job.id, video=video.name)
                return await self._reload(job), "存好以后片库里的文件变过, 重新存了一遍"
        await self._replacer.replace(job)
        await self._repo.change_transcode_turn(
            _id(job), frm=(TurnStage.SAVED, TurnStage.ARCHIVED), stage=TurnStage.SWAPPED
        )
        return await self._reload(job), ""

    async def _write_new(self, job: TranscodeJob) -> str:
        """在影片现在的位置写新刮削内容. 返回没写的原因."""
        from ..handlers.file import write_companions  # 处理器依赖本模块

        media, library = await self._film(job)
        await ensure_free(self._repo, job.number, [media.path])
        if self._store is None:
            raise CannotReplace("没有图片缓存, 写不了刮削内容")
        lock = await self._locks.get(library.id or 0)
        async with lock:
            skipped = await write_companions(
                self._repo,
                media.id or 0,
                self._hot,
                self._store,
                web_client=self._web,
                safe_dirs=self._safe_dirs,
                watermark_dir=self._watermarks,
            )
        await self._repo.change_transcode_turn(
            _id(job), frm=(TurnStage.SWAPPED,), only_back=False, stage=TurnStage.WRITTEN
        )
        return skipped or ""

    async def restore(self, job: TranscodeJob) -> None:
        """换回: 旧影片与旧刮削内容放回片库, 这一件回到「可以换」."""
        if not turn_of(job).back and (
            await self._repo.change_transcode_turn(_id(job), frm=RESTORABLE, back=True, problem="") is None
        ):
            raise CannotReplace("现在不能换回")
        try:
            job = await self._reload(job)
            if job.replaced_at is not None or plan_of(job).swap is not None:
                await self._replacer.restore(job)
                job = await self._reload(job)
            await self._put_back(job)
        except (CannotReplace, Stalled, OSError, RuntimeError) as exc:
            await self._trouble(job, exc)
            raise CannotReplace(str(exc)) from exc

    async def _put_back(self, job: TranscodeJob) -> None:
        """视频以外的放回去: 内容不一样才换, 换掉的进回收目录. 放好以后删本机存的."""
        media, library = await self._film(job)
        await ensure_free(self._repo, job.number, [media.path])
        turn = turn_of(job)
        folder, root = Path(media.path).parent, Path(library.root_for(media.path))
        others = [item for item in turn.files if not item.video]
        lock = await self._locks.get(media.library_id)
        async with lock:
            for item in others:
                target = Path(os.path.normpath(folder / item.name))
                await _write(media.id or 0, partial(_put, item, target, root), patience=_PATIENCE_S)
        for item in others:
            await within(partial(_unlink_sized, Path(item.path), item.size), path=Path(item.path))
        if turn.folder:
            await within(partial(_prune, Path(turn.folder)), path=self._replaced)
        await self._repo.change_transcode_turn(
            _id(job), frm=RESTORABLE, stage=None, back=False, files=[], folder="", task_id=None
        )


async def library_files(
    repo: Repository, media: MediaFile, library: Library, safe_dirs: list[Path] | None
) -> list[tuple[str, Path, int, int]]:
    """片库里这部片的影片与附属文件: (相对影片文件夹的名字, 位置, 大小, 修改时间)."""
    video = Path(media.path)
    folder, root = video.parent, Path(library.root_for(media.path))
    registered = await repo.list_media_files_under(media.library_id, str(folder))
    videos = {Path(item.path) for item in registered} | {video}
    shared = folder == root or any(
        item.metadata_id is None or item.metadata_id != media.metadata_id for item in registered if item.id != media.id
    )
    targets: list[Path] = [video.with_name(f"{video.stem}-mediainfo.xml")]
    metadata = await repo.get_metadata(media.metadata_id) if media.metadata_id is not None else None
    if metadata is not None and normalize_link_template(library.link_template) is None:
        paths = resolve_companion_paths(
            library,
            metadata,
            video,
            file_info=parse_file_info(media.path, has_subtitle=media.has_subtitle),
            safe_dirs=safe_dirs,
            actor_genders=await repo.get_film_actor_genders(metadata),
        )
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
        return owner == mine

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
        if not shared or owned(path.relative_to(folder).parts[0]):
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


def _unlink_sized(path: Path, size: int) -> None:
    """(同步) 大小和记下的一样才删."""
    if _size(path) == size:
        path.unlink()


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
    await ensure_free(repo, job.number, [job.source])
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
            if (
                await repo.change_transcode_turn(
                    _id(job), frm=(TurnStage.CONFIRMED,), only_back=False, stage=TurnStage.CLEARING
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
    """原视频只在为转码取回的文件夹下面才删, 同一次取回的字幕等等那次的影片都删完才删."""
    root = hot.transcode.source_folder
    source = Path(job.source)
    if not root or not source.is_relative_to(root) or job.source_size is None:
        return
    others = await repo.transcodes_using(job.source, besides=_id(job))
    if any(
        other.status not in (TranscodeStatus.DONE, TranscodeStatus.CANCELED)
        or turn_of(other).stage not in (None, TurnStage.CLEARED)
        for other in others
    ):
        return
    await within(partial(_unlink_sized, source, job.source_size), path=source)
    fetched = await repo.cloud115_done_jobs(job.match_key, Cloud115JobKind.FETCH) if job.match_key else []
    for record in fetched:
        files = [(Path(item.local_path), item.size) for item in fetch_plan(record).files if item.local_path]
        if source not in [path for path, _ in files]:
            continue
        videos = [path for path, _ in files if path.suffix.casefold() in MEDIA_EXTENSIONS]
        if await within(partial(_any_left, videos), path=source):
            continue
        for path, size in files:
            await within(partial(_unlink_sized, path, size), path=path)
    levels = len(source.parent.relative_to(root).parts)
    await within(partial(_prune, source.parent, above=max(levels - 1, 0)), path=source.parent.parent)


def _any_left(paths: list[Path]) -> bool:
    return any(path.exists() for path in paths)
