"""按步骤重做刮削来历过期的影片: 步骤到任务的对应与去重. 口径见 docs/dev/data-model.md「刮削来历」."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ...db.models import MediaFile, MediaSortField, SortOrder, TaskGroupKind
from ...db.repository import Repository
from ...handlers.models import CacheKind, OrganizePayload, ScrapePart, ScrapePayload
from ...observability.provenance import ProvenanceStage, StageJudge
from ...utils.collections import unique_ids

_BOTH = {CacheKind.metadata, CacheKind.trans}

# 缓存越少, 该次刮削重做的步骤越多: 0 = 全部重爬 (含翻译与图片), 1 = 只复用站点快照 (重译), 2 = 两种缓存都用.
_STRENGTH_REQUIRED = {ProvenanceStage.AGGREGATE: 0, ProvenanceStage.TRANSLATE: 1, ProvenanceStage.IMAGES: 2}
_CACHE_BY_STAGE: dict[ProvenanceStage, set[CacheKind]] = {
    ProvenanceStage.AGGREGATE: set(),
    ProvenanceStage.TRANSLATE: {CacheKind.metadata},
    ProvenanceStage.IMAGES: set(_BOTH),
    ProvenanceStage.LEGACY_NFO: set(_BOTH),
}


# (fork) 翻译与图片两步只重做这一块 (``ScrapePayload.parts``), 不重新合并别的字段, 也不为它请求来源站; 聚合与旧 NFO 仍整部重刮.
_PARTS_BY_STAGE: dict[ProvenanceStage, set[ScrapePart]] = {
    ProvenanceStage.TRANSLATE: {ScrapePart.translation},
    ProvenanceStage.IMAGES: {ScrapePart.images},
}


@dataclass(slots=True)
class RedoOutcome:
    requested: int
    dispatched: int = 0
    already_queued: int = 0
    no_file: int = 0
    missing: int = 0
    task_ids: list[int] = field(default_factory=list)


async def stale_fingerprints(repo: Repository, judge: StageJudge, stage: ProvenanceStage) -> set[str]:
    """该步骤记过的指纹里, 哪些对应的设置与当前比算「改过」."""
    recorded = await repo.recorded_stage_values(stage.value)
    return {fingerprint for fingerprint, values in recorded.items() if judge.affecting_keys(stage, values)}


def _cache_strength(payload: dict[str, object]) -> int:
    raw = payload.get("use_cache")
    cache = {str(item) for item in raw} if isinstance(raw, list) else {str(kind) for kind in _BOTH}
    if not cache:
        return 0
    return 1 if cache == {str(CacheKind.metadata)} else 2


def _scrape_covers(stage: ProvenanceStage) -> Callable[[dict[str, object]], bool]:
    """已有的排队 / 在跑刮削是否已经包含这一步的重做."""
    if stage is ProvenanceStage.LEGACY_NFO:

        def covers_nfo(payload: dict[str, object]) -> bool:
            # 只含图片的部分重刮即使带 legacy_nfo 也不读旧 NFO (``PartsScope.reads_text``): 不算包含; 只重译读了也不重判, 同样不算.
            raw_parts = payload.get("parts")
            in_scope = not (isinstance(raw_parts, list) and raw_parts) or str(ScrapePart.metadata) in {
                str(item) for item in raw_parts
            }
            return bool(payload.get("legacy_nfo")) and in_scope

        return covers_nfo
    required = _STRENGTH_REQUIRED[stage]
    wanted = _PARTS_BY_STAGE.get(stage, set())

    def covers(payload: dict[str, object]) -> bool:
        raw_parts = payload.get("parts")
        if isinstance(raw_parts, list) and raw_parts:
            # 排队的是部分重刮: 它的范围含这一步 (元数据部分顺带重译) 才算包含.
            have = {str(item) for item in raw_parts}
            reached = {str(p) for p in wanted} | (
                {str(ScrapePart.metadata)} if stage is ProvenanceStage.TRANSLATE else set()
            )
            return bool(have & reached) and _cache_strength(payload) <= required
        return _cache_strength(payload) <= required

    return covers


async def redo_stage(repo: Repository, stage: ProvenanceStage, metadata_ids: Sequence[int]) -> RedoOutcome:
    ids = list(unique_ids(metadata_ids))
    found = {meta.id: meta for meta in await repo.get_metadata_by_ids(ids) if meta.id is not None}
    out = RedoOutcome(requested=len(ids), missing=len(ids) - len(found))
    ids = [i for i in ids if i in found]
    if not ids:
        return out
    params: dict[str, object] = {"source": "provenance_redo", "stage": stage.value, "metadata": len(ids)}
    if stage is ProvenanceStage.NFO_WRITE:
        await _redo_nfo_write(repo, ids, out, params)
        return out

    files: dict[int, MediaFile] = {}
    if stage is ProvenanceStage.LEGACY_NFO:
        # 旧 NFO 在视频旁: 取最早挂载的一个文件.
        for media in await repo.list_media_files(
            metadata_ids=ids, limit=None, sort_by=MediaSortField.CREATED_AT, order=SortOrder.ASC
        ):
            if media.metadata_id is not None and media.id is not None:
                files.setdefault(media.metadata_id, media)
        out.no_file = sum(1 for i in ids if i not in files)
        ids = [i for i in ids if i in files]
    payloads = [
        ScrapePayload(
            number=found[i].number,
            content_type=found[i].content_type,
            variant=found[i].variant,
            media_file_id=files[i].id if i in files else None,
            use_cache=set(_CACHE_BY_STAGE[stage]),
            legacy_nfo=stage is ProvenanceStage.LEGACY_NFO,
            no_organize=True,  # (fork) 来历重做不排自动整理 (整理只由用户本人发起)
            parts=set(_PARTS_BY_STAGE.get(stage, ())),  # (fork)
        )
        for i in ids
    ]
    if not payloads:
        return out
    group = await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", params)
    tasks = await repo.submit_redo_scrapes(payloads, _scrape_covers(stage), group_id=group.id)
    for task in tasks:
        if task is None:
            out.already_queued += 1
        elif task.id is not None:
            out.dispatched += 1
            out.task_ids.append(task.id)
    return out


async def _redo_nfo_write(repo: Repository, ids: list[int], out: RedoOutcome, group_params: dict[str, object]) -> None:
    """对库里的文件按当前设置重新整理: 路径没变时只重写 NFO 与资源; 库的路径模板改过则文件会随之挪动.

    设了整理去向的库里的文件还在待整理的位置 (整理会把它们挪走), 不算「库里的文件」.
    """
    libraries = {lib.id: lib for lib in await repo.list_libraries()}
    by_meta: dict[int, list[MediaFile]] = {}
    for media in await repo.list_media_files(
        metadata_ids=ids, limit=None, sort_by=MediaSortField.CREATED_AT, order=SortOrder.ASC
    ):
        library = libraries.get(media.library_id)
        if media.id is None or media.metadata_id is None or library is None or library.organize_target_id is not None:
            continue
        by_meta.setdefault(media.metadata_id, []).append(media)
    out.no_file = sum(1 for i in ids if i not in by_meta)
    covered = await repo.active_organize_file_ids([m.id for ms in by_meta.values() for m in ms if m.id is not None])
    by_library: dict[int, list[int]] = {}
    pending_meta: set[int] = set()
    for metadata_id, medias in by_meta.items():
        todo = [m for m in medias if m.id not in covered]
        if not todo:
            out.already_queued += 1
            continue
        pending_meta.add(metadata_id)
        for media in todo:
            assert media.id is not None
            by_library.setdefault(media.library_id, []).append(media.id)
    new_file_ids: set[int] = set()
    group_id = (await repo.create_task_group(TaskGroupKind.BATCH_SUBMIT, "", group_params)).id if by_library else None
    for library_id, file_ids in by_library.items():
        for task, reused in await repo.enqueue_organize(
            OrganizePayload(library_id=library_id, media_file_ids=file_ids), group_id=group_id
        ):
            if reused or task.id is None:
                continue
            out.task_ids.append(task.id)
            new_file_ids.update(int(i) for i in (task.payload or {}).get("media_file_ids", []))
    for metadata_id in pending_meta:
        if any(m.id in new_file_ids for m in by_meta[metadata_id]):
            out.dispatched += 1
        else:
            out.already_queued += 1
