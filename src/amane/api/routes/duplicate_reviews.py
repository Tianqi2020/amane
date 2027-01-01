"""重复影片审核: 列出整理时因库里已有同番号同版本 (或版本不同但内容明显不同) 的文件而被拦下的文件, 人工决定."""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse

from ... import failures
from ...db.models import (
    DuplicateResolution,
    DuplicateReview,
    DuplicateReviewStatus,
    Library,
    MediaFile,
    Metadata,
    Task,
)
from ...db.repo_types import DuplicateOutcome  # (fork)
from ...db.repos import DuplicateAlreadyResolved, DuplicateReviewRow
from ...db.siblings import match_sibling, new_variant_label
from ...handlers.duplicates import find_duplicates, finish_trash, trash_media_file
from ...handlers.duration_review import recheck_after_removal
from ...handlers.models import CacheKind, OrganizePayload, ScrapePayload
from ...handlers.multi_version import keep_both_names, looks_same_file
from ...library import MEDIA_EXTENSIONS, TrashBatch, TrashBatchKind
from ...operator_context import refuse_unattended_organize  # (fork)
from ...organize.duplicates import (
    NfoSummary,
    compare_content,
    file_version,
    own_nfo_summary,
    product_differences,
    web_runtimes_of,
    web_year_of,
)
from ...parsing import ContentType, parse_file_info
from ...utils.path import existing_disk_path
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.duplicate_reviews import (
    DuplicateAction,
    DuplicateFileInfo,
    DuplicateMismatchResponse,
    DuplicateResolveRequest,
    DuplicateResolveResponse,
    DuplicateReviewItem,
    DuplicateReviewListResponse,
    KeepBothNames,
)

logger = structlog.get_logger()

_LOCK_WAIT_SECONDS = 15.0
"""等待涉及的库的整理 / 删除任务释放锁的上限."""

router = APIRouter(prefix="/duplicate-reviews", tags=["duplicate-reviews"])


def _file_info(
    media: MediaFile | None, content_type: ContentType, libraries: dict[int, Library], nfo: NfoSummary | None
) -> DuplicateFileInfo | None:
    if media is None or media.id is None:
        return None
    library = libraries.get(media.library_id)
    version = file_version(media, content_type, library.trailer_pattern if library else None)
    return DuplicateFileInfo(
        media_file_id=media.id,
        path=media.path,
        library_id=media.library_id,
        library_name=library.name if library else None,
        size=media.size,
        definition=media.definition,
        video_width=media.video_width,
        video_height=media.video_height,
        duration=media.duration,
        has_subtitle=media.has_subtitle,
        version=version.version,
        version_source=version.source,
        cd=parse_file_info(path=Path(media.path)).cd,
        nfo=nfo,
        created_at=media.created_at,
    )


def _item(
    review: DuplicateReview,
    *,
    number: str,
    title: str | None,
    content_type: ContentType,
    media: MediaFile | None,
    other: MediaFile | None,
    libraries: dict[int, Library],
    raw: dict[str, dict[str, Any]] | None = None,
) -> DuplicateReviewItem:
    assert review.id is not None
    nfos = [
        own_nfo_summary(m, libraries[m.library_id].trailer_pattern if m.library_id in libraries else None)
        if m
        else None
        for m in (media, other)
    ]
    refs = web_runtimes_of(raw)
    comparison = (
        compare_content(
            media.duration,
            other.duration,
            web_runtimes=refs,
            left_nfo=nfos[0],
            right_nfo=nfos[1],
        )
        if media is not None and other is not None
        else None
    )
    return DuplicateReviewItem(
        id=review.id,
        metadata_id=review.metadata_id,
        number=number,
        title=title,
        status=review.status,
        resolution=review.resolution,
        path=review.path,
        other_path=review.other_path,
        file=_file_info(media, content_type, libraries, nfos[0]),
        other=_file_info(other, content_type, libraries, nfos[1]),
        differences=list(comparison.differences) if comparison else [],
        looks_different=comparison.looks_different if comparison else False,
        web_runtimes=refs if comparison and comparison.looks_different else [],
        product_differences=product_differences(nfos[0], nfos[1]) if nfos[0] and nfos[1] else [],
        web_year=web_year_of(raw, media.duration, other.duration) if media is not None and other is not None else None,
        created_at=review.created_at,
        updated_at=review.updated_at,
    )


async def _libraries(repo: RepoDep) -> dict[int, Library]:
    return {lib.id: lib for lib in await repo.list_libraries() if lib.id is not None}


def _row_item(row: DuplicateReviewRow, libraries: dict[int, Library]) -> DuplicateReviewItem:
    return _item(
        row.review,
        number=row.number,
        title=row.title,
        content_type=row.content_type,
        media=row.media,
        other=row.other,
        libraries=libraries,
        raw=row.raw,
    )


@router.get("")
async def list_duplicate_reviews(
    repo: RepoDep,
    status: DuplicateReviewStatus | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> DuplicateReviewListResponse:
    rows, total = await repo.list_duplicate_reviews(status=status, offset=offset, limit=limit)
    libraries = await _libraries(repo)
    # 版本与 NFO 摘要要读 NFO, 整页放进线程里算.
    items = await asyncio.to_thread(lambda: [_row_item(row, libraries) for row in rows])
    for row, item in zip(rows, items, strict=True):
        if row.media is None or row.other is None:
            continue
        item.looks_same = looks_same_file(row.media, row.other)
        if (
            row.review.status is DuplicateReviewStatus.PENDING
            and (metadata := await repo.get_metadata(row.review.metadata_id))
            and (names := await keep_both_names(repo, row.media, row.other, metadata))
        ):
            item.keep_both_names = KeepBothNames(original=names[0], second=names[1])
    return DuplicateReviewListResponse(items=items, total=total)


async def _conflict(
    detail: str, repo: RepoDep, review: DuplicateReview, media: MediaFile | None, other: MediaFile | None
) -> JSONResponse:
    """按当前文件行 (已不在库里的一侧为空) 现算响应里的待确认项, 返回 409."""
    metadata = await repo.get_metadata(review.metadata_id)
    item = await asyncio.to_thread(
        _item,
        review,
        number=metadata.number if metadata else "",
        title=metadata.title if metadata else None,
        content_type=metadata.content_type if metadata else ContentType.WESTERN,
        media=media,
        other=other,
        libraries=await _libraries(repo),
        raw=metadata.raw if metadata else None,
    )
    body = DuplicateMismatchResponse(detail=detail, review=item)
    return JSONResponse(status_code=409, content=body.model_dump(mode="json"))


async def _source_changed(
    detail: str, repo: RepoDep, review: DuplicateReview, media: MediaFile | None, other: MediaFile | None
) -> JSONResponse:
    assert review.id is not None
    resolved = await repo.resolve_duplicate(review.id, DuplicateResolution.SOURCE_CHANGED, only_pending=True)
    return await _conflict(detail, repo, resolved or review, media, other)


async def _split_year(repo: RepoDep, media: MediaFile, other: MediaFile | None, year: int | None) -> int | None:
    """分别录入用的年份: 请求给的 ``year`` 优先, 其次按库里网上刮到的资料 (条目里各站快照里片长与被拦文件吻合的商品的发行年, 见
    ``web_year_of``); 只取「被拦文件吻合、已在库那份不吻合」的商品年份 (条目记的是已在库那份所属的片, 两份都吻合时返回它的年份会选回原片); 被拦文件旁 Amane 写的 NFO 的年份多半就是按同一个条目写的, 不当独立证据, 旧 NFO 更不读. 都没有返回 None, 不猜."""
    if year is not None:
        return year
    metadata = await repo.get_metadata(media.metadata_id) if media.metadata_id is not None else None
    return web_year_of(
        metadata.raw if metadata is not None else None, media.duration, other.duration if other is not None else None
    )


@dataclass
class _Split:
    """分别录入的现场: 做到哪一步记到哪一步, 任一步失败时 ``undo`` 据此撤回."""

    repo: RepoDep
    review_id: int
    review_updated_at: datetime
    """审核项标成已处理之前的更新时间, 撤回时还原."""
    media_id: int
    other_id: int
    original_metadata_id: int
    target: Metadata | None = None
    created_target: bool = False
    rebind_started: bool = False
    queued_before: dict[int, dict[str, object]] = field(default_factory=dict)
    """入队前这两个文件已有的排队刮削任务及其载荷."""
    submit_started: bool = False
    submitted: list[tuple[Task, bool]] | None = None
    """``submit_scrape_tasks`` 的返回; 调用抛出时为 None, 撤回按入队前后的差别认."""

    @property
    def task_ids(self) -> list[int]:
        return [task.id for task, _overwritten in self.submitted or () if task.id is not None]

    async def undo(self) -> list[str]:
        """回到分别录入之前. 每一步各自兜底、记日志, 前一步失败不跳过后面的; 原始异常由调用方抛出.
        (fork) 返回没撤成的步骤 (给用户看的说法), 并进告警栏.

        顺序: 先撤任务 (这次新建且仍 QUEUED 的删掉, 被覆盖的恢复原载荷), 再把文件绑回原条目、删掉这次新建且没绑文件的
        兄弟条目, 最后才把审核项改回待处理 — 与做的时候相反, 撤回途中同样不会出现「审核未结却有任务」.
        """
        steps = (
            ("revoke scrape tasks", "撤掉新排的刮削任务", self._revoke_tasks),
            ("rebind file", "把文件绑回原来的影片", self._rebind),
            ("drop created sibling", "删掉新建的影片条目", self._drop_target),
            ("reopen review", "把审核项改回待处理", self._reopen),
        )
        failed: list[str] = []
        for step, label, action in steps:
            try:
                await action()
            except Exception as exc:
                logger.exception(
                    "different films undo step failed", step=step, review_id=self.review_id, media_file_id=self.media_id
                )
                failed.append(label)
                failures.item(
                    "split_undo",
                    self.review_id,
                    "有 {n} 个查重项分别录入撤回不完整",
                    f"查重项 {self.review_id} (文件 {self.media_id}) 没做成{'、'.join(failed)}: {exc}",
                    hint="请到任务页和影片页核对",
                )
        return failed

    async def _revoke_tasks(self) -> None:
        if not self.submit_started:
            return
        if self.submitted is not None:
            created = [task.id for task, overwritten in self.submitted if task.id is not None and not overwritten]
            restored = {
                task.id: self.queued_before[task.id]
                for task, overwritten in self.submitted
                if task.id is not None and overwritten and task.id in self.queued_before
            }
        else:
            # 入队调用自己抛出: 不知道它做到哪一步 (事务提交之后才失败也可能), 按入队前后的差别认.
            now = await self.repo.queued_scrape_tasks_for_files([self.media_id, self.other_id])
            created = [task.id for task in now if task.id is not None and task.id not in self.queued_before]
            restored = {
                task.id: self.queued_before[task.id]
                for task in now
                if task.id is not None
                and task.id in self.queued_before
                and dict(task.payload) != self.queued_before[task.id]
            }
        await self.repo.undo_scrape_submission(created, restored)

    async def _rebind(self) -> None:
        if self.rebind_started:
            await self.repo.update_media_file(self.media_id, metadata_id=self.original_metadata_id)

    async def _drop_target(self) -> None:
        """这次新建的兄弟条目没绑任何文件就删掉, 不留一个之后会被自动归进去的空条目."""
        if not self.created_target or self.target is None or self.target.id is None:
            return
        if not await self.repo.list_media_files(metadata_ids=[self.target.id], limit=1):
            await self.repo.delete_metadata(self.target.id)

    async def _reopen(self) -> None:
        await self.repo.reopen_duplicate(self.review_id, updated_at=self.review_updated_at)


async def _split_into_siblings(
    repo: RepoDep, review: DuplicateReview, media: MediaFile, other: MediaFile, metadata: Metadata, year: int
) -> _Split:
    """两个文件是同号的两部片: 被拦下的文件重新绑定兄弟条目, 并为两个文件入队重新刮削.

    调用前审核项已标成已处理 (``review`` 是标记之前的那一份). 兄弟条目: 发行年份或 variant 与 ``year`` 相符的
    (不含它现在绑的条目), 没有就新建一个空条目 (variant 取年份, 年份已被占用时取序号). 刮削不读旧 raw 快照
    (主条目的快照可能是另一部片的), 读取文件旁的旧 NFO 作 hint 选出对的那一部.

    任一步失败都回到这次处理之前 (见 ``_Split.undo``, 含审核项改回待处理), 再抛出原始异常; 再点一次可以从头做完.
    """
    assert review.id is not None and media.id is not None and other.id is not None and metadata.id is not None
    split = _Split(repo, review.id, review.updated_at, media.id, other.id, metadata.id)
    try:
        siblings = await repo.list_metadata_by_number(metadata.number)
        target = match_sibling(siblings, year, exclude_id=metadata.id, near=True)
        if target is None:
            split.created_target = True
            target = await repo.upsert_metadata(
                metadata.number,
                variant=new_variant_label((m.variant for m in siblings), year),
                content_type=metadata.content_type,
            )
        split.target = target
        assert target.id is not None
        split.rebind_started = True
        await repo.update_media_file(media.id, metadata_id=target.id)
        # 走排队刮削去重: 文件已有排队中的刮削任务时覆盖它的载荷, 不再新建; 先记下这两个文件现有排队任务的原载荷以便撤销.
        split.queued_before = {
            task.id: dict(task.payload)
            for task in await repo.queued_scrape_tasks_for_files([media.id, other.id])
            if task.id is not None
        }
        split.submit_started = True
        split.submitted = await repo.submit_scrape_tasks(
            [
                ScrapePayload(
                    number=metadata.number,
                    content_type=metadata.content_type,
                    media_file_id=file_id,
                    use_cache={CacheKind.trans},
                )
                for file_id in (media.id, other.id)
            ]
        )
    except Exception as exc:
        if failed := await split.undo():  # (fork) 撤回不完整要告诉用户
            raise HTTPException(
                status_code=500,
                detail=f"分别录入失败 ({failures.reason_of(exc)}), 而且撤回时这几步没做成: {'、'.join(failed)}。请核对后再操作",
            ) from exc
        raise
    return split


_NEED_YEAR = "需要指定这部片的年份: 被拦下的文件旁读不出年份"


async def _resolve_locked(
    review_id: int, action: DuplicateAction, repo: RepoDep, config: ConfigDep, req_year: int | None = None
) -> DuplicateResolveResponse | JSONResponse:
    review = await repo.get_duplicate_review(review_id)
    if review is None or review.id is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    media = await repo.get_media_file(review.media_file_id) if review.media_file_id is not None else None
    other = await repo.get_media_file(review.other_media_file_id) if review.other_media_file_id is not None else None
    if review.status is not DuplicateReviewStatus.PENDING:
        return await _conflict("该项已处理", repo, review, media, other)
    metadata = await repo.get_metadata(media.metadata_id) if media is not None and media.metadata_id else None
    if media is None or media.id is None or metadata is None or metadata.id is None:
        return await _source_changed("文件已不在库中", repo, review, media, other)
    owner = await repo.get_library(media.library_id)  # (fork, Q505) 处理完会接着排整理
    if action is not DuplicateAction.KEEP_OLD and owner is not None and owner.auto_organize:
        refuse_unattended_organize()
    since = datetime.now(UTC)  # (fork)
    duplicates = await find_duplicates(repo, media, metadata)
    if not duplicates:
        return await _source_changed("已无重复", repo, review, media, other)
    first = duplicates[0]
    assert first.id is not None
    if (
        other is None
        or other.id not in {d.id for d in duplicates}
        or metadata.id != review.metadata_id
        or review.media_file_id != media.id
    ):
        try:
            refreshed = await repo.hold_duplicate(media.id, first.id, metadata.id, media.path, first.path, since=since)
        except DuplicateAlreadyResolved:  # (fork)
            current = await repo.get_duplicate_review(review.id)
            return await _conflict("该项已处理", repo, current or review, media, first)
        return await _conflict("情况已变化, 请重新确认", repo, refreshed, media, first)
    assert other.id is not None
    # 动手前核对留下的那一份还在磁盘上: 数据库里有行不等于文件还在 (被外部删除 / 挪走 / 盘离线),
    # 此时按「替换」把另一份移进回收目录会让影片一份都不剩. 不改审核记录, 等文件回来或人工处理后再决定.
    survivor, survivor_name = (
        (other, "库里已有的文件") if action is DuplicateAction.KEEP_OLD else (media, "被拦下的文件")
    )
    if await asyncio.to_thread(existing_disk_path, survivor.path) is None:
        return await _conflict(
            f"{survivor_name}已不在磁盘上, 未做任何改动: {survivor.path}", repo, review, media, other
        )
    media_id, media_library_id = media.id, media.library_id

    media_extensions = frozenset(config.hot.watcher.media_extensions) or MEDIA_EXTENSIONS
    queue_organize = True
    scrape_task_ids: list[int] = []
    batch = TrashBatch.start(TrashBatchKind.DUPLICATE)
    moved: list[tuple[Path, Path]] = []  # (fork) 恢复删掉的文件记录时照它搬回
    match action:
        case DuplicateAction.REPLACE:
            library = await repo.get_library(other.library_id)
            if library is None:
                raise HTTPException(status_code=404, detail="媒体库不存在")
            try:
                trashed = await trash_media_file(
                    repo,
                    other,
                    library,
                    batch,
                    media_extensions=media_extensions,
                    number=metadata.number,
                    moved=moved,
                )
            except OSError as exc:
                raise HTTPException(status_code=500, detail=f"移入回收目录失败: {exc}") from exc
            done = DuplicateOutcome(review_id, DuplicateResolution.REPLACE, "替换", other_path=str(trashed))
            removed = await repo.delete_media_file(other.id, moved=moved, duplicate=done)  # (fork) 审核项同一条记录
            await recheck_after_removal(repo, config.hot.video_info, removed)
            finish_trash()
            resolved = await repo.get_duplicate_review(review_id)
            other = None
        case DuplicateAction.KEEP_OLD:
            library = await repo.get_library(media.library_id)
            if library is None:
                raise HTTPException(status_code=404, detail="媒体库不存在")
            try:
                trashed = await trash_media_file(
                    repo,
                    media,
                    library,
                    batch,
                    media_extensions=media_extensions,
                    number=metadata.number,
                    moved=moved,
                )
            except OSError as exc:
                raise HTTPException(status_code=500, detail=f"移入回收目录失败: {exc}") from exc
            done = DuplicateOutcome(review_id, DuplicateResolution.KEEP_OLD, "保留旧的", path=str(trashed))
            removed = await repo.delete_media_file(media.id, moved=moved, duplicate=done)  # (fork) 审核项同一条记录
            await recheck_after_removal(repo, config.hot.video_info, removed)
            finish_trash()
            resolved = await repo.get_duplicate_review(review_id)
            queue_organize = False
            media = None
        case DuplicateAction.KEEP_BOTH:
            approved = [d.id for d in duplicates if d.id is not None]
            resolved = await repo.resolve_duplicate(  # (fork) 进修改记录, 可退回待处理; 已排上的整理不撤
                review_id, DuplicateResolution.KEEP_BOTH, approved, record=f"重复审核 (两个都留): {metadata.number}"
            )
        case DuplicateAction.DIFFERENT_FILMS:
            year = await _split_year(repo, media, other, req_year)
            if year is None:
                return await _conflict(_NEED_YEAR, repo, review, media, other)
            # 先定审核结论, 再建兄弟条目、改绑定、排任务: 任务只在结论定下之后才存在 (worker 可能立刻认领).
            # 拆分任一步失败时连审核项一起撤回成待处理 (见 ``_Split.undo``).
            resolved = await repo.resolve_duplicate(review_id, DuplicateResolution.DIFFERENT_FILMS)
            if resolved is None:
                raise HTTPException(status_code=404, detail="待确认项不存在")
            split = await _split_into_siblings(repo, review, media, other, metadata, year)
            scrape_task_ids = split.task_ids
            # 整理等刮削完成: 库开自动整理时由刮削的后继接上, 这里不抢在刮削之前入队.
            queue_organize = False
    if resolved is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")

    task_ids: list[int] = []
    organize_manual = False
    if queue_organize:
        # 整理只由用户本人发起 (Q130): 所在库开了自动整理才接着排, 否则只提示用户自己发起.
        library = await repo.get_library(media_library_id)
        organize_manual = library is None or not library.auto_organize
    if queue_organize and not organize_manual:
        for task, _reused in await repo.enqueue_organize(
            OrganizePayload(library_id=media_library_id, media_file_ids=[media_id]),
            group_id=review.group_id,  # 放行后的整理回到拦下它的那一组
        ):
            assert task.id is not None
            task_ids.append(task.id)
    logger.info(
        "duplicate review resolved",
        review_id=review_id,
        action=str(action),
        organize_tasks=task_ids,
        organize_manual=organize_manual,
        scrape_tasks=scrape_task_ids,
    )
    item = await asyncio.to_thread(
        _item,
        resolved,
        number=metadata.number,
        title=metadata.title,
        content_type=metadata.content_type,
        media=media,
        other=other,
        libraries=await _libraries(repo),
    )
    return DuplicateResolveResponse(
        review=item, organize_task_ids=task_ids, scrape_task_ids=scrape_task_ids, organize_manual=organize_manual
    )


@router.post(
    "/{review_id}/resolve",
    response_model=DuplicateResolveResponse,
    responses={409: {"model": DuplicateMismatchResponse, "description": "待确认项已过期, 已无重复, 或需要指定年份"}},
)
async def resolve_duplicate_review(
    review_id: int, req: DuplicateResolveRequest, repo: RepoDep, runtime: RuntimeDep, config: ConfigDep
) -> DuplicateResolveResponse | JSONResponse:
    """人工决定被拦下的文件与库里已有文件的去留.

    ``replace`` 把已有文件移入其库根的 ``.amane_trash``, 被拦下的文件入队整理; ``keep_old`` 把被拦下的文件移入
    它的库根的 ``.amane_trash``; ``keep_both`` 记下批准并入队整理; ``different_films`` 认定两个文件是同号的两部片:
    被拦下的文件重新绑定同号的另一个条目 (没有就新建; 年份取请求的 ``year``, 没给取它旁边 Amane 写的 NFO 的年份, 都没有返回 409), 两个文件都入队重新刮削, 被拦下的文件的整理由刮削成功后的自动整理接上. 移入回收目录的视频带配套的外挂字幕, 文件行随之删除;
    视频所在的番号文件夹 (目录名以番号开头, 且其中没有别的视频与文件行) 连同其中的 NFO、图片等整个移入回收目录,
    其父目录因此变空则一并删除.
    只有文件所在的库开了自动整理才接着排整理 (整理只由用户本人发起); 没开时不排, 响应里提示用户自己发起.

    处理前先核对现状: 记录须待确认, 两份文件仍在库且在磁盘上, 且仍互为重复, 不符返回 409 (已无重复时记为
    ``source_changed``). 与涉及的库的整理 / 删除任务互斥: 等锁至多 ``_LOCK_WAIT_SECONDS``, 仍被占用返回 409.
    """
    review = await repo.get_duplicate_review(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="待确认项不存在")
    ids = [i for i in (review.media_file_id, review.other_media_file_id) if i is not None]
    library_ids = sorted({f.library_id for f in await repo.list_media_files(ids=ids, limit=None)})
    locks = [await runtime.library_locks.get(library_id) for library_id in library_ids]
    async with AsyncExitStack() as stack:
        for lock in locks:
            # 连续处理多条时, 上一条入队的单文件整理会短暂持锁: 稍等而不是立刻 409.
            try:
                await asyncio.wait_for(lock.acquire(), timeout=_LOCK_WAIT_SECONDS)
            except TimeoutError:
                raise HTTPException(status_code=409, detail="该库有整理或删除任务正在执行, 请稍后重试") from None
            stack.callback(lock.release)
        return await _resolve_locked(review_id, req.action, repo, config, req.year)
