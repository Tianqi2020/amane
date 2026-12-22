"""(fork, 审查第 5 轮) 合并演员时用户的决定跟着走: 还原过的值、手工写的外部编号 (``actor_corrections``) 与认定可信的站.

被并方的整行一删, 这些行会随外键级联删掉, 留下的那位下次重算就又把用户还原过的值撤了. 合并时改挂到留下的那位, 并把挪走了什么记进合并记录
(``FacetChange.actor_protections`` / ``MergeRecord``), 撤销合并时照它还回去. 行号在撤销、再合并后会变, 所以一律按内容认行.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy import delete as sqla_delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from ...aggregate.actor_dup import normalize_id
from ..actor_trust_models import ActorTrustedSite
from ..models import Actor, ActorCorrection
from ..repo_types import MovedActorProtections

__all__ = ["MANUAL_ID_KIND", "manual_ids_of", "move_actor_protections", "return_actor_protections"]

MANUAL_ID_KIND = "manual_id"
"""``ActorCorrection.kind``: 用户手工写的外部编号."""


def _order(row: ActorCorrection) -> tuple[datetime, int]:
    return row.created_at.replace(tzinfo=None), row.id or 0


def _latest_manual(rows: Iterable[ActorCorrection]) -> dict[str, ActorCorrection]:
    """每个键最后一次手工写的那条 (按写的时刻; 行号在撤销合并后会重排)."""
    return {row.target: row for row in sorted(rows, key=_order) if row.kind == MANUAL_ID_KIND}


def manual_ids_of(rows: Iterable[ActorCorrection]) -> dict[str, str]:
    """现行的手填编号: 键 -> 值; 最后一次是删掉的不算."""
    out: dict[str, str] = {}
    for key, row in _latest_manual(rows).items():
        value = row.new_value.get("value") if isinstance(row.new_value, dict) else None
        if normalize_id(key, value) is not None:
            out[key] = str(value)
    return out


async def _corrections(session: AsyncSession, actor_id: int) -> list[ActorCorrection]:
    return list((await session.exec(select(ActorCorrection).where(col(ActorCorrection.actor_id) == actor_id))).all())


async def move_actor_protections(
    session: AsyncSession, target: Actor, sources: Iterable[Actor]
) -> dict[str, MovedActorProtections]:
    """删被并方之前调用 (同一事务, 人物字段已并进 ``target``): 改挂她们已还原的与现行手填编号的行、可信站; 剩下的行删掉. 返回展示名 -> 挪走的.

    两边都手填过同一个键时较新的算数 (``manual_ids_of``), 因此留下的那位的编号也跟着改成它."""
    assert target.id is not None
    moved: dict[str, MovedActorProtections] = {}
    keys: set[str] = set()
    for source in sources:
        assert source.id is not None
        rows = await _corrections(session, source.id)
        manual = manual_ids_of(rows)
        latest = _latest_manual(rows)
        kept = [r for r in rows if r.reverted_at is not None or (r.target in manual and r is latest.get(r.target))]
        entry = MovedActorProtections(corrections=[r.model_dump(mode="json") for r in sorted(kept, key=_order)])
        for row in kept:
            row.actor_id = target.id
            session.add(row)
        keys |= manual.keys()
        for site in (
            await session.exec(select(ActorTrustedSite).where(col(ActorTrustedSite.actor_id) == source.id))
        ).all():
            entry.trusted_sites.append(site.model_dump(mode="json"))
            if await session.get(ActorTrustedSite, (target.id, site.site)) is None:
                entry.added_sites.append(site.site)
                session.add(
                    ActorTrustedSite(actor_id=target.id, site=site.site, trusted_at=site.trusted_at, note=site.note)
                )
        await session.flush()
        for model in (ActorCorrection, ActorTrustedSite):  # 不依赖外键级联
            await session.exec(sqla_delete(model).where(col(model.actor_id) == source.id))
        if entry.corrections or entry.trusted_sites:
            moved[source.name] = entry
    if keys:
        manual = manual_ids_of(await _corrections(session, target.id))
        target.provider_ids = {**(target.provider_ids or {}), **{k: v for k, v in manual.items() if k in keys}}
        session.add(target)
        await session.flush()
    return moved


def _signature(kind: object, target: object, batch_id: object, created_at: object) -> tuple[object, ...]:
    at = created_at if isinstance(created_at, datetime) else datetime.fromisoformat(str(created_at))
    return kind, target, batch_id, at.replace(tzinfo=None)


async def return_actor_protections(
    session: AsyncSession, moved: MovedActorProtections, *, holder_id: int | None, source_id: int, archived: bool
) -> None:
    """撤销合并: 挪给 ``holder_id`` 的从她身上去掉, 还给建回来的 ``source_id``. ``archived``: 纠正行已按存档建回, 不再插一遍 (可信站不在存档里)."""

    def values(data: Mapping[str, Any]) -> dict[str, Any]:
        return {**{k: v for k, v in data.items() if k != "id"}, "actor_id": source_id}

    if holder_id is not None and holder_id != source_id:
        gone = {_signature(d["kind"], d["target"], d["batch_id"], d["created_at"]) for d in moved.corrections}
        for row in await _corrections(session, holder_id):
            if _signature(row.kind, row.target, row.batch_id, row.created_at) in gone:
                await session.delete(row)
        await session.exec(
            sqla_delete(ActorTrustedSite).where(
                col(ActorTrustedSite.actor_id) == holder_id, col(ActorTrustedSite.site).in_(moved.added_sites)
            )
        )
        await session.flush()
    if not archived:
        session.add_all(ActorCorrection.model_validate(values(data)) for data in moved.corrections)
    for data in moved.trusted_sites:
        if await session.get(ActorTrustedSite, (source_id, data["site"])) is None:
            session.add(ActorTrustedSite.model_validate(values(data)))
    await session.flush()
