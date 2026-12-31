"""与 115 传输 (fork): 弃置包上传、云下载、取回本机、撤销弃置时补下载的排队与开关."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...cloud115.classify import match_key
from ...cloud115.cloud_download.links import film_link_sets
from ...cloud115.jobs.cloud_move import CloudLeftBehind, cloud_left_behind
from ...cloud115.jobs.copies import copies_of, together
from ...cloud115.jobs.records import JobPlan, blocked_token, plan_of
from ...cloud115.jobs.relocate import LeftBehind, left_behind
from ...cloud115.jobs.service import JobService
from ...cloud115.stops import Cloud115PauseReason
from ...cloud115.versions import Versions
from ...db.cloud115_models import (
    Cloud115Job,
    Cloud115JobKind,
    Cloud115JobProblem,
    Cloud115JobStatus,
    Cloud115OriginalStatus,
)
from ...db.cloud115_sort import Cloud115JobSortField
from ...db.models import SortOrder
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..human_only import require_approval  # (fork)
from ..models.cloud115_jobs import (
    Cloud115CloudQueued,
    Cloud115CloudRequest,
    Cloud115CloudSkip,
    Cloud115CloudSkipped,
    Cloud115Copies,
    Cloud115Copy,
    Cloud115FetchRequest,
    Cloud115JobIds,
    Cloud115JobItem,
    Cloud115JobPage,
    Cloud115JobsChanged,
    Cloud115JobsStatus,
    Cloud115LeftBehind,
    Cloud115LeftBehindMove,
    Cloud115ReplaceOldTask,
    Cloud115UndiscardRequest,
    Cloud115UploadRequest,
)
from ..support.seen import digest, require_seen
from .cloud115 import folder_url

if TYPE_CHECKING:
    from ...cloud115.jobs.copies import CloudCopy
    from ...cloud115.jobs.records import BlockedLinks, CloudProgress
    from ...cloud115.jobs.service import LiveJob

router = APIRouter(prefix="/cloud115/jobs", tags=["cloud115"])

_RETRYABLE = (Cloud115JobStatus.PROBLEM, Cloud115JobStatus.WAITING, Cloud115JobStatus.CANCELED)
_OVER = (Cloud115JobStatus.DONE, Cloud115JobStatus.CANCELED)


def _service(runtime: RuntimeDep) -> JobService:
    if runtime.cloud115_jobs is None:
        raise HTTPException(status_code=503, detail="115 传输没有启动")
    return runtime.cloud115_jobs


ServiceDep = Annotated[JobService, Depends(_service)]


def _places(job: Cloud115Job, plan: JobPlan) -> list[str]:
    if job.kind in (Cloud115JobKind.UPLOAD, Cloud115JobKind.TRANSCODED):
        paths = [str(PurePosixPath(item.cloud_path).parent) for item in plan.files if item.cloud_path]
    elif job.kind == Cloud115JobKind.CLOUD:
        paths = [str(PurePosixPath(item.path).parent) for item in plan.cloud_files]
    else:
        paths = [str(Path(item.local_path).parent) for item in plan.files if item.local_path]
    return list(dict.fromkeys(paths))


def _detail(job: Cloud115Job, cloud: CloudProgress | None) -> str | None:
    """(fork) 加上要用户到 115 确认的事: 件的状态变了也一直看得到."""
    notes = cloud.notes if cloud is not None and job.kind == Cloud115JobKind.CLOUD else []
    shown = job.detail or ""
    return "; ".join(filter(None, [shown, *(note for note in notes if note not in shown)])) or None


def _blocked(job: Cloud115Job, cloud: CloudProgress | None) -> list[BlockedLinks]:
    """(fork) 停着等确认时被挡住的那一组."""
    waiting = (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.OLD_TASK)
    return cloud.blocked if waiting and cloud is not None else []


def job_item(
    job: Cloud115Job, live: LiveJob | None, versions: Versions, fetch: Cloud115Job | None = None
) -> Cloud115JobItem:
    """``fetch``: 这部片最近一次取回, 判断云下载好的取回过没有."""
    assert job.id is not None
    plan = plan_of(job)
    cloud, over = plan.cloud, job.status in _OVER
    fetched = fetch is not None and (fetch.id or 0) > job.id
    version = versions.named(plan.version, transcoded=plan.transcoded) if plan.version is not None else None
    return Cloud115JobItem(
        id=job.id,
        kind=job.kind,
        status=job.status,
        number=job.number,
        metadata_id=job.metadata_id,
        version=version.folder if version is not None else plan.version,
        post=(cloud.title or None) if cloud is not None else None,
        percent=cloud.percent if cloud is not None and job.kind == Cloud115JobKind.CLOUD and cloud.hashes else None,
        problem=job.problem,
        detail=_detail(job, cloud),
        size=job.size,
        moved=live.moved if live is not None else None,
        download_rate=live.download_rate if live is not None else 0,
        upload_rate=live.upload_rate if live is not None else 0,
        places=_places(job, plan),
        task_id=plan.task_id,
        wait_until=job.wait_until,
        created_at=job.created_at,
        updated_at=job.updated_at,
        finished_at=job.finished_at,
        can_retry=job.status in _RETRYABLE,
        can_cancel=not over,
        can_change_post=not over and (cloud is not None or job.kind == Cloud115JobKind.CLOUD),
        can_accept=cloud is not None
        and (job.status, job.problem) == (Cloud115JobStatus.PROBLEM, Cloud115JobProblem.NUMBER_MISMATCH),
        can_replace_old=(old := _blocked(job, cloud)) != [],
        old_tasks=[task.name for item in old for task in item.tasks],
        old_tasks_token=blocked_token(old) if old else "",
        can_fetch=job.kind == Cloud115JobKind.CLOUD
        and job.status == Cloud115JobStatus.DONE
        and bool(plan.cloud_files)
        and not fetched,
    )


def _left_keys(found: Sequence[LeftBehind | CloudLeftBehind]) -> list[str]:
    return [f"{left.job.match_key}|{left.job.variant}" for left in found]


def _left_seen(found: Sequence[LeftBehind | CloudLeftBehind]) -> str:
    return digest(_left_keys(found))


@router.get("/status")
async def cloud115_jobs_status(repo: RepoDep, config: ConfigDep, service: ServiceDep) -> Cloud115JobsStatus:
    state, live, unsent = await repo.cloud115_job_state(), service.live, await repo.unsent_discards()
    return Cloud115JobsStatus(
        phase=await service.phase(),
        stopped=Cloud115PauseReason(state.stopped) if state.stopped is not None else None,
        error=state.error,
        counts=await repo.cloud115_job_counts(),
        download_rate=sum(item.download_rate for item in live.values()),
        upload_rate=sum(item.upload_rate for item in live.values()),
        unsent_films=len(unsent),
        unsent_size=sum(film.size for film in unsent),
        unsent_seen=digest(film.metadata_id for film in unsent),  # (fork)
        upload_discards=config.hot.cloud115.upload_discards,
        fetch_folder=config.hot.cloud115.fetch_folder,
        cloud_folder=config.hot.cloud115.cloud_folder,
    )


@router.get("")
async def cloud115_jobs(
    repo: RepoDep,
    config: ConfigDep,
    service: ServiceDep,
    status: Annotated[list[Cloud115JobStatus] | None, Query(description="只要这些状态; 不传 = 全部")] = None,
    metadata_id: Annotated[int | None, Query(description="只要这部影片的")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[Cloud115JobSortField | None, Query()] = None,
    order: Annotated[SortOrder | None, Query()] = None,
) -> Cloud115JobPage:
    rows, total = await repo.cloud115_query_jobs(
        status or list(Cloud115JobStatus), metadata_id=metadata_id, offset=offset, limit=limit, sort=sort, order=order
    )
    live, versions = service.live, Versions.from_config(config.hot.cloud115)
    clouds = {row.match_key for row in rows if row.kind == Cloud115JobKind.CLOUD}
    fetches = await repo.cloud115_last_jobs(clouds, [Cloud115JobKind.FETCH])
    return Cloud115JobPage(
        items=[job_item(row, live.get(row.id or 0), versions, fetches.get(row.match_key)) for row in rows], total=total
    )


@router.post("/pause", status_code=204)
async def cloud115_jobs_pause(service: ServiceDep) -> None:
    """停下; 做了一半的留着, 继续时接着做. 重启后照旧停着."""
    await service.pause()


@router.post("/resume", status_code=204)
async def cloud115_jobs_resume(service: ServiceDep) -> None:
    await service.resume()


@router.post("/cancel")
async def cloud115_jobs_cancel(req: Cloud115JobIds, service: ServiceDep) -> Cloud115JobsChanged:
    """不做了. 已经传到 115 上的文件留着."""
    return Cloud115JobsChanged(changed=sum([await service.cancel(job_id) for job_id in req.ids]))


@router.post("/retry")
async def cloud115_jobs_retry(
    req: Cloud115JobIds, request: Request, repo: RepoDep, service: ServiceDep
) -> Cloud115JobsChanged:
    for job_id in req.ids:  # (fork) 重试撤销弃置会把片子放回片库, 同提交撤销弃置一样要本人
        row = await repo.cloud115_job(job_id)
        if row is not None and row.kind == Cloud115JobKind.UNDISCARD:
            require_approval(request)
            break
    return Cloud115JobsChanged(changed=sum([await service.retry(job_id) for job_id in req.ids]))


@router.post("/upload", status_code=202)
async def cloud115_jobs_upload(req: Cloud115UploadRequest, repo: RepoDep, service: ServiceDep) -> Cloud115JobsChanged:
    """弃置影片的包排队上传; 都传过的、不是弃置状态的不算."""
    chosen = set(req.metadata_ids) if req.metadata_ids is not None else None
    unsent = await repo.unsent_discards()
    if chosen is None:  # (fork) 全部上传只传看到的那一批
        require_seen(req.seen, [film.metadata_id for film in unsent])
    films = [film for film in unsent if chosen is None or film.metadata_id in chosen]
    for film in films:
        await service.add_upload(film)
    return Cloud115JobsChanged(changed=len(films))


@router.post("/undiscard", status_code=202)
async def cloud115_jobs_undiscard(
    req: Cloud115UndiscardRequest, repo: RepoDep, service: ServiceDep
) -> Cloud115JobsChanged:
    """包只在 115 上的弃置影片: 先取回, 再自动提交撤销弃置. 不是弃置状态的不算."""
    changed = 0
    for film in await repo.get_metadata_by_ids(req.metadata_ids):
        if film.discarded_at is None:
            continue
        await service.add(
            Cloud115Job(
                kind=Cloud115JobKind.UNDISCARD,
                number=film.number,
                variant=film.variant,
                match_key=match_key(film.number),
                metadata_id=film.id,
            )
        )
        changed += 1
    return Cloud115JobsChanged(changed=changed)


def _copy(option: list[CloudCopy]) -> Cloud115Copy:
    first = option[0]
    original = first.original
    return Cloud115Copy(
        ids=[copy.id for copy in option],
        folder=str(PurePosixPath(first.files[0].path).parent),
        names=[copy.files[0].name for copy in option],
        folder_url=folder_url(first.files[0].parent_id),
        version=first.version.folder if first.version is not None else None,
        transcoded=first.transcoded,
        grade=first.version.grade if first.version is not None else None,
        verified=all(copy.verified for copy in option),
        checked=all(
            copy.original is not None and copy.original.status == Cloud115OriginalStatus.VERIFIED for copy in option
        ),
        packing=first.packing,
        encrypted=first.key is not None,
        size=sum(copy.size for copy in option),
        cds=[copy.cd for copy in option if copy.cd is not None],
        missing=any(copy.missing for copy in option),
        duration_s=(original.duration_s if original is not None else None) or first.files[0].duration_s,
        definition=first.files[0].definition,
        width=original.width if original is not None else None,
        height=original.height if original is not None else None,
        frame_rate=original.frame_rate if original is not None else None,
    )


@router.get("/copies")
async def cloud115_jobs_copies(
    number: Annotated[str, Query(min_length=1, max_length=100)], repo: RepoDep, config: ConfigDep, service: ServiceDep
) -> Cloud115Copies:
    """这部片在 115 上能取回的几份, 核实过的在前. 只查索引."""
    key = match_key(number)
    running = (await repo.cloud115_live_jobs([key])).get(key, [])
    fetching = next((job for job in running if job.kind == Cloud115JobKind.FETCH), None)
    return Cloud115Copies(
        number=number,
        options=[_copy(option) for option in together(await copies_of(repo, config.hot.cloud115, key))],
        fetching=(
            job_item(fetching, service.live.get(fetching.id or 0), Versions.from_config(config.hot.cloud115))
            if fetching is not None
            else None
        ),
    )


@router.post("/fetch", status_code=202)
async def cloud115_jobs_fetch(
    req: Cloud115FetchRequest, repo: RepoDep, config: ConfigDep, service: ServiceDep
) -> Cloud115JobItem:
    """把挑的这一份取回本机. 这部片已经在取回时返回那一件."""
    if not config.hot.cloud115.fetch_folder:
        raise HTTPException(status_code=409, detail="还没设置取回的影片放在哪")
    key = match_key(req.number)
    present = {copy.id for copy in await copies_of(repo, config.hot.cloud115, key)}
    if not present.issuperset(req.ids):
        raise HTTPException(status_code=404, detail="115 的索引里没有这一份了, 刷新后再挑")
    film = await repo.get_metadata_by_number(req.number)
    job = await service.add(
        Cloud115Job(
            kind=Cloud115JobKind.FETCH,
            number=req.number,
            match_key=key,
            metadata_id=film.id if film is not None else None,
            plan=JobPlan(copies=req.ids, transcode=req.transcode).model_dump(mode="json"),
        )
    )
    return job_item(job, None, Versions.from_config(config.hot.cloud115))


@router.get("/left-behind")
async def cloud115_jobs_left_behind(
    repo: RepoDep,
    config: ConfigDep,
    folder: Annotated[str | None, Query(description="假如换到这个文件夹; 不传 = 现在设置的")] = None,
) -> Cloud115LeftBehind:
    """不在这个文件夹里的取回影片: 换文件夹时问用户要不要搬过去."""
    folder = config.hot.cloud115.fetch_folder if folder is None else folder.strip()
    found = await left_behind(repo, folder, config.hot.transcode.source_folder)
    places = [str(Path(item.local_path).parent.parent) for left in found for item in left.files if item.local_path]
    return Cloud115LeftBehind(
        folder=folder,
        films=len({(left.job.match_key, left.job.variant) for left in found}),
        size=sum(left.size for left in found),
        places=list(dict.fromkeys(places)),
        seen=_left_seen(found),
    )


@router.post("/relocate", status_code=202)
async def cloud115_jobs_relocate(
    req: Cloud115LeftBehindMove, repo: RepoDep, config: ConfigDep, service: ServiceDep
) -> Cloud115JobsChanged:
    """留在原处的取回影片全部搬到现在的文件夹, 一部片一件."""
    found = await left_behind(repo, config.hot.cloud115.fetch_folder, config.hot.transcode.source_folder)
    require_seen(req.seen, _left_keys(found))  # (fork)
    films = {(left.job.match_key, left.job.variant): left.job for left in found}
    for fetched in films.values():
        await service.add(
            Cloud115Job(
                kind=Cloud115JobKind.RELOCATE,
                number=fetched.number,
                variant=fetched.variant,
                match_key=fetched.match_key,
                metadata_id=fetched.metadata_id,
            )
        )
    return Cloud115JobsChanged(changed=len(films))


# --- 云下载 ---


@router.post("/cloud", status_code=202)
async def cloud115_jobs_cloud(
    req: Cloud115CloudRequest, repo: RepoDep, config: ConfigDep, service: ServiceDep
) -> Cloud115CloudQueued:
    """论坛找到的链接交给 115 云下载. 没有能交的链接的跳过; 已经在做的不重复排."""
    queued, skipped = 0, []
    for number in dict.fromkeys(req.numbers):
        if not await film_link_sets(repo, config.hot.forum, number):
            skipped.append(Cloud115CloudSkipped(number=number, reason=Cloud115CloudSkip.NO_LINKS))
        else:
            film = await repo.get_metadata_by_number(number)
            await service.add_download(number, film.id if film is not None else None)
            queued += 1
    return Cloud115CloudQueued(queued=queued, skipped=skipped)


@router.post("/{job_id}/another-post", status_code=202)
async def cloud115_jobs_another_post(job_id: int, service: ServiceDep) -> Cloud115JobsChanged:
    """云下载换一个帖子的链接; 已经下到 115 上的留着."""
    return Cloud115JobsChanged(changed=int(await service.another_post(job_id) is not None))


@router.post("/{job_id}/accept", status_code=202)
async def cloud115_jobs_accept(job_id: int, service: ServiceDep) -> Cloud115JobsChanged:
    """云下载的影片番号对不上, 照样要."""
    return Cloud115JobsChanged(changed=int(await service.accept(job_id)))


@router.post("/{job_id}/replace-old-task", status_code=202)
async def cloud115_jobs_replace_old_task(
    job_id: int, body: Cloud115ReplaceOldTask, service: ServiceDep
) -> Cloud115JobsChanged:
    """(fork) 撤掉挡住重下的 115 旧离线任务并重下. 115 上撤掉的任务放不回."""
    return Cloud115JobsChanged(changed=int(await service.replace_old_task(job_id, body.token)))


@router.post("/{job_id}/fetch", status_code=202)
async def cloud115_jobs_fetch_cloud(job_id: int, config: ConfigDep, service: ServiceDep) -> Cloud115JobsChanged:
    """云下载好的取回本机."""
    if not config.hot.cloud115.fetch_folder:
        raise HTTPException(status_code=409, detail="还没设置取回的影片放在哪")
    return Cloud115JobsChanged(changed=int(await service.fetch_cloud(job_id) is not None))


@router.get("/cloud-left-behind")
async def cloud115_jobs_cloud_left_behind(
    repo: RepoDep,
    config: ConfigDep,
    folder: Annotated[str | None, Query(description="假如换到 115 的这个文件夹; 不传 = 现在设置的")] = None,
) -> Cloud115LeftBehind:
    """云下载好、不在 115 的这个文件夹里的影片: 换文件夹时问用户要不要搬过去. 只查我们自己的记录."""
    root = config.hot.cloud115.cloud_folder if folder is None else "/" + folder.strip().strip("/")
    found = await cloud_left_behind(repo, root)
    places = [str(PurePosixPath(cloud.folder).parent) for left in found if (cloud := plan_of(left.job).cloud)]
    return Cloud115LeftBehind(
        folder=root,
        films=len({(left.job.match_key, left.job.variant) for left in found}),
        size=sum(left.size for left in found),
        places=list(dict.fromkeys(places)),
        seen=_left_seen(found),
    )


@router.post("/cloud-move", status_code=202)
async def cloud115_jobs_cloud_move(
    req: Cloud115LeftBehindMove, repo: RepoDep, config: ConfigDep, service: ServiceDep
) -> Cloud115JobsChanged:
    """留在原处的云下载影片在 115 上搬到现在的文件夹, 一部片一件."""
    found = await cloud_left_behind(repo, config.hot.cloud115.cloud_folder)
    require_seen(req.seen, _left_keys(found))  # (fork)
    films = {(left.job.match_key, left.job.variant): left.job for left in found}
    for downloaded in films.values():
        await service.add(
            Cloud115Job(
                kind=Cloud115JobKind.CLOUD_MOVE,
                number=downloaded.number,
                variant=downloaded.variant,
                match_key=downloaded.match_key,
                metadata_id=downloaded.metadata_id,
            )
        )
    return Cloud115JobsChanged(changed=len(films))
