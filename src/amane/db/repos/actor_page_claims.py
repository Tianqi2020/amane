"""(fork) 库里别的演员是否采用着同一个外部页 (规则见 ``aggregate/actor_identity._apply_page_claims``)."""

from __future__ import annotations

import json
from collections.abc import Mapping

from sqlalchemy import func, or_
from sqlmodel import col, select

from ...aggregate.actor_dup import normalize_id
from ...aggregate.actor_identity import PageClaim
from ..models import Actor, ActorIdentityRecord, MetadataActor
from .base import RepositoryMixinBase

__all__ = ["ActorPageClaimsRepoMixin"]


def _shares(ids: Mapping[str, str], other: Mapping[str, object] | None) -> bool:
    """两份编号 (``ids`` 已归一) 有没有同一个键的同一个值."""
    if not isinstance(other, Mapping):
        return False
    return any(normalize_id(key, other.get(key)) == value for key, value in ids.items())


class ActorPageClaimsRepoMixin(RepositoryMixinBase):
    async def taken_provider_ids(self, actor_id: int, ids: Mapping[str, str]) -> dict[str, list[int]]:
        """(fork, 审计 P4) 外部编号 ``ids`` (键 -> 值) 里已被库里别的演员写在 ``provider_ids`` 里的: 键 -> 那些演员的 id. 写入前查, 已被别人采用的不写."""
        wanted = {key: norm for key, value in ids.items() if (norm := normalize_id(key, value)) is not None}
        if not wanted:
            return {}
        out: dict[str, list[int]] = {}
        async with self._session() as session:
            people = (
                await session.exec(
                    select(Actor.id, Actor.provider_ids).where(
                        col(Actor.id) != actor_id,
                        or_(*(func.json_extract(col(Actor.provider_ids), f'$."{key}"').is_not(None) for key in wanted)),
                    )
                )
            ).all()
        for pid, mine in people:
            if pid is None or not isinstance(mine, Mapping):
                continue
            for key, norm in wanted.items():
                if normalize_id(key, mine.get(key)) == norm:
                    out.setdefault(key, []).append(int(pid))
        return out

    async def find_page_claims(
        self, actor_id: int, page_ids: Mapping[str, Mapping[str, str]]
    ) -> dict[str, list[PageClaim]]:
        """站 -> 库里也采用着这一页的别的演员 (有影片的才算; 没影片的多半是重复建的空壳, 交查重).

        「采用着」: 合并后的 ``Actor.provider_ids`` 里有同一个编号 (以前采用时写进去的), 或这个站的身份记录 ``detail.page_ids``
        有同一个编号. (fork, 用户 12-21 第 2 轮) 不看对方上次的判定状态, 并直接在演员的站点快照里找同一个编号 (旧记录没记 ``page_ids`` 的也找得到):
        否则结果随谁先处理变. 对方对这一页有没有证据、是不是已判定不是她, 由调用方当场核对. ``page_ids`` 的值已归一 (``own_page_ids``)."""
        wanted = {site: ids for site, ids in page_ids.items() if ids}
        if not wanted:
            return {}
        keys = sorted({key for ids in wanted.values() for key in ids})
        found: dict[str, dict[int, str]] = {}
        async with self._session() as session:
            people = (
                await session.exec(
                    select(Actor.id, Actor.name, Actor.provider_ids).where(
                        col(Actor.id) != actor_id,
                        or_(*(func.json_extract(col(Actor.provider_ids), f'$."{key}"').is_not(None) for key in keys)),
                    )
                )
            ).all()
            names = {int(pid): str(name) for pid, name, _ in people if pid is not None}
            for pid, _, ids in people:
                for site, mine in wanted.items():
                    if pid is not None and _shares(mine, ids):
                        found.setdefault(site, {})[int(pid)] = names[int(pid)]
            records = (
                await session.exec(
                    select(ActorIdentityRecord.actor_id, ActorIdentityRecord.site, ActorIdentityRecord.detail).where(
                        col(ActorIdentityRecord.actor_id) != actor_id,
                        col(ActorIdentityRecord.site).in_(sorted(wanted)),
                        func.json_extract(col(ActorIdentityRecord.detail), "$.page_ids").is_not(None),
                    )
                )
            ).all()
            for other, site, detail in records:
                if _shares(wanted[site], (detail or {}).get("page_ids")):
                    found.setdefault(site, {})[int(other)] = ""
            for site, mine in wanted.items():
                # 先按编号原文粗筛 (不解析 JSON), 再归一比对; 网址写法的编号由上面的记录覆盖
                snapshot = func.json_extract(col(Actor.raw), f'$."{site}".provider_ids')
                for other, ids in (
                    await session.exec(
                        select(Actor.id, snapshot).where(
                            col(Actor.id) != actor_id,
                            or_(
                                *(func.instr(func.lower(col(Actor.raw)), value.lower()) > 0 for value in mine.values())
                            ),
                            snapshot.is_not(None),
                        )
                    )
                ).all():
                    if other is not None and _shares(mine, json.loads(ids)):
                        found.setdefault(site, {}).setdefault(int(other), "")
            others = sorted({pid for by_site in found.values() for pid in by_site})
            if not others:
                return {}
            with_films = set(
                (
                    await session.exec(
                        select(MetadataActor.actor_id).where(col(MetadataActor.actor_id).in_(others)).distinct()
                    )
                ).all()
            )
            missing = [pid for pid in others if pid not in names]
            if missing:
                names |= {
                    int(pid): str(name)
                    for pid, name in (
                        await session.exec(select(Actor.id, Actor.name).where(col(Actor.id).in_(missing)))
                    ).all()
                    if pid is not None
                }
            confirmed = {
                (int(other), str(site))
                for other, site in (
                    await session.exec(
                        select(ActorIdentityRecord.actor_id, ActorIdentityRecord.site).where(
                            col(ActorIdentityRecord.actor_id).in_(others),
                            col(ActorIdentityRecord.site).in_(sorted(found)),
                            col(ActorIdentityRecord.evidence) == "confirmed",
                        )
                    )
                ).all()
            }
        return {
            site: [
                PageClaim(pid, names.get(pid, ""), (pid, site) in confirmed)
                for pid in sorted(by_site)
                if pid in with_films and pid in names
            ]
            for site, by_site in found.items()
        }
