"""云下载的文件夹换了位置: 在 115 上把已经下好的搬过去, 不经过本机. 一部片一件, 中断后接着搬.

115 移动时目标里有同名的会直接覆盖 (找不回): 移动前都核对没有同名的.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ...db.cloud115_models import (
    Cloud115JobKind,
    Cloud115JobProblem,
    Cloud115Op,
    Cloud115OpKind,
    Cloud115OpReason,
)
from ..api import ROOT_ID, Entry
from ..apply import Applier
from ..guard import Allowance, allow, read_only
from ..scan import child_path, list_all
from .cloud import cloud_folder, film_path
from .records import JobTrouble, JobWaits, batch_of, ensure_free, plan_of

if TYPE_CHECKING:
    from ...db.cloud115_models import Cloud115Job
    from ...db.repository import Repository
    from .records import CloudFile, JobContext

_DOWNLOADING_AGAIN_MIN = 10


@dataclass(frozen=True, slots=True)
class CloudLeftBehind:
    """云下载好的一部片, 存在现在的文件夹外面."""

    job: Cloud115Job
    files: list[CloudFile]

    @property
    def size(self) -> int:
        return sum(item.size for item in self.files)


async def cloud_left_behind(repo: Repository, root: str) -> list[CloudLeftBehind]:
    """云下载好的影片里, 不在 ``root`` 下面的."""
    found: list[CloudLeftBehind] = []
    for job in await repo.cloud115_jobs_of(Cloud115JobKind.CLOUD):
        files = [item for item in plan_of(job).cloud_files if not item.path.startswith(f"{root}/")]
        if files:
            found.append(CloudLeftBehind(job, files))
    return found


async def cloud_move(job: Cloud115Job, ctx: JobContext) -> None:
    """这部片云下载过几次就搬几次的. 在 115 上已经删掉的不再记."""
    assert job.id is not None
    if any(item.kind == Cloud115JobKind.CLOUD for item in await _live(ctx, job.match_key)):
        raise JobWaits(Cloud115JobProblem.BUSY, "这部片正在云下载", minutes=_DOWNLOADING_AGAIN_MIN)
    root = ctx.hot.cloud115.cloud_folder
    size = 0
    for left in await cloud_left_behind(ctx.repo, root):
        if (left.job.match_key, left.job.variant) != (job.match_key, job.variant):
            continue
        assert left.job.id is not None
        await ensure_free(ctx.repo, job.number, [item.path for item in left.files])
        plan = plan_of(left.job)
        if plan.cloud is None or not plan.cloud.folder:
            continue
        old = plan.cloud.folder
        new = film_path(root, job)
        async with ctx.connection.remote:
            await _journal(ctx, batch_of(job.id)).reconcile(batch_of(job.id))  # 上次停在半路的先落定
            with allow(Allowance(trees=(old,))):  # 旧的云下载文件夹是本软件自己下的
                there = await _move_folder(ctx, batch_of(job.id), old, new)
        plan.cloud_files = [
            item.model_copy(update={"path": f"{new}{item.path.removeprefix(old)}"})
            for item in plan.cloud_files
            if there
        ]
        plan.cloud.folder = new
        await ctx.repo.cloud115_change_job(left.job.id, plan=plan.model_dump(mode="json"))
        size += sum(item.size for item in plan.cloud_files)
    await ctx.repo.cloud115_change_job(job.id, size=size)


async def _live(ctx: JobContext, match_key: str) -> list[Cloud115Job]:
    return (await ctx.repo.cloud115_live_jobs([match_key])).get(match_key, [])


async def _move_folder(ctx: JobContext, batch: int, old: str, new: str) -> bool:
    """``old`` 搬成 ``new``; 已有 ``new`` 时把里面的逐个搬过去. 两处都没有时返回假."""
    source = await _find(ctx, old)
    if source is None:  # 用户删了, 或上次搬完没来得及记
        return await _find(ctx, new) is not None
    parent = PurePosixPath(new).parent
    parent_id = await cloud_folder(ctx, str(parent))
    same = next((item for item in await _list(ctx, parent_id) if _alike(item, PurePosixPath(new).name)), None)
    if same is None:
        await _move(ctx, batch, source, old, parent_id, new)
        return True
    if not same.is_dir:
        raise JobTrouble(Cloud115JobProblem.TARGET_TAKEN, f"115 上已有同名文件: {new}")
    present = await _list(ctx, same.id)
    children = await _list(ctx, source.id)
    taken = [item.name for item in children if any(_alike(other, item.name) for other in present)]
    if taken:
        raise JobTrouble(Cloud115JobProblem.TARGET_TAKEN, f"{new} 里已有同名的: {', '.join(taken[:3])}")
    for item in children:
        await _move(ctx, batch, item, child_path(old, item.name), same.id, child_path(new, item.name))
    if not await _list(ctx, source.id):
        record = _op(batch, Cloud115OpKind.DELETE, source, old)
        await _journal(ctx, batch).journaled(record, lambda: ctx.connection.api.delete(source.id), _nothing)
    return True


async def _find(ctx: JobContext, path: str) -> Entry | None:
    found = Entry(id=ROOT_ID, parent_id=ROOT_ID, name="", is_dir=True)
    for name in PurePosixPath(path).parts[1:]:
        inside = await _list(ctx, found.id)
        entry = next((item for item in inside if item.is_dir and item.name == name), None)
        if entry is None:
            return None
        found = entry
    return found


async def _list(ctx: JobContext, folder_id: str) -> list[Entry]:
    return await list_all(ctx.connection.api, folder_id, ctx.hot.cloud115.page_size)


def _alike(entry: Entry, name: str) -> bool:
    return entry.name.casefold() == name.casefold()


async def _move(ctx: JobContext, batch: int, entry: Entry, path: str, to_id: str, to_path: str) -> None:
    record = _op(batch, Cloud115OpKind.MOVE, entry, path, to_id, to_path)
    await _journal(ctx, batch).journaled(record, lambda: ctx.connection.api.move(entry.id, to_id), _nothing)


async def _nothing(_: None) -> None:
    return None


def _journal(ctx: JobContext, batch: int) -> Applier:
    """记账与核实借 ``Applier`` 的."""
    return Applier(
        ctx.connection.api,
        ctx.repo,
        ctx.classifier,
        batch=batch,
        scan_id=ctx.scan_id,
        scope=ctx.scope,
        step_limit=None,
        page_size=ctx.hot.cloud115.page_size,
        read_only=partial(read_only, ctx.hot.cloud115),
    )


def _op(
    batch: int,
    kind: Cloud115OpKind,
    entry: Entry,
    path: str,
    to_id: str | None = None,
    to_path: str | None = None,
) -> Cloud115Op:
    return Cloud115Op(
        batch=batch,
        kind=kind,
        reason=Cloud115OpReason.CLOUD_MOVE if kind is Cloud115OpKind.MOVE else Cloud115OpReason.EMPTY_DIR,
        file_id=entry.id,
        name_before=entry.name,
        name_after=entry.name if to_path is not None else None,
        parent_before=entry.parent_id,
        parent_after=to_id,
        path_before=path,
        path_after=to_path,
        size=entry.size,
        sha1=entry.sha1,
    )
