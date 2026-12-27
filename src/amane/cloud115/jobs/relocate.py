"""取回影片的文件夹换了位置: 把原来放着、还没入库的搬到新文件夹. 一部片一件, 中断后接着搬.

已经入库的不搬: 它们的位置归片库管, 搬走会让片库以为文件丢了.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from ...db.cloud115_models import Cloud115JobKind, Cloud115JobProblem
from ...db.transcode_models import TranscodeStatus
from ...media.packs import in_thread
from ..versions import Versions
from .copies import chosen_copies
from .fetch import fetch_root, source_root
from .local import Placed, check_room, film_folder, place
from .records import JobWaits, ensure_free, plan_of

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ...db.cloud115_models import Cloud115Job
    from ...db.repository import Repository
    from ..classify import Classifier
    from .records import JobContext, JobFile

_TRANSCODING_AGAIN_MIN = 5


@dataclass(frozen=True, slots=True)
class LeftBehind:
    """一次取回放在别处、还没入库的文件."""

    job: Cloud115Job
    files: list[JobFile]

    @property
    def size(self) -> int:
        return sum(item.size for item in self.files)


async def left_behind(repo: Repository, folder: str, apart: str = "") -> list[LeftBehind]:
    """取回过的影片里, 还在本机、没入库、又不在 ``folder`` 下面的. ``apart`` (为转码取回的文件夹) 下面的不算."""
    if not folder:
        return []
    found: list[LeftBehind] = []
    for job in await repo.cloud115_jobs_of(Cloud115JobKind.FETCH):
        files = await _still_there(repo, job, Path(folder), apart)
        if files:
            found.append(LeftBehind(job, files))
    return found


async def _still_there(repo: Repository, job: Cloud115Job, root: Path, apart: str = "") -> list[JobFile]:
    roots = [root, *([Path(apart)] if apart else [])]
    outside = [
        item
        for item in plan_of(job).files
        if item.local_path and not any(Path(item.local_path).is_relative_to(kept) for kept in roots)
    ]

    def present() -> list[JobFile]:
        return [item for item in outside if Path(item.local_path or "").is_file()]

    files = await asyncio.to_thread(present) if outside else []
    imported = [await repo.get_media_file_by_path(item.local_path or "") is not None for item in files]
    # 视频入了库, 旁边的字幕和图片也归片库管了
    return [] if any(imported) else files


async def relocate(job: Cloud115Job, ctx: JobContext) -> None:
    """这部片取回过几次就搬几次的; 上次搬到一半断了的接着搬."""
    assert job.id is not None
    await ensure_free(ctx.repo, job.number)
    if plan_of(job).transcode:
        await _move_originals(job, ctx)
        return
    root = await fetch_root(ctx)
    folder = film_folder(root, job.number, job.variant)
    fetches = await ctx.repo.cloud115_done_jobs(job.match_key, Cloud115JobKind.FETCH)
    moved: list[JobFile] = []
    for fetched in fetches:
        if fetched.id is None or fetched.variant != job.variant:
            continue
        files = await _still_there(ctx.repo, fetched, root, ctx.hot.transcode.source_folder)
        if files:
            await _move_all(files, folder, folder.parent, ctx)
        plan = plan_of(fetched)
        now = await asyncio.to_thread(_located, plan.files, folder)
        if now != plan.files:
            moved += [item for item, before in zip(now, plan.files, strict=True) if item != before]
            plan.files = now
            await ctx.repo.cloud115_change_job(fetched.id, plan=plan.model_dump(mode="json"))
    mine = plan_of(job).model_copy(update={"files": moved})
    await ctx.repo.cloud115_change_job(job.id, plan=mine.model_dump(mode="json"), size=sum(item.size for item in moved))


async def _move_originals(job: Cloud115Job, ctx: JobContext) -> None:
    """点名的几次取回搬到 ``<为转码取回的文件夹>/<来源>/<番号>``, 指着旧位置的转码跟着改. 中断后接着搬."""
    assert job.id is not None
    root = await source_root(ctx)
    wanted = set(plan_of(job).fetches)
    moved: list[JobFile] = []
    for fetched in await ctx.repo.cloud115_done_jobs(job.match_key, Cloud115JobKind.FETCH):
        if fetched.id not in wanted:
            continue
        plan = plan_of(fetched)
        for item in plan.files:
            using = await ctx.repo.transcodes_using(item.local_path or "", besides=0)
            if any(row.status == TranscodeStatus.WORKING for row in using):
                raise JobWaits(Cloud115JobProblem.BUSY, "这部片正在转码, 转完再搬", minutes=_TRANSCODING_AGAIN_MIN)
        place_name = await _source_of(fetched, ctx)
        folder = film_folder(root, fetched.number, fetched.variant, place_name)
        files = await _still_there(ctx.repo, fetched, folder)
        if files:
            await _move_all(files, folder, root, ctx)
        now = await asyncio.to_thread(_located, plan.files, folder)
        if now == plan.files:
            continue
        for item, before in zip(now, plan.files, strict=True):
            if item != before:
                moved.append(item)
                await ctx.repo.move_transcode_source(before.local_path or "", item.local_path or "")
        plan.files, plan.folder = now, place_name
        await ctx.repo.cloud115_change_job(fetched.id, plan=plan.model_dump(mode="json"))
    mine = plan_of(job).model_copy(update={"files": moved})
    await ctx.repo.cloud115_change_job(job.id, plan=mine.model_dump(mode="json"), size=sum(item.size for item in moved))


async def _source_of(fetched: Cloud115Job, ctx: JobContext) -> str:
    """这次取回的来源文件夹名: 按索引查, 查不到用取回时记下的."""
    plan = plan_of(fetched)
    copies = await chosen_copies(ctx.repo, ctx.hot.cloud115, fetched.match_key, plan.copies)
    if copies and copies[0].origin:
        return Versions.from_config(ctx.hot.cloud115).source_folder(copies[0].origin, fetched.number)
    return plan.folder


async def _move_all(files: Sequence[JobFile], folder: Path, room: Path, ctx: JobContext) -> None:
    source = Path(files[0].local_path or "").parent
    await asyncio.to_thread(check_room, room, source, sum(item.size for item in files))
    moves = [_move(item, ctx.classifier, folder) for item in files]
    cancel = threading.Event()
    async with ctx.disk:
        await in_thread(cancel, place, [move for move, _ in moves], [target for _, target in moves], cancel=cancel)
        await asyncio.to_thread(_clear, [move.source for move, _ in moves], folder.name)


def _clear(sources: Sequence[Path], film: str) -> None:
    """``place`` 做完时新位置都有内容相同的一份了: 删掉上次断在复制之后、没来得及删的原文件, 和腾空的番号文件夹."""
    for source in sources:
        source.unlink(missing_ok=True)
    emptied = {parent for source in sources for parent in list(source.parents)[: len(_inside(source, film))]}
    for folder in sorted(emptied, key=lambda path: len(path.parts), reverse=True):  # 里层的先删
        with suppress(OSError):  # 不空的留着
            folder.rmdir()


def _move(item: JobFile, classifier: Classifier, folder: Path) -> tuple[Placed, Path]:
    source = Path(item.local_path or "")
    inside = _inside(source, folder.name)
    category = classifier.classify(source.name, item.size, is_dir=False)
    placed = Placed(source, PurePosixPath(*inside), category, item.size, item.sha1 or "")
    return placed, folder.joinpath(*inside)


def _located(files: Sequence[JobFile], folder: Path) -> list[JobFile]:
    """搬过去的改记新位置; 上次搬到一半断了的也在这里补上."""

    def now(item: JobFile) -> JobFile:
        source = Path(item.local_path or "")
        target = folder.joinpath(*_inside(source, folder.name))
        moved = not source.is_file() and target.is_file() and target.stat().st_size == item.size
        return item.model_copy(update={"local_path": str(target)}) if moved else item

    return [now(item) for item in files]


def _inside(path: Path, film: str) -> tuple[str, ...]:
    """``path`` 在番号文件夹 ``film`` 里的位置."""
    parts = path.parts
    names = [part.casefold() for part in parts]
    if film.casefold() not in names[:-1]:
        return (path.name,)
    at = len(names) - 1 - names[::-1].index(film.casefold())
    return parts[at + 1 :]
