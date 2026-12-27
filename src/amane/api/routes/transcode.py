"""视频转码 (fork): 开关、排队、挑原档、替换片库里的旧文件与换回去、换好以后传到 115. 流程见 ``docs/dev/transcode.md``."""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from ...cloud115.classify import match_key
from ...concurrency.detached import Stalled, within
from ...db.cloud115_models import Cloud115Job, Cloud115JobKind
from ...db.models import SortOrder, TaskType
from ...db.transcode_models import (
    ReplaceRule,
    TranscodeJob,
    TranscodeOrigin,
    TranscodeStatus,
    TranscodeVerdict,
    near_source,
)
from ...db.transcode_sort import TranscodeSortField
from ...handlers.models import TranscodeReplacePayload
from ...scheduler.interactive import interactive_priority
from ...transcode.compare import copy_of
from ...transcode.records import plan_of
from ...transcode.service import TranscodeService, TranscodeStop
from ...transcode.sources import find_originals
from ...utils.path import is_any_descendant, path_is_under, path_key
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.transcode import (
    TranscodeAddRequest,
    TranscodeChanged,
    TranscodeCompare,
    TranscodeFindRequest,
    TranscodeIds,
    TranscodeItem,
    TranscodeOriginal,
    TranscodeOriginals,
    TranscodePage,
    TranscodePicture,
    TranscodeProgress,
    TranscodeReplaceQueued,
    TranscodeRetryRequest,
    TranscodeStatusResponse,
)

if TYPE_CHECKING:
    from ...db.repository import Repository
    from ...transcode.probe import MediaFacts
    from ...transcode.sources import Original

router = APIRouter(prefix="/transcode", tags=["transcode"])

_WAITING = (TranscodeStatus.PENDING, TranscodeStatus.WORKING, TranscodeStatus.WAITING)
_OVER = (TranscodeStatus.DONE, TranscodeStatus.CANCELED)
_RETRYABLE = (TranscodeStatus.PROBLEM, TranscodeStatus.WAITING, TranscodeStatus.CANCELED)


def _service(runtime: RuntimeDep) -> TranscodeService:
    if runtime.transcode is None:
        raise HTTPException(status_code=503, detail="转码没有启动")
    return runtime.transcode


ServiceDep = Annotated[TranscodeService, Depends(_service)]


async def _answered[T](work: Awaitable[T]) -> T:
    try:
        return await work
    except Stalled as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


def _picture(facts: MediaFacts | None) -> TranscodePicture | None:
    if facts is None:
        return None
    video = facts.video
    return TranscodePicture(
        codec=video.codec,
        width=video.width,
        height=video.height,
        fps=round(float(video.fps), 3),
        bitrate=facts.bitrate,
        duration=facts.duration,
    )


def _item(job: TranscodeJob, metadata_id: int | None, rule: ReplaceRule, remind_percent: int) -> TranscodeItem:
    assert job.id is not None
    plan = plan_of(job)
    done = job.status == TranscodeStatus.DONE
    half = plan.swap
    waits = job.replaced_at is None and done and half is None
    return TranscodeItem(
        id=job.id,
        origin=job.origin,
        status=job.status,
        number=job.number,
        metadata_id=metadata_id,
        cd=job.cd,
        version=job.version,
        source=job.source,
        source_size=job.source_size,
        picture=_picture(plan.facts),
        cq=plan.cq,
        estimate=plan.estimate,
        problem=job.problem,
        detail=job.detail,
        wait_until=job.wait_until,
        output=job.output,
        output_size=job.output_size,
        near_source=near_source(job.output_size, job.source_size, remind_percent),
        score=plan.score,
        verdict=job.verdict,
        compare=TranscodeCompare.model_validate(plan.compare.model_dump()) if plan.compare is not None else None,
        replaced_at=job.replaced_at,
        kept=plan.kept,
        uploaded_at=job.uploaded_at,
        created_at=job.created_at,
        finished_at=job.finished_at,
        can_retry=job.status in _RETRYABLE,
        can_restart=job.status in _RETRYABLE or (waits and job.origin != TranscodeOrigin.REPACK),
        can_cancel=job.status not in _OVER,
        can_top=job.status == TranscodeStatus.PENDING,
        can_recompare=waits and job.output is not None and job.verdict != TranscodeVerdict.ORIGINAL,
        can_replace=(waits and rule.allows(job)) or (half is not None and not half.back),
        can_restore=(job.replaced_at is not None and plan.kept is not None) or (half is not None and half.back),
        half_done=half is not None,
        can_upload=job.replaced_at is not None and job.uploaded_at is None and job.output is not None,
    )


async def _films(repo: Repository, jobs: list[TranscodeJob]) -> dict[tuple[str, str], int | None]:
    found: dict[tuple[str, str], int | None] = {}
    for job in jobs:
        if job.number is not None and (job.number, job.variant) not in found:
            film = await repo.get_metadata_by_number(job.number, job.variant)
            found[job.number, job.variant] = film.id if film is not None else None
    return found


@router.get("/status")
async def transcode_status(repo: RepoDep, config: ConfigDep, service: ServiceDep) -> TranscodeStatusResponse:
    state, live, settings = await repo.transcode_state(), service.live, config.hot.transcode
    before, after = await repo.transcode_saved()
    progress = None
    if live is not None:
        job_id, now = live
        job = await repo.transcode_job(job_id)
        progress = TranscodeProgress(
            job_id=job_id,
            name=(job.number or Path(job.source).name) if job is not None else "",
            stage=now.stage,
            done=now.done,
            total=now.total,
            fps=now.fps,
        )
    return TranscodeStatusResponse(
        phase=service.phase,
        stopped=TranscodeStop(state.stopped) if state.stopped is not None else None,
        error=state.error,
        counts=await repo.transcode_counts(),
        replaceable=await repo.transcode_replaceable_count(ReplaceRule.of(settings)),
        unsent=len(await repo.transcodes_unsent()),
        restorable=await repo.transcode_restorable_count(),
        near_source=await repo.transcode_near_source_count(settings.remind_size_percent),
        remind_size_percent=settings.remind_size_percent,
        source_size=before,
        output_size=after,
        progress=progress,
        output_folder=settings.output_folder,
        replaced_folder=settings.replaced_folder,
        upload_replaced=settings.upload_replaced,
    )


@router.get("")
async def transcode_jobs(
    repo: RepoDep,
    config: ConfigDep,
    status: Annotated[list[TranscodeStatus] | None, Query(description="只要这些状态; 不传 = 全部")] = None,
    replaceable: Annotated[bool, Query(description="只要可以替换的, 这时不看 ``status``")] = False,
    unsent: Annotated[bool, Query(description="只要换进了片库、还没传到 115 的, 这时不看 ``status``")] = False,
    restorable: Annotated[bool, Query(description="只要可以换回旧文件的, 这时不看 ``status``")] = False,
    number: Annotated[str | None, Query(description="只要这个番号的")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Annotated[TranscodeSortField | None, Query()] = None,
    order: Annotated[SortOrder | None, Query()] = None,
) -> TranscodePage:
    rule = ReplaceRule.of(config.hot.transcode)
    rows, total = await repo.query_transcode_jobs(
        status or list(TranscodeStatus),
        replaceable=rule if replaceable else None,
        unsent=unsent,
        restorable=restorable,
        match_key=match_key(number) if number else None,
        offset=offset,
        limit=limit,
        sort=sort,
        order=order,
    )
    films = await _films(repo, rows)
    percent = config.hot.transcode.remind_size_percent
    return TranscodePage(
        items=[_item(row, films.get((row.number or "", row.variant)), rule, percent) for row in rows], total=total
    )


@router.post("/pause", status_code=204)
async def transcode_pause(service: ServiceDep) -> None:
    """停下; 编好的段留着, 继续时接着做. 重启后照旧停着."""
    await service.pause()


@router.post("/resume", status_code=204)
async def transcode_resume(service: ServiceDep) -> None:
    await service.resume()


async def _find(repo: Repository, config: ConfigDep, runtime: RuntimeDep, paths: list[str]) -> list[Original]:
    """只看允许浏览的位置, 与设置里取回影片的文件夹."""
    fetched, safe = config.hot.cloud115.fetch_folder, runtime.safe_dirs
    allowed = [*safe, *([Path(fetched)] if fetched else [])] if safe is not None else None
    chosen: list[Path] = []
    for path in paths:
        if not Path(path).is_absolute():
            raise HTTPException(status_code=422, detail=f"要写完整路径: {path}")
        chosen.append(Path(path))  # 不换成解析后的: 取回记录里的位置是字面写法
        if allowed is not None and not is_any_descendant(
            await _answered(within(partial(Path(path).resolve), path=Path(path))), *allowed
        ):
            raise HTTPException(status_code=403, detail=f"不在允许访问的文件夹里: {path}")
    try:
        return await _answered(find_originals(repo, config.hot, chosen))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"文件或文件夹不存在: {exc}") from None


@router.post("/originals")
async def transcode_originals(
    req: TranscodeFindRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep
) -> TranscodeOriginals:
    """文件夹里 (连同子文件夹) 可以转码的视频. 不改动任何东西."""
    folder = config.hot.cloud115.fetch_folder
    paths = req.paths if req.paths is not None else [folder] if folder else []
    found = await _find(repo, config, runtime, paths)
    last = await repo.last_transcodes([str(item.path) for item in found])
    items: list[TranscodeOriginal] = []
    for item in found:
        copies = await repo.library_copies(item.number, item.variant) if item.number is not None else []
        copy, job = copy_of(item.job(TranscodeOrigin.PICKED), copies), last.get(str(item.path))
        items.append(
            TranscodeOriginal(
                path=str(item.path),
                size=item.size,
                number=item.number,
                cd=item.cd,
                version=item.fetched.version if item.fetched is not None else None,
                transcoded=item.fetched is not None and item.fetched.transcoded,
                library_size=copy.size if copy is not None else None,
                status=job.status if job is not None else None,
            )
        )
    return TranscodeOriginals(folders=paths, items=items)


@router.post("", status_code=202)
async def transcode_add(
    req: TranscodeAddRequest, repo: RepoDep, config: ConfigDep, runtime: RuntimeDep, service: ServiceDep
) -> TranscodeChanged:
    """排队转码. 已经在排的、取回时标明是转码过的不算."""
    if not config.hot.transcode.output_folder:
        raise HTTPException(status_code=409, detail="还没设置转好的影片放在哪")
    numbers = {path_key(item.path): item.number.strip() for item in req.files if item.number and item.number.strip()}
    order = {path_key(item.path): index for index, item in enumerate(req.files)}
    found = await _find(repo, config, runtime, [item.path for item in req.files])
    fetched = config.hot.cloud115.fetch_folder
    jobs: list[TranscodeJob] = []
    for item in sorted(found, key=lambda item: order.get(path_key(item.path), len(order))):
        if item.fetched is not None and item.fetched.transcoded:
            continue
        chosen = replace(item, number=numbers.get(path_key(item.path), item.number))
        inside = bool(fetched) and path_is_under(item.path, fetched)
        jobs.append(chosen.job(TranscodeOrigin.FOLDER if inside else TranscodeOrigin.PICKED))
    return TranscodeChanged(changed=len(await service.add(jobs)))


@router.post("/retry")
async def transcode_retry(req: TranscodeRetryRequest, service: ServiceDep) -> TranscodeChanged:
    """重新做. 转好了还没换的只能 ``restart``, 转好的那一份会删掉."""
    done = [await _answered(service.retry(job_id, restart=req.restart)) for job_id in req.ids]
    return TranscodeChanged(changed=sum(done))


@router.post("/cancel")
async def transcode_cancel(req: TranscodeIds, service: ServiceDep) -> TranscodeChanged:
    """不转了, 做了一半的删掉. 原档不动."""
    return TranscodeChanged(changed=sum([await service.cancel(job_id) for job_id in req.ids]))


@router.post("/recompare")
async def transcode_recompare(req: TranscodeIds, service: ServiceDep) -> TranscodeChanged:
    """片库里的文件变过以后, 再与它比一次. 原档不在了的比不了, 不算."""
    return TranscodeChanged(changed=sum([await _answered(service.recompare(job_id)) for job_id in req.ids]))


@router.post("/{job_id}/top", status_code=204)
async def transcode_top(job_id: int, repo: RepoDep, service: ServiceDep) -> None:
    """排到最前面. 正在做的做完以后就轮到它."""
    row = await repo.transcode_job(job_id)
    if row is None or row.status not in _WAITING:
        raise HTTPException(status_code=404, detail="这一件不在排队")
    await repo.top_transcode_job(job_id)
    service.wake()


@router.post("/replace", status_code=202)
async def transcode_replace(req: TranscodeIds, repo: RepoDep, config: ConfigDep) -> TranscodeReplaceQueued:
    """用转好的换掉片库里的旧文件. 旧文件移到设置的文件夹, 不删. 只能由用户点."""
    return await _queue(TranscodeReplacePayload(job_ids=req.ids), repo, config)


@router.post("/restore", status_code=202)
async def transcode_restore(req: TranscodeIds, repo: RepoDep, config: ConfigDep) -> TranscodeReplaceQueued:
    """把换下来的旧文件换回片库, 转好的留着. 只能由用户点."""
    return await _queue(TranscodeReplacePayload(job_ids=req.ids, restore=True), repo, config)


async def _queue(payload: TranscodeReplacePayload, repo: Repository, config: ConfigDep) -> TranscodeReplaceQueued:
    if not config.hot.transcode.replaced_folder:
        raise HTTPException(status_code=409, detail="还没设置换下来的旧文件放在哪")
    task = await repo.create_task(
        TaskType.TRANSCODE_REPLACE,
        payload,
        priority=interactive_priority(config.hot, TaskType.TRANSCODE_REPLACE),
    )
    assert task.id is not None
    return TranscodeReplaceQueued(task_id=task.id)


async def _put_in(repo: Repository, ids: list[int]) -> list[TranscodeJob]:
    """换进了片库、本机还留着一份、还没传到 115 的."""
    chosen = set(ids)
    return [job for job in await repo.transcodes_unsent() if job.id in chosen]


@router.post("/upload", status_code=202)
async def transcode_upload(req: TranscodeIds, repo: RepoDep, runtime: RuntimeDep) -> TranscodeChanged:
    """换进片库的新文件打包加密, 传到 115. 同一部片的几集一起传."""
    if runtime.cloud115_jobs is None:
        raise HTTPException(status_code=503, detail="115 传输没有启动")
    films = {(job.match_key, job.variant): job.number for job in await _put_in(repo, req.ids) if job.number}
    for (key, variant), number in films.items():
        await runtime.cloud115_jobs.add(
            Cloud115Job(kind=Cloud115JobKind.TRANSCODED, number=number, variant=variant, match_key=key)
        )
    return TranscodeChanged(changed=len(films))


@router.post("/drop-output")
async def transcode_drop_output(req: TranscodeIds, repo: RepoDep, service: ServiceDep) -> TranscodeChanged:
    """换进片库以后不传 115: 删掉输出文件夹里留着的那一份. 片库里的不在时不删."""
    dropped = [await service.drop_output(job.id) for job in await _put_in(repo, req.ids) if job.id is not None]
    return TranscodeChanged(changed=sum(dropped))
