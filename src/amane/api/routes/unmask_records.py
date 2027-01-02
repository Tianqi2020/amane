"""打码 (和谐) 还原的依据与人工审定: 列出当前还原记录, 逐处填字 / 保留打码 / 某类不补, 判定写进第二层后重刮生效."""

import asyncio
from collections.abc import Mapping, Sequence
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...aggregate.reconcile import base_site
from ...aggregate.unmask import (
    SourceGrade,
    UnmaskMethod,
    UnmaskSpan,
    UnmaskStatus,
    is_plain_fill,
    original_sha256,
    shown_scores,
)
from ...aggregate.unmask_tags import TagRestoreItem
from ...aggregate.unmask_word import WordDecision, fill_for, word_key
from ...db.models import Metadata, SortOrder, UnmaskDecision, UnmaskRecord
from ...db.repos import UnmaskDecisionInput, UnmaskRecordRow
from ...db.repos.unmask import UnmaskSpanRow, source_payload_sha256
from ...db.review_sort import UnmaskSortField
from ...enums import MetadataField, UnmaskDecisionAction
from ...handlers.models import CacheKind, ScrapePart, ScrapePayload
from ...handlers.scrape import pick_bound_file
from ..deps import ConfigDep, RepoDep
from ..models.unmask_records import (
    UnmaskDecisionRequestItem,
    UnmaskDecisionView,
    UnmaskGroup,
    UnmaskGroupFilm,
    UnmaskGroupFilmState,
    UnmaskGroupListResponse,
    UnmaskGroupResolveRequest,
    UnmaskGroupResolveResponse,
    UnmaskRecordItem,
    UnmaskRecordListResponse,
    UnmaskResolveRequest,
    UnmaskResolveResponse,
    UnmaskSpanRef,
    UnmaskTagSourceCount,
    UnmaskTagSourcesResponse,
    UnmaskWordDecisionView,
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
    by_meta = await repo.list_unmask_decisions_many([row.record.metadata_id for row in rows])  # (fork) 批量读
    return [_item(row.record, row.number, row.title, by_meta.get(row.record.metadata_id, [])) for row in rows]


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
    unanswered: bool = False,  # (fork) 只看主模型没作答、留给用户定的 (minor 类)
) -> UnmaskRecordListResponse:
    rows, total = await repo.page_unmask_records(
        pending_only=pending_only,
        field=field,
        metadata_id=metadata_id,
        offset=offset,
        limit=limit,
        sort=sort,
        order=order,
        unanswered=unanswered,
    )
    return UnmaskRecordListResponse(items=await _items(repo, rows), total=total)


WORD_GROUP_PREFIX = "word:"
"""(fork) 按候选整词归的组 (全库同一打码) 的组标识前缀."""


def _group_key(span: UnmaskSpan) -> str | None:
    """这一处归哪一组: 有全库同一打码的键的按整词归 (不论现在怎么定的); 其余收待审的与人工定过的 (定过的只在「显示已定的组」里列, 可撤销),
    按打码字 + 候选写法归."""
    key = word_key(span)
    if key is not None:
        return WORD_GROUP_PREFIX + key
    if (span.status is UnmaskStatus.REVIEW or span.method is UnmaskMethod.MANUAL) and span.options:  # (fork, Q592)
        return span.masked + "|" + "/".join(sorted(span.options))
    return None


def _state(span: UnmaskSpan) -> UnmaskGroupFilmState:
    if span.status is UnmaskStatus.REVIEW:
        return UnmaskGroupFilmState.PENDING
    if span.method is UnmaskMethod.MANUAL:
        return UnmaskGroupFilmState.WORD_MANUAL if span.by_word else UnmaskGroupFilmState.FILM_MANUAL
    return UnmaskGroupFilmState.LLM


type _Members = list[tuple[UnmaskSpanRow, UnmaskSpan]]


def _as_decided(span: UnmaskSpan, own: UnmaskDecision | None, by_word: WordDecision | None) -> UnmaskSpan:
    """记录是上次刮削写的: 之后定下、还在排队重刮的判定先套上, 不然刚定完的处仍算待审. 先单部、后全库, 与刮削同一先后."""
    if own is not None:
        action, fill = own.action, own.fill
    elif by_word is not None and _state(span) is not UnmaskGroupFilmState.FILM_MANUAL:
        action = by_word.action
        fill = fill_for(span, by_word.word) if by_word.word is not None else None
    else:
        return span
    if action is UnmaskDecisionAction.FILL and fill is None:
        return span
    filled = action is UnmaskDecisionAction.FILL
    return span.model_copy(
        update={
            "status": UnmaskStatus.APPLIED if filled else UnmaskStatus.KEPT,
            "fill": fill if filled else None,
            "method": UnmaskMethod.MANUAL,
            "by_word": own is None,
        }
    )


def _collect_groups(
    rows: Sequence[UnmaskSpanRow], decisions: Sequence[UnmaskDecision], word_decisions: Mapping[str, WordDecision]
) -> dict[str, _Members]:
    own = {(d.metadata_id, d.field, d.original_sha256[:16], d.start, d.masked): d for d in decisions}
    groups: dict[str, _Members] = {}
    for row in rows:
        for raw in row.spans:
            span = UnmaskSpan.model_validate(raw)
            key = _group_key(span)
            if key is None:
                continue
            word = word_key(span)
            decided = _as_decided(
                span,
                own.get((row.metadata_id, row.field, row.original_hash, span.start, span.masked)),
                word_decisions.get(word) if word is not None else None,
            )
            if word is None and decided.status is not UnmaskStatus.REVIEW and decided.method is not UnmaskMethod.MANUAL:
                continue  # 没有整词的组只列待审的和人工定过的
            groups.setdefault(key, []).append((row, decided))
    return groups


async def _group_spans(repo: RepoDep, word_decisions: Mapping[str, WordDecision]) -> dict[str, _Members]:
    """标题 / 系列 / 简介的当前记录里各组的处 (见 ``_group_key``)."""
    # (fork) 一次读全 (翻页每页都重排、重数一遍), 归组和校验放到线程里
    rows = await repo.list_unmask_span_rows(tags=False)
    return await asyncio.to_thread(_collect_groups, rows, await repo.list_current_text_decisions(), word_decisions)


@router.get("/groups")
async def list_unmask_groups(repo: RepoDep, include_decided: bool = False) -> UnmaskGroupListResponse:
    """打码处归组 (待审多的在前): 一组一个操作, 见 ``POST /groups/resolve``. 默认只列还有待审处的组;
    ``include_decided`` 时也列已全部定下的整词组 (改判用)."""
    word_decisions = await repo.list_unmask_word_decisions()
    groups = await _group_spans(repo, word_decisions)
    items = await asyncio.to_thread(_group_items, groups, word_decisions, include_decided)  # (fork)
    return UnmaskGroupListResponse(items=items, total=len(items))


def _group_items(
    groups: dict[str, _Members], word_decisions: Mapping[str, WordDecision], include_decided: bool
) -> list[UnmaskGroup]:
    items: list[UnmaskGroup] = []
    for key, members in groups.items():
        pending = sum(1 for _r, s in members if s.status is UnmaskStatus.REVIEW)
        if not pending and not include_decided:
            continue
        first = members[0][1]
        suggestions = [s.suggestion for _r, s in members if s.suggestion]
        # 同一部片里可能一处待审、一处已定: 按怎么定的分开列
        films: dict[tuple[int, UnmaskGroupFilmState, str | None], UnmaskGroupFilm] = {}
        for row, span in members:
            state = _state(span)
            fill = span.fill if span.status is UnmaskStatus.APPLIED else None
            scores = shown_scores(span)
            film = films.get((row.metadata_id, state, fill))
            ref = UnmaskSpanRef(record_id=row.record_id, start=span.start)  # (fork)
            if film is not None:
                film.count += 1
                film.spans.append(ref)
                if scores:
                    film.scores.append(scores)
                    film.score_models.append(span.model)
                continue
            films[row.metadata_id, state, fill] = UnmaskGroupFilm(
                metadata_id=row.metadata_id,
                number=row.number,
                record_id=row.record_id,
                state=state,
                fill=fill,
                title=row.title,
                scores=[scores] if scores else [],
                spans=[ref],
                score_models=[span.model] if scores else [],
            )
        decision = (
            word_decisions.get(key.removeprefix(WORD_GROUP_PREFIX)) if key.startswith(WORD_GROUP_PREFIX) else None
        )
        items.append(
            UnmaskGroup(
                key=key,
                masked=first.masked,
                options=list(first.options),
                words=list(first.words) if key.startswith(WORD_GROUP_PREFIX) else [],
                suggestion=max(set(suggestions), key=suggestions.count) if suggestions else None,
                reasons=sorted({s.reason for _r, s in members if s.reason and s.status is UnmaskStatus.REVIEW}),
                count=len(members),
                pending=pending,
                word_decision=UnmaskWordDecisionView(action=decision.action, word=decision.word)
                if decision is not None
                else None,
                films=sorted(films.values(), key=lambda f: f.number),
                sample_contexts=list(dict.fromkeys(s.context for _r, s in members))[:3],
            )
        )
    items.sort(key=lambda g: (-g.pending, -g.count, g.key))
    return items


@router.post("/groups/resolve")
async def resolve_unmask_group(req: UnmaskGroupResolveRequest, repo: RepoDep) -> UnmaskGroupResolveResponse:
    """一组一次判定, 三种范围 (见 ``UnmaskGroupResolveRequest.scope``):

    - ``state``: 现在是某一种定法的处 (待审、大模型判过…) 写单部人工判定, 同一部片里别的处不动;
    - ``films``: 勾选的几部里这一组的每一处写单部人工判定 (第二层, 只追加, 与逐条判定同一路径), 优先于全库判定;
    - ``all``: 按整词归的组写全库人工判定 (``unmask_word_decisions``), 组里没单独定过的片各排一次刮削, 以后新进的片也照它;
      按打码字归的组 (没有整词) 仍是给每个待审处写单部判定.

    ``fill`` 必须是组的候选写法之一; ``action`` 为空是撤销 (回到自动判定)."""
    members = (await _group_spans(repo, await repo.list_unmask_word_decisions())).get(req.key)
    if not members:
        raise HTTPException(status_code=404, detail="这一组已经定过了或记录变了, 请刷新")
    first = members[0][1]
    if req.action is UnmaskDecisionAction.FILL and req.fill not in first.options:
        raise HTTPException(status_code=422, detail="填的字必须是这一组的候选写法之一")
    if req.action in (UnmaskDecisionAction.SKIP_CATEGORY, UnmaskDecisionAction.APPLY_CATEGORY):
        raise HTTPException(status_code=422, detail="「这类不补」「补上这类」只用于标签")
    if req.scope == "all" and req.key.startswith(WORD_GROUP_PREFIX):
        return await _resolve_word(req, repo, members)
    if not req.spans:  # (fork)
        raise HTTPException(status_code=422, detail="要带上看到的那几处 (spans)")
    seen = {(ref.record_id, ref.start) for ref in req.spans}
    # (fork) 勾选影片时, 看到的是整组 (含没勾的片): 拿过滤前的整组比; 另两种范围看到的就是那一块
    compare = {(row.record_id, span.start) for row, span in members}
    if req.scope == "films":
        chosen = set(req.metadata_ids)
        members = [(row, span) for row, span in members if row.metadata_id in chosen]
        if not members:
            raise HTTPException(status_code=422, detail="勾选的影片不在这一组里")
    elif req.scope == "state":
        members = [(row, span) for row, span in members if _state(span) is req.state]
        if not members:
            raise HTTPException(status_code=422, detail="这一块已经没有打码处了, 请刷新")
    else:
        members = [(row, span) for row, span in members if span.status is UnmaskStatus.REVIEW]
        if req.action is None or not members:
            raise HTTPException(status_code=422, detail="这一组没有待审的处可以整组定")
    # (fork) 看到的清单与现算的对不上就整批不动: 有一处已被重刮换掉或不再是那一块, 用户看到的已经不是现状
    if req.scope != "films":
        compare = {(row.record_id, span.start) for row, span in members}
    if seen - compare:
        raise HTTPException(status_code=409, detail="看到的那几处已经变了, 请刷新")
    members = [(row, span) for row, span in members if (row.record_id, span.start) in seen]
    by_record: dict[int, list[UnmaskSpan]] = {}
    for row, span in members:
        by_record.setdefault(row.record_id, []).append(span)
    spans_done = 0
    failed: dict[int, str] = {}
    done_records = 0
    for record_id, spans in by_record.items():
        decisions = [
            UnmaskDecisionRequestItem(
                start=span.start, masked=span.masked, action=req.action, fill=_fill(span, req, first), note=req.note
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
    logger.info(
        "unmask group resolved",
        key=req.key,
        scope=req.scope,
        state=str(req.state) if req.state is not None else None,
        records=done_records,
        spans=spans_done,
        failed=len(failed),
    )
    return UnmaskGroupResolveResponse(records=done_records, spans=spans_done, failed=failed)


def _fill(span: UnmaskSpan, req: UnmaskGroupResolveRequest, first: UnmaskSpan) -> str | None:
    """组里某一处要填的字: 按整词归的组按选中的整词取这一处自己的候选 (各处打码的位置可能不同); 其余就是 ``fill``."""
    if req.action is not UnmaskDecisionAction.FILL or req.fill is None:
        return None
    if first.words and span.words:
        return fill_for(span, first.words[first.options.index(req.fill)]) or req.fill
    return req.fill


async def _resolve_word(req: UnmaskGroupResolveRequest, repo: RepoDep, members: _Members) -> UnmaskGroupResolveResponse:
    """(fork) 整词组的「这一组全部」: 写 / 撤销全库人工判定, 组里没单独定过的片各排一次刮削 (单部判定优先, 不受影响)."""
    first = members[0][1]
    key = req.key.removeprefix(WORD_GROUP_PREFIX)
    word = first.words[first.options.index(req.fill)] if req.action is UnmaskDecisionAction.FILL and req.fill else None
    changed = await repo.record_unmask_word_decision(key, req.action, word, req.note)
    affected = [(row, span) for row, span in members if _state(span) is not UnmaskGroupFilmState.FILM_MANUAL]
    films = list(dict.fromkeys(row.metadata_id for row, _span in affected))
    queued = await _rescrape_many(repo, films) if changed and req.rescrape else 0
    logger.info(
        "unmask word decision recorded",
        key=key,
        action=str(req.action) if req.action is not None else None,
        word=word,
        changed=changed,
        films=len(films),
        rescrape_tasks=queued,
    )
    return UnmaskGroupResolveResponse(
        records=len(films) if changed else 0, spans=len(affected) if changed else 0, failed={}
    )


def _tag_source_counts(rows: Sequence[UnmaskSpanRow]) -> tuple[dict[str, set[int]], dict[str, int]]:
    """单站类别按来源: (来源 → 影片, 来源 → 类别数)."""
    titles: dict[str, set[int]] = {}
    categories: dict[str, int] = {}
    for row in rows:
        for span in row.spans:
            item = TagRestoreItem.model_validate(span)
            if item.grade is not SourceGrade.ARCHIVE_SINGLE or item.manual:
                continue
            for source in {base_site(key) for key in item.sources}:
                titles.setdefault(source, set()).add(row.metadata_id)
                categories[source] = categories.get(source, 0) + 1
    return titles, categories


@router.get("/tag-sources")
async def unmask_tag_sources(repo: RepoDep, config: ConfigDep) -> UnmaskTagSourcesResponse:
    """类别里只有一个收录站给的 (``archive_single``, 没补、待审), 按那个来源统计部数与类别数; 用来决定要不要把这个来源整个排除."""
    rows = await repo.list_unmask_span_rows(tags=True)  # (fork) 一次读全, 校验放到线程里
    titles, categories = await asyncio.to_thread(_tag_source_counts, rows)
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
    填的字要与打码字等长、不含打码字. 标签只能「这类不补」「补上这类」或撤销人工判定.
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
        tag_actions = (UnmaskDecisionAction.SKIP_CATEGORY, UnmaskDecisionAction.APPLY_CATEGORY)
        if is_tags and decision.action not in (None, *tag_actions):
            raise HTTPException(status_code=422, detail="标签只能选「这类不补」「补上这类」或撤销人工判定")
        if not is_tags and decision.action in tag_actions:
            raise HTTPException(status_code=422, detail="「这类不补」「补上这类」只用于标签")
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
        [task_id] = await _submit_rescrapes(repo, [metadata])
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


async def _payload(repo: RepoDep, metadata: Metadata) -> ScrapePayload:
    """复用站点快照与译文缓存重刮这部 (旧 NFO 只兜底, 库里存的快照照常用, 不必带文件重读: 2026-12-19)."""
    assert metadata.id is not None
    bound = await pick_bound_file(repo, await repo.get_media_by_metadata_id(metadata.id))  # (fork) 同按条目重刮
    return ScrapePayload(
        number=metadata.number,
        content_type=metadata.content_type,
        media_file_id=bound.id if bound else None,
        use_cache={CacheKind.metadata, CacheKind.trans},
        variant="" if bound else metadata.variant,
        no_organize=True,
        parts={ScrapePart.metadata},  # (fork) 只重新合并文本字段, 不为它请求来源站、不重做图片
    )


async def _submit_rescrapes(repo: RepoDep, films: Sequence[Metadata]) -> list[int | None]:
    created = await repo.submit_scrape_tasks([await _payload(repo, metadata) for metadata in films])
    return [task.id for task, _ in created]


async def _rescrape_many(repo: RepoDep, metadata_ids: Sequence[int]) -> int:
    """(fork) 给几部片各排一次重刮 (同 ``_payload``); 返回排了几条."""
    found = {m.id: m for m in await repo.get_metadata_by_ids(metadata_ids)}
    films = [found[i] for i in metadata_ids if i in found]
    if not films:
        return 0
    return len(await _submit_rescrapes(repo, films))
