"""共演待审: 名单不空时漏掉的共演里, 只有一个独立来源列了、或身份定不下的 (``costar_records`` 里 ``pending`` 的行), 人工采纳或驳回."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from ...db.models import CostarStatus, SortOrder
from ...db.repository import Repository  # (fork)
from ...db.review_sort import CostarSortField
from ...handlers.rule_rerun import adopt_payload  # (fork)
from ...undo import new_batch  # (fork)
from ..deps import RepoDep, RuntimeDep
from ..models.costars import (
    CostarDecisionResponse,
    CostarGroup,
    CostarGroupDecisionRequest,
    CostarGroupDecisionResponse,
    CostarGroupFilm,
    CostarGroupListResponse,
    CostarListResponse,
)
from ..support.costars import costar_item, lineage_changes
from ..support.undo_header import offer_undo  # (fork)

router = APIRouter(prefix="/costars", tags=["costars"])


@router.get("")
async def list_costar_records(
    repo: RepoDep,
    runtime: RuntimeDep,
    status: CostarStatus | None = None,
    metadata_id: int | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    sort: CostarSortField | None = None,  # (fork)
    order: SortOrder | None = None,  # (fork)
) -> CostarListResponse:
    rows, total = await repo.list_costar_rows(
        status=status, offset=offset, limit=limit, metadata_id=metadata_id, sort=sort, order=order
    )
    changes = await lineage_changes(runtime.lineage_store, [row.record.metadata_id for row in rows])  # (fork)
    return CostarListResponse(
        items=[
            costar_item(row.record, number=row.number, title=row.title, changes=changes.get(row.record.metadata_id, ()))
            for row in rows
        ],
        total=total,
    )


GROUP_SCAN_PAGE = 200


async def _pending_by_name(repo: RepoDep) -> dict[str, list]:
    by_name: dict[str, list] = {}
    offset = 0
    while True:
        rows, total = await repo.list_costar_rows(status=CostarStatus.PENDING, offset=offset, limit=GROUP_SCAN_PAGE)
        for row in rows:
            by_name.setdefault(row.record.name, []).append(row)
        offset += GROUP_SCAN_PAGE
        if offset >= total:
            return by_name


@router.get("/groups")
async def list_costar_groups(repo: RepoDep) -> CostarGroupListResponse:
    """待审共演按演员名归组 (影片数多的在前): 一组一个操作, 见 ``POST /groups/decide``."""
    items = [
        CostarGroup(
            name=name,
            count=len(rows),
            reasons=sorted({r.record.reason for r in rows if r.record.reason}),
            groups=sorted({g for r in rows for g in r.record.groups}),
            films=[
                CostarGroupFilm(metadata_id=r.record.metadata_id, number=r.number, record_id=r.record.id or 0)
                for r in rows
            ],
        )
        for name, rows in (await _pending_by_name(repo)).items()
    ]
    items.sort(key=lambda g: (-g.count, g.name))
    return CostarGroupListResponse(items=items, total=len(items))


async def _recompute_films(repo: Repository, metadata_ids: set[int]) -> None:
    """(fork) 采纳后按缓存把这些片重算一遍 (不联网、不整理), 名单马上更新."""
    for metadata_id in sorted(metadata_ids):
        meta = await repo.get_metadata(metadata_id)
        if meta is not None:
            await repo.submit_adopt_scrapes([adopt_payload(meta)], source="costar_adopt")  # (fork, Q337)


@router.post("/groups/decide")
async def decide_costar_group(
    req: CostarGroupDecisionRequest, repo: RepoDep, response: Response
) -> CostarGroupDecisionResponse:
    """整组采纳 / 驳回: 处理请求点名的记录 (与逐条 adopt / revoke 同一路径; 采纳的片各排一次缓存重算).

    只处理写入那一刻仍是待审、且仍在这个名字下的记录; 其余记进 ``skipped``. 一条都处理不了时 404.
    整组的决定记在同一个修改记录批次 (应答头 ``X-Undo-Batch``), 可整批撤销.
    """
    batch = new_batch()  # (fork)
    status = CostarStatus.ADOPTED if req.action == "adopt" else CostarStatus.REVOKED
    done = 0
    skipped: list[int] = []
    adopted: set[int] = set()
    for record_id in dict.fromkeys(req.record_ids):
        row = await repo.set_costar_decision(record_id, status, pending_name=req.name, batch=batch)
        if row is None:
            skipped.append(record_id)
            continue
        done += 1
        if status is CostarStatus.ADOPTED:
            adopted.add(row.metadata_id)
    if not done:
        raise HTTPException(status_code=404, detail="这些共演记录已经不是待审了, 请刷新")
    await _recompute_films(repo, adopted)  # (fork)
    offer_undo(response, batch, done)
    return CostarGroupDecisionResponse(action=req.action, records=done, skipped=skipped)


@router.post("/{record_id}/adopt")
async def adopt_costar_record(record_id: int, repo: RepoDep) -> CostarDecisionResponse:
    """采纳: 记为已补入, 之后只要有来源列了他就补进名单 (不再要求两个独立来源); 随即排一次这部片的缓存重算, 名单马上更新."""
    row = await repo.set_costar_decision(record_id, CostarStatus.ADOPTED)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条共演记录")
    await _recompute_films(repo, {row.metadata_id})  # (fork)
    return CostarDecisionResponse(id=record_id, status="adopted")


@router.post("/{record_id}/revoke")
async def revoke_costar_record(record_id: int, repo: RepoDep) -> CostarDecisionResponse:
    """驳回 / 撤回: 之后的重刮不再补这个人, 也不再列为待审; 已写进名单的人重刮一次才去掉."""
    row = await repo.set_costar_decision(record_id, CostarStatus.REVOKED)
    if row is None:
        raise HTTPException(status_code=404, detail="没有这条共演记录")
    return CostarDecisionResponse(id=record_id, status="revoked")


@router.post("/{record_id}/unrevoke")
async def unrevoke_costar_record(record_id: int, repo: RepoDep) -> CostarDecisionResponse:
    """撤销撤回: 删掉这条撤回记录, 下次重刮按规则重新判定. 不是撤回状态的记录 409."""
    if await repo.get_costar_record(record_id) is None:
        raise HTTPException(status_code=404, detail="没有这条共演记录")
    if not await repo.unrevoke_costar(record_id):
        raise HTTPException(status_code=409, detail="这条记录不是已撤回状态")
    return CostarDecisionResponse(id=record_id, status="removed")
