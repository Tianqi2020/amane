"""演员简介的翻译记录 (``actor_overview_translations``) 与「原文 -> 显示值」的写入.

原文 (第一层) 与译文及其复现信息 (第二层) 都落在记录行里; ``Actor.overview`` 是由它派生的显示值.
写显示值与写记录同一个事务. 演员的简介被锁定 (用户手写) 时不改 ``Actor.overview``, 调用方也不该来翻译它.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlmodel import col, select

from ...enums import ActorField
from ...utils.collections import unique_ids
from ..actor_person import locked_fields_of
from ..models import Actor, ActorOverviewTranslation, OverviewTranslationStatus
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from datetime import datetime


class ActorOverviewRepoMixin(RepositoryMixinBase):
    async def get_overview_translations(self, actor_ids: Sequence[int]) -> dict[int, ActorOverviewTranslation]:
        ids = unique_ids(actor_ids)
        found: dict[int, ActorOverviewTranslation] = {}
        async with self._session() as session:
            for part in chunks(ids):
                rows = await session.exec(
                    select(ActorOverviewTranslation).where(col(ActorOverviewTranslation.actor_id).in_(part))
                )
                found.update({row.actor_id: row for row in rows})
        return found

    async def list_overview_translate_candidates(
        self, *, actor_ids: Sequence[int] | None = None, include_done: bool = False
    ) -> list[int]:
        """要处理的演员 id (升序): 简介非空、简介没锁, 且还没有翻译记录或记录是 ``failed``.

        ``include_done`` 为真时不看记录状态 (重新翻译). 记录说已翻译 / 无需翻译、但简介被刮削或编辑换过的演员
        (``ok`` 而简介不是译文, 或 ``skipped`` 而简介不是原文) 也算待处理.
        """
        async with self._session() as session:
            stmt = (
                select(Actor.id, Actor.overview, Actor.locked_fields, ActorOverviewTranslation)
                .outerjoin(ActorOverviewTranslation, col(ActorOverviewTranslation.actor_id) == col(Actor.id))
                .where(col(Actor.overview).is_not(None), col(Actor.overview) != "")
                .order_by(col(Actor.id))
            )
            if actor_ids is not None:
                ids = unique_ids(actor_ids)
                if not ids:
                    return []
                stmt = stmt.where(col(Actor.id).in_(ids))
            rows = (await session.exec(stmt)).all()
        out: list[int] = []
        for actor_id, overview, locked, row in rows:
            if actor_id is None or ActorField.OVERVIEW.value in (locked or []):
                continue
            if include_done or row is None or row.status is OverviewTranslationStatus.FAILED:
                out.append(int(actor_id))
            elif row.status is OverviewTranslationStatus.OK:
                # 译文生效中 (简介 == 译文) 才算做完; 刮削把原文写回来了就要重新换回译文.
                if overview != row.translated_text:
                    out.append(int(actor_id))
            elif overview != row.source_text:
                out.append(int(actor_id))
        return out

    async def save_overview_translation(
        self,
        actor_id: int,
        *,
        expected_overview: str,
        record: ActorOverviewTranslation,
        display: str,
    ) -> bool:
        """写记录并把 ``Actor.overview`` 设为 ``display``; 简介已被别处改动 (不再是 ``expected_overview``) 或被锁定时什么也不写.

        返回是否写入. ``record.actor_id`` 以 ``actor_id`` 为准.
        """
        async with self._write_session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None or actor.overview != expected_overview:
                return False
            if ActorField.OVERVIEW in locked_fields_of(actor):
                return False
            now: datetime = _utcnow()
            existing = await session.get(ActorOverviewTranslation, actor_id)
            if existing is None:
                existing = ActorOverviewTranslation(actor_id=actor_id, status=record.status, source_text="")
            attempts = existing.attempts + (1 if record.attempts else 0)
            for name in (
                "status",
                "source_text",
                "source_site",
                "source_fetched_at",
                "translated_text",
                "target_lang",
                "model",
                "prompt_digest",
                "error_kind",
                "error_status_code",
                "translated_at",
            ):
                setattr(existing, name, getattr(record, name))
            existing.attempts = attempts
            existing.updated_at = now
            session.add(existing)
            actor.overview = display
            session.add(actor)
            await session.commit()
            return True
