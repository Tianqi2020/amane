"""(fork) 修改记录: 查、看改了什么、放回."""

import json
from datetime import datetime
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...app.runtime import AppRuntime
from ...db.models import CostarStatus, FacetKind, TaskType
from ...db.repo_types import FacetRename
from ...db.repository import Repository
from ...db.undo_models import UndoRecord
from ...handlers.models import ActorScrapePayload
from ...handlers.nfo_field_sync import nfo_sync_payload, reverse_sync_payloads
from ...handlers.rule_rerun import adopt_payload
from ...undo import RestoreBlocked, RestoreResult
from ...undo.store import is_hidden, is_secret_column
from ...utils.model import to_resp
from ..deps import RepoDep, RuntimeDep
from ..models.undo import (
    UndoColumnChange,
    UndoMissing,
    UndoRecordDetail,
    UndoRecordItem,
    UndoRecordList,
    UndoRestoreResponse,
    UndoRowChange,
    UndoSkipped,
)
from ..support.facet_sync import submit_nfo_sync
from ..support.search_text import SearchText
from ..support.task_origin import task_origins
from .facet_dedup_reviews import _BRIEF_CACHES

logger = structlog.get_logger()

router = APIRouter(prefix="/undo", tags=["undo"])

_MAX_ROWS = 200
_MAX_VALUE = 500
_LABEL_COLUMNS = ("number", "name", "title", "path", "body", "url")


_PROGRESS_KEYS = ("done", "adopted", "returned")
"""``restored_note`` 里给程序接着做用的进度: 几万行, 接口不回."""


def _item(record: UndoRecord) -> UndoRecordItem:
    item = to_resp(UndoRecordItem, record)
    if item.restored_note:
        note = json.loads(item.restored_note)
        kept = {k: v for k, v in note.items() if k not in _PROGRESS_KEYS}
        item.restored_note = json.dumps(kept, ensure_ascii=False) if kept else None  # 只有进度: 不算放回过一部分
    return item


def _text(value: Any) -> str | None:
    if value is None:
        return None
    shown = str(value)
    return shown if len(shown) <= _MAX_VALUE else shown[:_MAX_VALUE] + "…"


def _row_change(entry: dict[str, Any]) -> UndoRowChange:
    before, after = entry.get("before"), entry.get("after")
    row: dict[str, Any] = before or after or {}
    op = "insert" if before is None else "delete" if after is None else "update"
    columns: list[UndoColumnChange] = []
    for column in row:
        old = None if before is None else before.get(column)
        new = None if after is None else after.get(column)
        if old == new or (old in ("", "[]", "{}") and new is None):
            continue
        if is_secret_column(column) or is_hidden(old) or is_hidden(new):
            columns.append(UndoColumnChange(column=column, before=None, after=None, secret=True))
        else:
            columns.append(UndoColumnChange(column=column, before=_text(old), after=_text(new)))
    label = next((str(row[c]) for c in _LABEL_COLUMNS if row.get(c)), "")
    return UndoRowChange(table=entry["t"], op=op, id=str(row.get("id", "")), label=_text(label) or "", columns=columns)


async def _follow_restore(repo: Repository, runtime: AppRuntime, result: RestoreResult) -> None:
    """放回之后界面直接操作时会跟着做的事: 媒体库接上监视, 改回的名字同步进 NFO."""
    if runtime.watcher_service:
        for library_id in result.libraries_restored:
            if library := await repo.get_library(library_id):
                runtime.watcher_service.sync_library(library)
    renames = [FacetRename(kind=FacetKind(kind), old=old, new=new) for kind, old, new in result.renames]
    payload = nfo_sync_payload(renames, result.films)
    if payload is not None and await submit_nfo_sync(repo, runtime.config, [payload]):
        result.notes.append("已提交任务把改回的名字同步进 NFO")
    await _follow_reviews(repo, result)  # (fork)
    for kind, changes in result.merges_undone:  # 撤掉的合并: 同查重页的撤销
        _BRIEF_CACHES.pop(repo, None)
        if await submit_nfo_sync(repo, runtime.config, reverse_sync_payloads(FacetKind(kind), changes)):
            result.notes.append("已提交任务把改回的名字同步进 NFO")


async def _follow_reviews(repo: Repository, result: RestoreResult) -> None:
    """(fork) 审核决定退回之后, 当初决定带来的影片 / 演员资料变化也跟着重算回去 (按缓存, 不整理)."""
    costars = [(before, after) for table, before, after in result.reverted if table == "costar_records"]
    await repo.note_costar_restored(costars)
    films = {  # 不比名字: 名单里写的可能是实体展示名, 和共演记录上的来源写法不同
        after["metadata_id"]
        for before, after in costars
        if before["status"] == CostarStatus.ADOPTED.name and after["status"] != before["status"]
    }
    for metadata_id in sorted(films):
        meta = await repo.get_metadata(metadata_id)
        if meta is not None and not await repo.has_queued_offline_scrape(meta.number, meta.variant or ""):
            await repo.create_task(task_type=TaskType.SCRAPE, payload=adopt_payload(meta))
    actors = {after["actor_id"] for table, _, after in result.reverted if table == "actor_identity_records"}
    for actor_id in sorted(actors):  # 撤掉「是同一人」: 按缓存重算演员资料
        # recheck=1: 重算完连带重核同片的演员一层 (同一演员不同时刮由调度保证)
        payload = ActorScrapePayload(actor_id=actor_id, offline=True, sync_nfo=True, recheck=1)
        await repo.create_task(task_type=TaskType.ACTOR_SCRAPE, payload=payload)


def _restore_response(result: RestoreResult) -> UndoRestoreResponse:
    return UndoRestoreResponse(
        already=result.already,
        restored=result.restored,
        missing=[UndoMissing(table=m["table"], id=str(m["id"]), reason=m["reason"]) for m in result.missing],
        skipped=[
            UndoSkipped(table=s["table"], id=str(s["id"]), column=s["column"], reason=s["reason"])
            for s in result.skipped
        ],
        notes=result.notes,
        record_id=result.record_id,
    )


@router.get("")
async def list_undo_records(
    repo: RepoDep,
    kind: str | None = None,
    q: SearchText = None,
    entity: str | None = None,
    entity_id: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    restored: bool | None = None,
    batch: str | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> UndoRecordList:
    rows, total = await repo.list_undo_records(
        kind=kind,
        query=q,
        entity=entity,
        entity_id=entity_id,
        since=since,
        until=until,
        restored=restored,
        batch=batch,
        offset=offset,
        limit=limit,
    )
    _, size = await repo.undo_usage()
    items = [_item(row) for row in rows]
    origins = await task_origins(repo, [item.origin for item in items])
    for item in items:
        item.origin = origins.get(item.origin, item.origin)
    return UndoRecordList(items=items, total=total, total_bytes=size)


@router.get("/{record_id}")
async def get_undo_record(record_id: int, repo: RepoDep) -> UndoRecordDetail:
    found = await repo.get_undo_record(record_id)
    if found is None:
        raise HTTPException(status_code=404, detail="没有这条记录")
    record, body = found
    entries = (body or {}).get("entries", [])
    item = _item(record)
    item.origin = (await task_origins(repo, [item.origin])).get(item.origin, item.origin)
    return UndoRecordDetail(
        **item.model_dump(),
        changes=[_row_change(entry) for entry in entries[:_MAX_ROWS]],
        truncated=len(entries) > _MAX_ROWS,
        archive_missing=body is None,
    )


@router.post("/{record_id}/restore")
async def restore_undo_record(record_id: int, repo: RepoDep, runtime: RuntimeDep) -> UndoRestoreResponse:
    try:
        result = await repo.restore_undo_with_group(record_id)  # (fork)
    except RestoreBlocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="没有这条记录")
    await _follow_restore(repo, runtime, result)
    logger.info(
        "undo record restored",
        record_id=record_id,
        restored=result.restored,
        missing=len(result.missing),
        skipped=len(result.skipped),
        already=result.already,
    )
    return _restore_response(result)


@router.post("/batch/{batch}/restore")
async def restore_undo_batch(batch: str, repo: RepoDep, runtime: RuntimeDep) -> UndoRestoreResponse:
    result = await repo.restore_undo_batch(batch)
    if result is None:
        raise HTTPException(status_code=404, detail="没有这个批次")
    await _follow_restore(repo, runtime, result)
    logger.info("undo batch restored", batch=batch, restored=result.restored, missing=len(result.missing))
    return _restore_response(result)
