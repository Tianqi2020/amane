"""撤销弃置, 而包只在 115 上: 先取回等待上传文件夹, 再提交撤销任务.

取回来的包叫登记的名字 (115 上的视频包另有名字), 放在 ``pack_upload.UPLOADED_FOLDER`` 里, 和传完移过去的一样: 撤销任务按文件名找得到.
"""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path
from typing import TYPE_CHECKING

from ...config.manager import DiscardPackKind
from ...db.cloud115_models import Cloud115JobProblem
from ...enums import TaskType
from ...handlers.models import DiscardRestorePayload
from ...library.pack_locate import PackNotFound, locate_pack
from ...scheduler.interactive import interactive_priority
from ..repack.fetching import download_one
from ..repack.inspect import OriginalTrouble
from .fetch import job_trouble
from .local import check_room
from .pack_upload import UPLOADED_FOLDER, aside, ensure_discarded, ensure_idle
from .records import JobDropped, JobFile, JobTrouble, plan_of

if TYPE_CHECKING:
    from ...db.cloud115_models import Cloud115Job
    from ...db.models import DiscardPack
    from ...db.repos.cloud115 import FileRow
    from .records import JobContext

_NEEDED = (DiscardPackKind.VIDEO, DiscardPackKind.INTERNAL)
"""撤销用得上的包; ``.data`` 只是给 115 留的一份元数据."""


async def fetch_packs(job: Cloud115Job, ctx: JobContext) -> None:
    assert job.id is not None and job.metadata_id is not None
    if await _already_submitted(job, ctx):
        return
    await _ready(job, ctx)
    missing = await _missing(job, ctx)
    plan = plan_of(job)
    if not missing and not plan.files:  # 什么都不用取时不代为放回片库; 中断续跑的按已取回的算
        raise JobDropped(Cloud115JobProblem.NOTHING_TO_FETCH, "包都在本机, 没有要从 115 取回的; 请在影片页撤销弃置")
    root = Path(ctx.hot.discard.archive_root)
    if missing and not await asyncio.to_thread(root.is_dir):
        raise JobTrouble(Cloud115JobProblem.NO_FOLDER, f"等待上传文件夹不存在: {root}")
    size = sum(row.size for _, row in missing)
    await ctx.repo.cloud115_change_job(job.id, size=size)
    if missing:
        await asyncio.to_thread(check_room, root, ctx.work, size)
    for pack, row in missing:
        target = aside(Path(pack.path), root, UPLOADED_FOLDER)
        try:
            await download_one(ctx.courier, row, target, sleep=ctx.sleep)
        except OriginalTrouble as trouble:
            raise job_trouble(trouble) from None
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise JobTrouble(Cloud115JobProblem.NO_SPACE, f"{root} 满了") from exc
            raise
        plan.files.append(
            JobFile(name=target.name, size=row.size, sha1=row.sha1, cloud_path=row.path, local_path=str(target))
        )
        await ctx.repo.cloud115_change_job(job.id, plan=plan.model_dump(mode="json"))
    await _ready(job, ctx)
    plan.restore_after = max(await _restore_tasks(job, ctx), default=0)
    await ctx.repo.cloud115_change_job(job.id, plan=plan.model_dump(mode="json"))
    task = await ctx.repo.create_task(
        TaskType.DISCARD_RESTORE,
        DiscardRestorePayload(metadata_id=job.metadata_id),
        priority=interactive_priority(ctx.hot, TaskType.DISCARD_RESTORE),
    )
    plan.task_id = task.id
    await ctx.repo.cloud115_change_job(job.id, plan=plan.model_dump(mode="json"))


async def _restore_tasks(job: Cloud115Job, ctx: JobContext) -> list[int]:
    """本片的撤销弃置任务号."""
    tasks = await ctx.repo.find_tasks(statuses=None, task_types=[TaskType.DISCARD_RESTORE])
    return [task.id for task in tasks if task.id is not None and task.payload.get("metadata_id") == job.metadata_id]


async def _already_submitted(job: Cloud115Job, ctx: JobContext) -> bool:
    """上一次交了撤销任务、没记下任务号就断了: 认回那一个, 这件事照交过算 (任务做没做成看它自己).

    撤销任务做完以后影片不再是弃置状态, 所以要在 ``_ready`` 之前认.
    """
    assert job.id is not None
    plan = plan_of(job)
    if plan.restore_after is None:
        return False
    newer = [task_id for task_id in await _restore_tasks(job, ctx) if task_id > plan.restore_after]
    if not newer:
        return False
    plan.task_id = max(newer)
    await ctx.repo.cloud115_change_job(job.id, plan=plan.model_dump(mode="json"))
    return True


async def _ready(job: Cloud115Job, ctx: JobContext) -> None:
    await ensure_discarded(ctx.repo, job)
    await ensure_idle(ctx.repo, job)


async def _missing(job: Cloud115Job, ctx: JobContext) -> list[tuple[DiscardPack, FileRow]]:
    """本机没有的包与它在 115 上的文件."""
    record = await ensure_discarded(ctx.repo, job)
    wanted = {path for item in record.archives for path in (item.archive_path, item.internal_path)}
    found: list[tuple[DiscardPack, FileRow]] = []
    for pack in await ctx.repo.discard_packs_of(job.number, job.variant):
        if pack.kind not in _NEEDED or pack.path not in wanted:
            continue
        try:
            await asyncio.to_thread(
                locate_pack, pack.path, ctx.hot.discard.archive_root, size=pack.size, accept=lambda _path: True
            )
        except PackNotFound as exc:
            row = await ctx.repo.cloud115_file(pack.remote_id) if pack.remote_id is not None else None
            if row is None:
                raise JobTrouble(
                    Cloud115JobProblem.PACK_MISSING,
                    f"{exc}" if pack.remote_id is None else f"{pack.remote_path} 不在 115 上了, 重新盘点后再试",
                ) from None
            found.append((pack, row))
    return found
