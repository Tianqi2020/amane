"""(fork) 演员来源站的「采信」与不可信来源回撤的整批还原.

演员刮削会撤回「身份不可信」站点写进档案的别名与字段 (``actor_scraping.withdraw_untrusted``). 用户看过后认定某站对这位演员可信:
记下来 (之后这个站不再被撤), 并把它此前被撤的内容还原. 每次刮削撤回的批次号记在刮削任务结果的 ``withdraw_batch_id``, 可整批还原.
"""

from fastapi import APIRouter, HTTPException

from ...handlers.nfo_follow import follow_nfo
from ..deps import ConfigDep, RepoDep
from ..models.actor_trust import (
    TrustedSiteRequest,
    TrustedSitesResponse,
    TrustSiteResponse,
    WithdrawRevertResponse,
)

router = APIRouter(prefix="/actors", tags=["actors"])


@router.get("/{actor_id}/trusted-sites")
async def list_trusted_sites(actor_id: int, repo: RepoDep) -> TrustedSitesResponse:
    if await repo.get_actor(actor_id) is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    return TrustedSitesResponse(sites=sorted(await repo.trusted_actor_sites(actor_id)))


@router.post("/{actor_id}/trusted-sites")
async def trust_site(actor_id: int, req: TrustedSiteRequest, repo: RepoDep, config: ConfigDep) -> TrustSiteResponse:
    """认定 ``site`` 对这位演员可信: 以后不再撤它的内容, 并还原此前被撤的 (被锁、值已改过的项跳过并报告)."""
    if await repo.get_actor(actor_id) is None:
        raise HTTPException(status_code=404, detail="演员不存在")
    created = await repo.trust_actor_site(actor_id, req.site, note=req.note)
    relinks = await repo.relink_correction_ids(actor_id=actor_id, site=req.site)  # (fork) 改挂走的片一并挂回
    result = await repo.revert_site_withdrawals(actor_id, req.site)
    for change in await repo.relink_revert_changes(relinks):
        await follow_nfo(repo, change, sync_nfo=True, enabled=config.hot.facet_dedup.sync_nfo)
    return TrustSiteResponse(trusted=True, newly_trusted=created, reverted=result.done, skipped=result.skipped)


@router.delete("/{actor_id}/trusted-sites/{site}")
async def untrust_site(actor_id: int, site: str, repo: RepoDep) -> TrustedSitesResponse:
    """取消采信 (已还原的内容当场不动; 之后的刮削重新按规则判断, 因采信而还原的会再撤)."""
    if not await repo.untrust_actor_site(actor_id, site):
        raise HTTPException(status_code=404, detail="没有采信过这个站")
    return TrustedSitesResponse(sites=sorted(await repo.trusted_actor_sites(actor_id)))


@router.post("/withdraw-batches/{batch_id}/revert")
async def revert_withdraw_batch(batch_id: str, repo: RepoDep, config: ConfigDep) -> WithdrawRevertResponse:
    """整批还原一次刮削撤回的别名与字段 (字段当前值已不是当时写入的值、别名已被占用的项跳过并报告).

    (fork) 拆分与别名改认批次也走这里: 撤销成功后按设置 ``facet_dedup.sync_nfo`` 把 NFO 里的名字改回."""
    split = await repo.split_revert_names(batch_id)  # (fork) 撤完新条目就没了, 先取
    renamed = split or await repo.alias_revert_names(batch_id)  # (fork)
    relinks = await repo.relink_correction_ids(batch_id=batch_id)  # (fork)
    result = await repo.revert_actor_corrections(batch_id)
    changes = [renamed] if renamed is not None and result.done else []
    for change in [*changes, *await repo.relink_revert_changes(relinks)]:
        await follow_nfo(repo, change, sync_nfo=True, enabled=config.hot.facet_dedup.sync_nfo)
    return WithdrawRevertResponse(reverted=result.done, skipped=result.skipped)
