"""打码 (和谐) 还原的依据与人工审定: 列出当前还原记录, 逐处填字 / 保留打码 / 某类不补, 判定写进第二层后重刮生效."""

from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...aggregate.reconcile import base_site
from ...aggregate.unmask import SourceGrade, UnmaskSpan, UnmaskStatus, is_plain_fill, original_sha256
from ...aggregate.unmask_tags import TagRestoreItem
from ...db.models import SortOrder, UnmaskDecision, UnmaskRecord
from ...db.repos import UnmaskDecisionInput, UnmaskRecordRow
from ...db.repos.unmask import source_payload_sha256
from ...db.review_sort import UnmaskSortField
from ...enums import MetadataField, UnmaskDecisionAction
from ...handlers.models import CacheKind, ScrapePart, ScrapePayload
from ...parsing import ContentType
from ..deps import ConfigDep, RepoDep
from ..models.unmask_records import (
    UnmaskDecisionRequestItem,
    UnmaskDecisionView,
    UnmaskGroup,
    UnmaskGroupFilm,
    UnmaskGroupListResponse,
    UnmaskGroupResolveRequest,
    UnmaskGroupResolveResponse,
    UnmaskRecordItem,
    UnmaskRecordListResponse,
    UnmaskResolveRequest,
    UnmaskResolveResponse,
    UnmaskTagSourceCount,
    UnmaskTagSourcesResponse,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/unmask-records", tags=["unmask-records"])

_NFO_SOURCE = "local_nfo"


def _item(record: UnmaskRecord, number: str, title: str | None, decisions: list[UnmaskDecision]) -> UnmaskRecordItem:
    assert record.id is not None
    is_tags = record.field is MetadataField.TAGS
    sha = "" if is_tags else original_sha256(record.original)
    return UnmaskRecordItem(
        id=record.id,
        metadata_id=record.metadata_id,
        number=number,
        title=title,
        field=record.field,
        original=record.original,
        restored=record.restored,
        pending=record.pending,
        spans=[] if is_tags else [UnmaskSpan.model_validate(span) for span in record.spans],
        tag_items=[TagRestoreItem.model_validate(span) for span in record.spans] if is_tags else [],
        decisions=[
            UnmaskDecisionView(
                start=d.start,
                masked=d.masked,
                action=d.action,
                fill=d.fill,
                decided_by=d.decided_by,
                note=d.note,
                created_at=d.created_at,
            )
            for d in decisions
            if d.field is record.field and d.original_sha256 == sha
        ],
        created_at=record.created_at,
    )


async def _items(repo: RepoDep, rows: list[UnmaskRecordRow]) -> list[UnmaskRecordItem]:
    by_meta: dict[int, list[UnmaskDecision]] = {}
    for metadata_id in dict.fromkeys(row.record.metadata_id for row in rows):
        by_meta[metadata_id] = await repo.list_unmask_decisions(metadata_id)
    return [_item(row.record, row.number, row.title, by_meta[row.record.metadata_id]) for row in rows]


@router.get("")
async def list_unmask_records(
    repo: RepoDep,
    pending_only: bool = False,
    field: MetadataField | None = None,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    sort: UnmaskSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> UnmaskRecordListResponse:
    rows, total = await repo.page_unmask_records(
        pending_only=pending_only,
        field=field,
        metadata_id=metadata_id,
        offset=offset,
        limit=limit,
        sort=sort,
        order=order,
    )
    return UnmaskRecordListResponse(items=await _items(repo, rows), total=total)


GROUP_FILMS = 8
GROUP_SCAN_PAGE = 200


def _group_key(span: UnmaskSpan) -> str:
    return span.masked + "|" + "/".join(sorted(span.options))


async def _pending_spans(repo: RepoDep) -> dict[str, list[tuple[UnmaskRecordRow, UnmaskSpan]]]:
    """所有待审的打码处 (标题 / 系列 / 简介的当前记录, 状态为待审), 按 ``_group_key`` 归组."""
    groups: dict[str, list[tuple[UnmaskRecordRow, UnmaskSpan]]] = {}
    offset = 0
    while True:
        rows, total = await repo.page_unmask_records(pending_only=True, offset=offset, limit=GROUP_SCAN_PAGE)
        for row in rows:
            if row.record.field is MetadataField.TAGS:
                continue
            for raw in row.record.spans:
                span = UnmaskSpan.model_validate(raw)
                if span.status is UnmaskStatus.REVIEW and span.options:
                    groups.setdefault(_group_key(span), []).append((row, span))
        offset += GROUP_SCAN_PAGE
        if offset >= total:
            return groups


@router.get("/groups")
async def list_unmask_groups(repo: RepoDep) -> UnmaskGroupListResponse:
    """待审的打码处按「打码字 + 候选写法」归组 (处数多的在前): 一组一个操作, 见 ``POST /groups/resolve``."""
    groups = await _pending_spans(repo)
    items: list[UnmaskGroup] = []
    for key, members in groups.items():
        first = members[0][1]
        suggestions = [s.suggestion for _r, s in members if s.suggestion]
        films: dict[int, UnmaskGroupFilm] = {}
        for row, _span in members:
            films.setdefault(
                row.record.metadata_id,
                UnmaskGroupFilm(metadata_id=row.record.metadata_id, number=row.number, record_id=row.record.id or 0),
            )
        items.append(
            UnmaskGroup(
                key=key,
                masked=first.masked,
                options=list(first.options),
                suggestion=max(set(suggestions), key=suggestions.count) if suggestions else None,
                reasons=sorted({s.reason for _r, s in members if s.reason}),
                count=len(members),
                films=list(films.values())[:GROUP_FILMS],
                sample_contexts=list(dict.fromkeys(s.context for _r, s in members))[:3],
            )
        )
    items.sort(key=lambda g: (-g.count, g.key))
    return UnmaskGroupListResponse(items=items, total=len(items))


@router.post("/groups/resolve")
async def resolve_unmask_group(req: UnmaskGroupResolveRequest, repo: RepoDep) -> UnmaskGroupResolveResponse:
    """整组一次判定: 同一组里每一处都按同一个选择写人工判定 (第二层, 只追加, 与逐条判定同一路径), 并给涉及的影片排一次刮削.

    ``fill`` 必须是组的候选写法之一."""
    members = (await _pending_spans(repo)).get(req.key)
    if not members:
        raise HTTPException(status_code=404, detail="这一组已经没有待审的处了, 请刷新")
    options = members[0][1].options
    if req.action is UnmaskDecisionAction.FILL and req.fill not in options:
        raise HTTPException(status_code=422, detail="填的字必须是这一组的候选写法之一")
    if req.action is UnmaskDecisionAction.SKIP_CATEGORY:
        raise HTTPException(status_code=422, detail="「这类不补」只用于标签")
    by_record: dict[int, list[UnmaskSpan]] = {}
    for row, span in members:
        assert row.record.id is not None
        by_record.setdefault(row.record.id, []).append(span)
    spans_done = 0
    failed: dict[int, str] = {}
    done_records = 0
    for record_id, spans in by_record.items():
        decisions = [
            UnmaskDecisionRequestItem(
                start=span.start, masked=span.masked, action=req.action, fill=req.fill, note=req.note
            )
            for span in spans
        ]
        try:
            await resolve_unmask_record(
                record_id, UnmaskResolveRequest(decisions=decisions, rescrape=req.rescrape), repo
            )
        except HTTPException as exc:
            failed[record_id] = str(exc.detail)
            continue
        done_records += 1
        spans_done += len(spans)
    logger.info("unmask group resolved", key=req.key, records=done_records, spans=spans_done, failed=len(failed))
    return UnmaskGroupResolveResponse(records=done_records, spans=spans_done, failed=failed)


@router.get("/tag-sources")
async def unmask_tag_sources(repo: RepoDep, config: ConfigDep) -> UnmaskTagSourcesResponse:
    """补回的类别里只有一个收录站给的 (``archive_single``), 按那个来源统计部数与类别数; 用来决定要不要按来源撤回."""
    titles: dict[str, set[int]] = {}
    categories: dict[str, int] = {}
    offset = 0
    while True:
        rows, total = await repo.page_unmask_records(field=MetadataField.TAGS, offset=offset, limit=200)
        for row in rows:
            for span in row.record.spans:
                item = TagRestoreItem.model_validate(span)
                if item.grade is not SourceGrade.ARCHIVE_SINGLE or item.manual:
                    continue
                for source in {base_site(key) for key in item.sources}:
                    titles.setdefault(source, set()).add(row.record.metadata_id)
                    categories[source] = categories.get(source, 0) + 1
        offset += len(rows)
        if not rows or offset >= total:
            break
    excluded = {str(site) for site in config.hot.unmask.tag_exclude_sources}
    return UnmaskTagSourcesResponse(
        items=[
            UnmaskTagSourceCount(
                source=source, titles=len(ids), categories=categories[source], excluded=source in excluded
            )
            for source, ids in sorted(titles.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ]
    )


@router.post("/{record_id}/resolve")
async def resolve_unmask_record(record_id: int, req: UnmaskResolveRequest, repo: RepoDep) -> UnmaskResolveResponse:
    """写人工判定 (第二层, 只追加) 并按需给这部片排一次刮削 (复用站点快照与译文缓存), 库值由刮削按判定重新生成.

    只能对当前有效的记录判定; 每条判定要对上记录里的一处打码 (起点与打码字) 或一个类别代码.
    填的字要与打码字等长、不含打码字. 标签只能「这类不补」或撤销人工判定.
    """
    record = await repo.get_unmask_record(record_id)
    if record is None:
        raise HTTPException(status_code=404, detail="还原记录不存在")
    if record.superseded_at is not None:
        raise HTTPException(status_code=409, detail="这条记录已被重刮取代, 请刷新后对当前记录判定")
    metadata = await repo.get_metadata(record.metadata_id)
    if metadata is None or metadata.id is None:
        raise HTTPException(status_code=404, detail="影片不存在")
    is_tags = record.field is MetadataField.TAGS
    if is_tags:
        codes = {TagRestoreItem.model_validate(span).code for span in record.spans}
        targets: dict[tuple[int, str], int] = {(-1, code): 0 for code in codes}
    else:
        targets = {}
        for span in record.spans:
            parsed = UnmaskSpan.model_validate(span)
            targets[(parsed.start, parsed.masked)] = len(parsed.masked)
    source = metadata.field_sources.get(str(record.field))
    snapshot = metadata.raw.get(source) if isinstance(source, str) else None
    payload_sha = source_payload_sha256(snapshot) if isinstance(snapshot, dict) else None
    items: list[UnmaskDecisionInput] = []
    for decision in req.decisions:
        key = (decision.start, decision.masked)
        if key not in targets:
            raise HTTPException(status_code=422, detail=f"记录里没有这一处: {decision.start} {decision.masked}")
        if is_tags and decision.action not in (None, UnmaskDecisionAction.SKIP_CATEGORY):
            raise HTTPException(status_code=422, detail="标签只能选「这类不补」或撤销人工判定")
        if not is_tags and decision.action is UnmaskDecisionAction.SKIP_CATEGORY:
            raise HTTPException(status_code=422, detail="「这类不补」只用于标签")
        if decision.action is UnmaskDecisionAction.FILL:
            assert decision.fill is not None
            if len(decision.fill) != targets[key] or not is_plain_fill(decision.fill):
                raise HTTPException(status_code=422, detail="填的字要与打码字等长, 且不能含打码字")
        items.append(
            UnmaskDecisionInput(
                field=record.field,
                original_sha256="" if is_tags else original_sha256(record.original),
                start=decision.start,
                masked=decision.masked,
                action=decision.action,
                fill=decision.fill,
                source=source if isinstance(source, str) else None,
                source_payload_sha256=payload_sha,
                note=decision.note,
            )
        )
    written, revoked = await repo.record_unmask_decisions(metadata.id, items)
    changed = len(written) + revoked
    after = await repo.list_unmask_decisions(metadata.id)
    task_id: int | None = None
    if req.rescrape and changed:
        task_id = await _rescrape(
            repo, metadata.id, metadata.number, metadata.content_type, metadata.variant, metadata.raw
        )
    logger.info(
        "unmask decisions recorded",
        record_id=record_id,
        metadata_id=metadata.id,
        field=str(record.field),
        written=changed,
        rescrape_task_id=task_id,
    )
    return UnmaskResolveResponse(
        written=changed, rescrape_task_id=task_id, item=_item(record, metadata.number, metadata.title, after)
    )


async def _rescrape(
    repo: RepoDep, metadata_id: int, number: str, content_type: ContentType, variant: str, raw: dict
) -> int | None:
    """复用站点快照与译文缓存重刮这部. 来自旧 NFO 导入的片带着文件重走导入 (复用留存的裁决), 免得按番号重刮丢掉 NFO 定下的值."""
    files = [m for m in await repo.get_media_by_metadata_id(metadata_id) if m.id is not None]
    legacy = bool(files) and _NFO_SOURCE in raw
    payload = ScrapePayload(
        number=number,
        content_type=content_type,
        media_file_id=files[0].id if files else None,
        use_cache={CacheKind.metadata, CacheKind.trans},
        legacy_nfo=legacy,
        variant="" if files else variant,
        no_organize=True,
        parts={ScrapePart.metadata},  # (fork) 只重新合并文本字段, 不为它请求来源站、不重做图片
    )
    [(task, _)] = await repo.submit_scrape_tasks([payload])
    return task.id
