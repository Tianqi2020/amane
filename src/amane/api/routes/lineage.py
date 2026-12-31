"""来源追溯 (第二层): 库值来自哪个站、那个站当时被判成什么; 一键重刮可疑站; 影片详情的字段来源."""

import json
from dataclasses import asdict, dataclass
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query

from ...aggregate.disagreement import edition_group, stored_row_in_scope  # (fork) 比对记录按版次复核
from ...aggregate.edition_decision import EditionFacts, EditionTolerance, decide
from ...db.models import TaskType
from ...db.repository import Repository
from ...enum_text import site_state_text  # (fork)
from ...enums import MetadataField
from ...handlers import LineageBackfillPayload, ScrapePayload
from ...lineage import append_only as ao
from ...lineage import cast_changes as cc
from ...lineage.first_layer import snapshot_sha  # (fork)
from ...lineage.recorder import BARRED_STATES, site_state
from ...lineage.rule_changes import rule_change_statuses
from ...lineage.site_gaps import GAP_STATES, list_site_gaps
from ...lineage.store import DISAGREEMENTS, JUDGMENTS, VALUES, VERDICTS
from ...lineage.trace import TraceQuery, selfcheck, trace
from ...parsing import ContentType
from ...release_version.detect import usable_snapshots
from ...release_version.service import load_file_facts
from ...scheduler.interactive import interactive_priority
from ...sources import runtime as sources_runtime  # (fork)
from ..deps import ConfigDep, RepoDep, RuntimeDep
from ..models.lineage import (
    CastChangesQuery,
    CastChangesResponse,
    GapState,
    LineageBackfillResponse,
    LineageChooseSourceRequest,
    LineageChooseSourceResponse,
    LineageDisagreement,
    LineageFieldSource,
    LineageIssue,
    LineageMovieResponse,
    LineageRescrapeRequest,
    LineageRescrapeResponse,
    LineageSelfCheckIssue,
    LineageTraceRequest,
    LineageTraceResponse,
    LineageTraceRow,
    RuleChangeItem,
    RuleChangesResponse,
    SiteGapItem,
    SiteGapsRescrapeRequest,
    SiteGapsResponse,
)
from ..support.cast_changes import cast_change_items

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
        sources = sources_runtime.get_store()  # (fork)
        hashes = await sources.movie_snapshot_hashes() if sources is not None else None
        issues = await selfcheck(store, current, limit=req.limit, snapshot_hashes=hashes)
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
    found = await repo.list_metadata_by_numbers(list(req.suspects))  # (fork) 一次查完
    for number, sites in req.suspects.items():
        entries = found.get(number)
        if not entries:
            missing += 1
            continue
        payloads.extend(
            ScrapePayload(
                number=meta.number,
                content_type=meta.content_type,
                variant=meta.variant,
                fresh_sites=sorted({s.split(":", 1)[0] for s in sites}),
                only_sites=sorted({s.split(":", 1)[0] for s in sites}),  # (fork) 只重取点名的可疑站, 其余站用快照
                no_organize=True,
            )
            for meta in entries
        )
    tasks = await repo.create_tasks(TaskType.SCRAPE, payloads) if payloads else []
    task_ids = [t.id for t in tasks if t.id is not None]
    logger.info("lineage rescrape submitted", submitted=len(task_ids), missing=missing)
    return LineageRescrapeResponse(submitted=len(task_ids), missing=missing, task_ids=task_ids)


def _site_routes(runtime: RuntimeDep) -> dict[str, list[str]]:
    return {str(ct): [str(s) for s in sites] for ct, sites in runtime.config.hot.scraping.content_routes.items()}


@router.get("/rule-changes", response_model=RuleChangesResponse)
async def lineage_rule_changes(repo: RepoDep, runtime: RuntimeDep) -> RuleChangesResponse:
    """规则变更登记表: 每条数据规则变更还有多少对象没按新规则重跑过; 只读. 口径与局限见 ``lineage.rule_changes``."""
    statuses = await rule_change_statuses(repo, runtime.lineage_store)
    return RuleChangesResponse(
        items=[
            RuleChangeItem(
                id=s.change.id,
                title=s.change.title,
                effective_at=s.change.effective_at.isoformat(timespec="seconds"),
                commit=s.change.commit,
                subject=s.change.subject,
                rerun_task=str(s.change.rerun_task),
                note=s.change.note,
                total=s.total,
                pending=s.pending,
            )
            for s in statuses
        ]
    )


@router.get("/site-gaps", response_model=SiteGapsResponse)
async def lineage_site_gaps(
    site: str,
    repo: RepoDep,
    runtime: RuntimeDep,
    config: ConfigDep,
    states: Annotated[list[GapState] | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100_000)] = 5000,
) -> SiteGapsResponse:
    """列出「这个站这次没拿到新数据」的影片 (请求失败过 / 没有快照); 只读. 依据见 ``lineage.site_gaps``.

    (fork) 固定失败 (``state=permanent``, 重试也不会变好) 单列并写明原因; 暂时失败的兜底站失败行带下次自动重试时间 (``next_retry_at``).
    """
    wanted = states or list(GAP_STATES)
    scraping = config.hot.scraping
    gaps = await list_site_gaps(
        repo,
        runtime.lineage_store,
        site,
        routes=_site_routes(runtime),
        states=wanted,
        limit=limit + 1,
        auto_retry=scraping.rescue_auto_retry,
        retry_max=scraping.rescue_retry_max,
    )
    truncated = len(gaps) > limit
    gaps = gaps[:limit]
    counts: dict[str, int] = {}
    for gap in gaps:
        counts[gap.state] = counts.get(gap.state, 0) + 1
    return SiteGapsResponse(
        site=site, items=[SiteGapItem(**asdict(g)) for g in gaps], counts=counts, truncated=truncated
    )


@router.post("/site-gaps/rescrape", status_code=202)
async def lineage_site_gaps_rescrape(
    req: SiteGapsRescrapeRequest, repo: RepoDep, runtime: RuntimeDep
) -> LineageRescrapeResponse:
    """只补抓这个站: 对清单里的片排刮削, 只有 ``site`` 发请求 (绕过失败冷却), 其余站只用库里的快照; 不落盘、不整理.

    站点登录失效熔断期间补抓会被直接跳过; 先更新该站 Cookie 或手动重试 (``POST /config/sites/{site}/login-circuit/retry``). 账号被临时停用期间直接拒绝 (409).

    (fork) 只给程序 / 脚本用, 界面没有入口.
    """
    session = runtime.sessions.get(req.site) if runtime.sessions is not None else None
    if runtime.sessions is not None and runtime.sessions.open_accounts(req.site):
        session = None  # (fork) 多账号站: 还有账号能用就不拒绝
    elif runtime.sessions is not None and runtime.sessions.suspension(req.site) is not None:  # 到期后不再拒绝
        raise HTTPException(
            status_code=409,
            detail=f"{req.site} 账号被站点临时停用 (恢复时间前不请求, 重新导入 Cookie 无效): 等到期自动恢复",
        )
    if session is not None and session.circuit_open():
        raise HTTPException(status_code=409, detail=f"{req.site} 登录已失效 (熔断中): 先更新 Cookie 或手动重试")
    gaps = await list_site_gaps(
        repo, runtime.lineage_store, req.site, routes=_site_routes(runtime), states=req.states, limit=None
    )
    if req.numbers:
        wanted = set(req.numbers)
        gaps = [g for g in gaps if g.number in wanted]
    if req.limit is not None:
        gaps = gaps[: req.limit]
    payloads = [
        ScrapePayload(
            number=g.number,
            content_type=ContentType(g.content_type),
            variant=g.variant,
            fresh_sites=[req.site],
            only_sites=[req.site],
            no_organize=True,
        )
        for g in gaps
    ]
    tasks = await repo.create_tasks(TaskType.SCRAPE, payloads) if payloads else []
    task_ids = [t.id for t in tasks if t.id is not None]
    logger.info("site gaps rescrape submitted", site=req.site, submitted=len(task_ids))
    return LineageRescrapeResponse(submitted=len(task_ids), missing=0, task_ids=task_ids)


@router.post("/backfill", status_code=202)
async def lineage_backfill(repo: RepoDep, config: ConfigDep) -> LineageBackfillResponse:
    """提交 ``LINEAGE_BACKFILL``: 补正按组字段来源行的快照哈希, 并给存量译文补记翻译记录 (只读主库与译文缓存, 只写 ``lineage.db``).

    可取消、可重跑 (幂等). 已有同类任务在排队或运行时 409. 只经此端点入队, 只能由用户触发.
    """
    task = await repo.create_task_if_none_active(
        TaskType.LINEAGE_BACKFILL,
        LineageBackfillPayload(),
        priority=interactive_priority(config.hot, TaskType.LINEAGE_BACKFILL),
    )
    if task is None:
        raise HTTPException(status_code=409, detail="已有第二层补记任务在排队或运行")
    assert task.id is not None
    logger.info("lineage backfill submitted", task_id=task.id)
    return LineageBackfillResponse(task_id=task.id)


@router.get("/movie/{metadata_id}")
async def lineage_movie(
    metadata_id: int, repo: RepoDep, runtime: RuntimeDep, config: ConfigDep
) -> LineageMovieResponse:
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
        verdict = verdict_of.get(row["item_group"] or row["source_key"] or "")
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
                supporters=_supporters(row) if row["field"] == "actors" else [],
            )
        )
    raw = meta.raw or {}
    locked = set(meta.locked_fields or [])
    issues = []
    for name in sorted(locked):
        source = (meta.field_sources or {}).get(name)
        if not source or source == "manual":
            continue
        state = site_state(raw.get(source) or raw.get(source.split(":", 1)[0]))
        if state in BARRED_STATES:
            issues.append(
                LineageIssue(
                    kind="locked_source_barred",
                    field=name,
                    source_key=source,
                    verdict=state,
                    alternatives=_alternatives(raw, name, exclude=source),
                )
            )
    disagreements = []
    tolerance = EditionTolerance.from_settings(config.hot.video_info)
    scope = await _disagreement_scope(repo, metadata_id, raw, tolerance)
    for row in await ao.current_rows(conn, DISAGREEMENTS, key):
        majority = _loads(row["majority"])
        sites = majority.get("sites", []) if isinstance(majority, dict) else []
        values_by_site = _loads(row["values_by_site"]) or {}
        if not stored_row_in_scope(
            row["field"],
            row["chosen_source"],
            values_by_site if isinstance(values_by_site, dict) else {},
            sites,
            group_of_site=scope.group_of_site,
            demoted_sites=scope.demoted_sites,
            file_minutes=scope.file_minutes,
        ):
            continue
        disagreements.append(
            LineageDisagreement(
                field=row["field"],
                chosen_source=row["chosen_source"],
                majority=majority,
                values=values_by_site,
                candidate_sites=[s for s in sites if site_state(raw.get(s)) not in BARRED_STATES],
            )
        )
    return LineageMovieResponse(
        metadata_id=metadata_id,
        judgment=judgment,
        verdicts=verdicts,
        fields=fields,
        issues=issues,
        disagreements=disagreements,
        cast_changes=await cast_change_items(conn, await cc.list_for_movie(conn, metadata_id)),
    )


def _supporters(row: dict[str, Any]) -> list[str]:
    value = _loads(row.get("derived_from"))
    return [str(v) for v in value] if isinstance(value, list) else []


async def _titles(repo: Repository, rows: list[cc.CastChangeRow]) -> dict[int, str | None]:
    ids = [r.change.metadata_id for r in rows if r.change.metadata_id is not None]
    return {m.id: m.title for m in await repo.get_metadata_by_ids(ids) if m.id is not None}


async def _cast_page(
    repo: Repository, runtime: RuntimeDep, flt: cc.CastChangeFilter, page: int, page_size: int
) -> CastChangesResponse:
    store = runtime.lineage_store
    if store is None:
        raise HTTPException(status_code=503, detail="lineage store unavailable")
    conn = await store.connection()
    rows, total = await cc.list_all(conn, flt, page=page, page_size=page_size)
    items = await cast_change_items(conn, rows, titles=await _titles(repo, rows))
    return CastChangesResponse(items=items, total=total, page=page, page_size=page_size)


@router.get("/actor/{actor_id}/cast-changes")
async def lineage_actor_cast_changes(
    actor_id: int,
    repo: RepoDep,
    runtime: RuntimeDep,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=500)] = 50,
) -> CastChangesResponse:
    """演员详情「作品表改动」: 她被加进 / 删出 / 改名 / 改连接的片 (含改连接走掉的), 按发生时间降序; 只读."""
    return await _cast_page(repo, runtime, cc.CastChangeFilter(actor_id=actor_id), page, page_size)


@router.get("/cast-changes")
async def lineage_cast_changes(
    query: Annotated[CastChangesQuery, Query()], repo: RepoDep, runtime: RuntimeDep
) -> CastChangesResponse:
    """全库的演员表改动 (修改记录页「演员表改动」), 按发生时间降序分页; 各项筛选取交集; 只读."""
    reasons = [str(r) for r in query.reasons]
    if query.unexplained_only:
        unexplained = str(cc.Reason.UNEXPLAINED)
        if reasons and unexplained not in reasons:  # 交集为空
            return CastChangesResponse(items=[], total=0, page=query.page, page_size=query.page_size)
        reasons = [unexplained]
    flt = cc.CastChangeFilter(
        reasons=tuple(reasons),
        certainties=tuple(str(c) for c in query.certainties),
        changes=tuple(str(c) for c in query.changes),
        since=query.since,
        until=query.until,
        current_only=query.current_only,
    )
    return await _cast_page(repo, runtime, flt, query.page, query.page_size)


@dataclass(frozen=True)
class _DisagreementScope:
    group_of_site: dict[str, str]
    demoted_sites: set[str]
    file_minutes: float | None


async def _disagreement_scope(
    repo: Repository, metadata_id: int, raw: dict[str, Any], tolerance: EditionTolerance
) -> _DisagreementScope:
    """按现行快照与用户文件重算各站版次分组与降级的站 (``edition_decision.decide``), 供旧比对记录复核."""
    facts = await load_file_facts(repo, metadata_id)
    snapshots = usable_snapshots(raw)
    edition = EditionFacts(seconds=facts.seconds, height=facts.height, name=facts.name, tolerance=tolerance)
    decision = decide(snapshots, edition)
    group_of_site: dict[str, str] = {}
    demoted_sites: set[str] = set()
    for snapshot_key in snapshots:
        site = snapshot_key.split(":", 1)[0]
        if site in group_of_site:
            continue
        group_of_site[site] = edition_group(decision.kinds.get(snapshot_key))
        if snapshot_key in decision.demoted:
            demoted_sites.add(site)
    return _DisagreementScope(group_of_site, demoted_sites, facts.seconds / 60 if facts.seconds else None)


def _loads(text: str | None) -> Any:
    try:
        return json.loads(text) if text is not None else None
    except ValueError:
        return text


#: 详情页能换源的字段; 值取自站点快照.
_CHOOSABLE = frozenset(
    {"title", "plot", "studio", "publisher", "series", "release", "runtime", "tags", "actors", "directors"}
)


def snapshot_value(name: str, snapshot: dict[str, Any]) -> Any:
    """快照里这个字段的值 (演员取名字列表); 没有返回 None."""
    value = snapshot.get(name)
    if name == "actors" and isinstance(value, list):
        names = [a.get("name") if isinstance(a, dict) else a for a in value]
        return [n for n in names if n]
    return value or None


def _alternatives(raw: dict[str, Any], name: str, *, exclude: str | None = None) -> list[str]:
    return sorted(
        key
        for key, snap in raw.items()
        if key != exclude
        and site_state(snap) not in (*BARRED_STATES, "stale", "missing")
        and snapshot_value(name, snap)
    )


@router.post("/movie/{metadata_id}/choose-source")
async def lineage_choose_source(
    metadata_id: int, req: LineageChooseSourceRequest, repo: RepoDep
) -> LineageChooseSourceResponse:
    """用户给一个字段换来源站: 取该站快照里的值写入, ``field_sources`` 记这个站, 第二层记 ``decided_by=user``.

    被排除 / 定不下 / 存疑 / 旧数据的站不能当来源. 只改这一个字段, 不落盘、不整理.
    """
    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="metadata not found")
    if req.field not in _CHOOSABLE:
        raise HTTPException(status_code=422, detail="该字段不支持换源")
    snapshot = (meta.raw or {}).get(req.site)
    state = site_state(snapshot)
    if state in (*BARRED_STATES, "stale", "missing"):
        raise HTTPException(status_code=409, detail=f"该站的数据不能当来源 ({site_state_text(state)})")
    assert isinstance(snapshot, dict)
    value = snapshot_value(req.field, snapshot)
    if value is None:
        raise HTTPException(status_code=409, detail="该站没有这个字段的值")
    updated = await repo.choose_field_source(
        metadata_id,
        MetadataField(req.field),
        req.site,
        value,
        payload_sha256=await snapshot_sha(sources_runtime.get_store(), meta, req.site),
        keep_locked=req.keep_locked,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="metadata not found")
    logger.info("field source chosen by user", metadata_id=metadata_id, field=req.field, site=req.site)
    return LineageChooseSourceResponse(metadata_id=metadata_id, field=req.field, site=req.site, value=value)
