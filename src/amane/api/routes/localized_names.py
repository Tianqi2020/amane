"""名称中文版 (fork): 查中文版、手动改、排生成任务、覆盖率. 业务见 ``amane.localized_names``."""

from datetime import UTC, datetime

import structlog
from fastapi import APIRouter, HTTPException, Request

from ...db.localized_name_models import LocalizedName, LocalizedNameStatus, NameOrigin
from ...db.models import TaskType
from ...enums import NameKind
from ...handlers.models import ActorScrapePayload, CacheKind, NameLocalizePayload
from ...handlers.name_localize import NAME_LOCALIZE_PRIORITY, enabled_kinds
from ...localized_names.records import record_changes, record_removed
from ...scheduler.interactive import interactive_priority
from ...utils.model import to_resp
from ..deps import ConfigDep, RepoDep
from ..human_only import require_approval  # (fork)
from ..models.localized_names import (
    LocalizedNameGenerateRequest,
    LocalizedNameItem,
    LocalizedNameKindStats,
    LocalizedNameLookupRequest,
    LocalizedNameManualRequest,
    LocalizedNameMap,
    LocalizedNameStats,
)
from ..models.tasks import TaskResponse

logger = structlog.get_logger()

router = APIRouter(prefix="/localized-names", tags=["localized-names"])

_MAP_KINDS = (NameKind.ACTOR, NameKind.SERIES, NameKind.STUDIO, NameKind.PUBLISHER)
_WIKI_SITES = ["wikipedia", "wikidata"]


def _item(row: LocalizedName) -> LocalizedNameItem:
    return LocalizedNameItem(value=row.value, origin=row.origin, status=row.status)


@router.get("/map")
async def localized_name_map(repo: RepoDep, config: ConfigDep) -> LocalizedNameMap:
    """演员 / 系列 / 片商 / 厂牌的全部中文版 (界面一次取齐, 按原名查); 片名多, 另用 ``/lookup`` 按需取. 未启用时为空."""
    cfg = config.hot.name_zh
    out = LocalizedNameMap(target=str(cfg.target))
    if not cfg.enabled:
        return out
    for kind in _MAP_KINDS:
        rows = await repo.localized_names(kind, str(cfg.target))
        out.items[kind] = {name: _item(row) for name, row in rows.items()}
    return out


@router.post("/lookup")
async def lookup_localized_names(req: LocalizedNameLookupRequest, repo: RepoDep, config: ConfigDep) -> LocalizedNameMap:
    cfg = config.hot.name_zh
    out = LocalizedNameMap(target=str(cfg.target))
    if cfg.enabled and req.names:
        rows = await repo.localized_names(req.kind, str(cfg.target), req.names)
        out.items[req.kind] = {name: _item(row) for name, row in rows.items()}
    return out


@router.put("")
async def set_localized_name(req: LocalizedNameManualRequest, repo: RepoDep, config: ConfigDep) -> LocalizedNameMap:
    """手动中文版 (最高优先, 生成任务不改它); ``value`` 为空时撤销手动并按规则 / 机翻重新生成这一个名字."""
    cfg = config.hot.name_zh
    target = str(cfg.target)
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="原名不能为空")
    value = (req.value or "").strip()
    if value:
        changed = await repo.save_localized_names(
            [
                LocalizedName(
                    kind=req.kind,
                    source_key="",
                    source_text=name,
                    target=target,
                    value=value,
                    origin=NameOrigin.MANUAL,
                    status=LocalizedNameStatus.OK,
                    evidence={"set_at": datetime.now(UTC).isoformat(timespec="seconds")},
                )
            ]
        )
        await record_changes(changed, source="manual", decided_by="user")
    else:
        removed = await repo.delete_localized_name(req.kind, name, target)
        if removed is not None:
            await record_removed(removed, source="manual")
        await repo.create_task(
            TaskType.NAME_LOCALIZE,
            NameLocalizePayload(kinds=[req.kind], names=[name], machine=True),
            priority=interactive_priority(config.hot, TaskType.NAME_LOCALIZE),
        )
    rows = await repo.localized_names(req.kind, target, [name])
    return LocalizedNameMap(target=target, items={req.kind: {n: _item(r) for n, r in rows.items()}})


@router.post("/generate")
async def generate_localized_names(req: LocalizedNameGenerateRequest, repo: RepoDep, config: ConfigDep) -> TaskResponse:
    """排一条生成任务 (不重复排: 已有在排队 / 在跑的返回 409)."""
    if not config.hot.name_zh.enabled:
        raise HTTPException(status_code=409, detail="名称中文版没有启用")
    task = await repo.create_task_if_none_active(
        TaskType.NAME_LOCALIZE,
        NameLocalizePayload(kinds=req.kinds, machine=req.machine),
        priority=NAME_LOCALIZE_PRIORITY,
    )
    if task is None:
        raise HTTPException(status_code=409, detail="已有生成任务在排队或运行")
    return to_resp(TaskResponse, task)


@router.get("/stats")
async def localized_name_stats(repo: RepoDep, config: ConfigDep) -> LocalizedNameStats:
    cfg = config.hot.name_zh
    target = str(cfg.target)
    out = LocalizedNameStats(enabled=cfg.enabled, target=target)
    for kind in enabled_kinds(cfg):
        names = await repo.names_to_localize(kind)
        rows = await repo.localized_names(kind, target)
        current = [rows[n] for n in names if n in rows]
        stats = LocalizedNameKindStats(names=len(names))
        for row in current:
            key = "failed" if row.status is LocalizedNameStatus.FAILED else str(row.origin)
            stats.counts[key] = stats.counts.get(key, 0) + 1
        stats.counts["missing"] = len(names) - len(current)
        out.kinds[kind] = stats
    return out


@router.post("/refresh-wiki")
async def refresh_wiki_labels(request: Request, repo: RepoDep, config: ConfigDep) -> dict[str, int]:
    """给已有维基快照、但快照里还没有按语言记的名字标签的演员排维基两站的重刮 (公认中文名要用). 返回排了几位."""
    if config.hot.facet_dedup.sync_nfo:  # (fork) 排的重刮带 sync_nfo
        require_approval(request)
    names = await repo.names_to_localize(NameKind.ACTOR)
    evidence = await repo.actor_name_evidence(names)
    queued = 0
    for info in evidence.values():
        if not info.raw or any(s.get("name_labels") for s in info.raw.values()):
            continue
        await repo.create_task(
            TaskType.ACTOR_SCRAPE,
            ActorScrapePayload(
                actor_id=info.actor_id, use_cache={CacheKind.trans}, only_sites=list(_WIKI_SITES), sync_nfo=True
            ),
            priority=NAME_LOCALIZE_PRIORITY,
        )
        queued += 1
    logger.info("wiki label refresh queued", actors=queued, enabled=config.hot.name_zh.enabled)
    return {"queued": queued}
