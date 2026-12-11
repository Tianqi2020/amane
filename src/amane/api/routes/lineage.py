"""来源追溯 (第二层): 库值来自哪个站、那个站当时被判成什么; 一键重刮可疑站; 影片详情的字段来源."""

import json
from dataclasses import asdict

import structlog
from fastapi import APIRouter, HTTPException

from ...db.models import TaskType
from ...handlers import ScrapePayload
from ...lineage import append_only as ao
from ...lineage.store import JUDGMENTS, VALUES, VERDICTS
from ...lineage.trace import TraceQuery, selfcheck, trace
from ..deps import RepoDep, RuntimeDep
from ..models.lineage import (
    LineageFieldSource,
    LineageMovieResponse,
    LineageRescrapeRequest,
    LineageRescrapeResponse,
    LineageSelfCheckIssue,
    LineageTraceRequest,
    LineageTraceResponse,
    LineageTraceRow,
)

logger = structlog.get_logger()

router = APIRouter(prefix="/lineage", tags=["lineage"])

_PAGE = 500


@router.post("/trace")
async def lineage_trace(req: LineageTraceRequest, repo: RepoDep, runtime: RuntimeDep) -> LineageTraceResponse:
    store = runtime.lineage_store
    if store is None:
        raise HTTPException(status_code=503, detail="lineage store unavailable")
    if req.selfcheck:
        current: list[dict] = []
        offset = 0
        while True:
            page = await repo.list_metadata_values(offset=offset, limit=_PAGE)
            if not page:
                break
            current.extend(page)
            offset += _PAGE
        issues = await selfcheck(store, current, limit=req.limit)
        return LineageTraceResponse(
            rows=[],
            by_number={},
            by_field={},
            truncated=len(issues) >= req.limit,
            suspect_sites={},
            issues=[LineageSelfCheckIssue(**asdict(i)) for i in issues],
        )
    result = await trace(
        store,
        TraceQuery(
            numbers=req.numbers,
            fields=req.fields,
            origins=req.origins,
            sites=req.sites,
            verdicts=req.verdicts,
            duration_relations=req.duration_relations,
            payload_sha256=req.payload_sha256,
            since=req.since,
            until=req.until,
            product_mismatch=req.product_mismatch,
            ever_affected=req.ever_affected,
            locked_barred=req.locked_barred,
            include_superseded=req.include_superseded,
            limit=req.limit,
        ),
    )
    return LineageTraceResponse(
        rows=[LineageTraceRow(**asdict(r)) for r in result.rows],
        by_number=result.by_number,
        by_field=result.by_field,
        truncated=result.truncated,
        suspect_sites=result.suspect_sites,
        issues=[],
    )


@router.post("/rescrape", status_code=202)
async def lineage_rescrape(req: LineageRescrapeRequest, repo: RepoDep) -> LineageRescrapeResponse:
    """对选中的片重刮: 点名的站不复用库里快照, 其余站照常用缓存. 只刮削, 不落盘、不整理 (整理只由用户本人发起)."""
    payloads: list[ScrapePayload] = []
    missing = 0
    for number, sites in req.suspects.items():
        entries = await repo.list_metadata_by_number(number)
        if not entries:
            missing += 1
            continue
        payloads.extend(
            ScrapePayload(
                number=meta.number,
                content_type=meta.content_type,
                variant=meta.variant,
                fresh_sites=sorted({s.split(":", 1)[0] for s in sites}),
            )
            for meta in entries
        )
    tasks = await repo.create_tasks(TaskType.SCRAPE, payloads) if payloads else []
    task_ids = [t.id for t in tasks if t.id is not None]
    logger.info("lineage rescrape submitted", submitted=len(task_ids), missing=missing)
    return LineageRescrapeResponse(submitted=len(task_ids), missing=missing, task_ids=task_ids)


@router.get("/movie/{metadata_id}")
async def lineage_movie(metadata_id: int, repo: RepoDep, runtime: RuntimeDep) -> LineageMovieResponse:
    """影片详情「字段来源」: 当前判定、逐站结论和每个字段 (每张图) 的来源."""
    store = runtime.lineage_store
    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="metadata not found")
    if store is None:
        raise HTTPException(status_code=503, detail="lineage store unavailable")
    conn = await store.connection()
    key = {"number": meta.number, "variant": meta.variant or ""}
    judgments = await ao.current_rows(conn, JUDGMENTS, key)
    judgment = judgments[0] if judgments else None
    verdicts = await ao.current_rows(conn, VERDICTS, {**key, "judgment_id": judgment["id"]}) if judgment else []
    values = await ao.current_rows(conn, VALUES, key, order_by="id")
    verdict_of = {v["site_key"]: v for v in verdicts}
    fields = []
    for row in values:
        raw = row["value"]
        try:
            value = json.loads(raw) if raw is not None else None
        except ValueError:
            value = raw
        verdict = verdict_of.get(row["source_key"] or "")
        fields.append(
            LineageFieldSource(
                field=row["field"],
                item_index=row["item_index"],
                group=row["item_group"],
                value=value,
                origin=row["origin"],
                source_key=row["source_key"],
                verdict=verdict["verdict"] if verdict else None,
                basis=verdict["basis"] if verdict else None,
                locked=bool(row["locked"]),
                judged_at=judgment["created_at"] if judgment else row["created_at"],
            )
        )
    return LineageMovieResponse(metadata_id=metadata_id, judgment=judgment, verdicts=verdicts, fields=fields)
