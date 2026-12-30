"""演员简介译文 (``actor_overview_translations``) 与推送摘要 (``actor_push_marks``) 的读写.

``Actor.overview`` 只存原文, 本模块从不改写它; 译文按 ``(actor_id, source_hash)`` 存, 显示值见 ``db/actor_overview.py``.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Literal

from sqlmodel import and_, col, delete, or_, select

from ...utils.collections import unique_ids
from ..actor_overview import normalize_source, overview_source, overview_status, source_hash
from ..models import (
    Actor,
    ActorOverviewTranslation,
    ActorPushMark,
    ActorTaglineTranslation,
    OverviewTranslationStatus,
)
from ..plot_translation import translation_refused
from ..repo_types import _utcnow
from .base import RepositoryMixinBase, chunks

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession


async def delete_overview_records(session: AsyncSession, actor_ids: Sequence[int]) -> None:
    """删除演员的译文记录与推送摘要 (清空档案时一并清, 提交由调用方负责)."""
    for part in chunks(list(actor_ids)):
        await session.exec(delete(ActorOverviewTranslation).where(col(ActorOverviewTranslation.actor_id).in_(part)))  # type: ignore[arg-type]
        await session.exec(delete(ActorPushMark).where(col(ActorPushMark.actor_id).in_(part)))  # type: ignore[arg-type]


async def move_overview_records(session: AsyncSession, source_ids: Sequence[int], target_id: int) -> None:
    """合并演员: 源演员的译文记录按原文哈希并到目标演员 (目标已有同哈希的记录不动), 推送摘要不带走.

    简介会随合并并入目标; 并入的原文哈希相同, 译文因此仍然对得上, 不必重译.
    """
    have = set(
        (
            await session.exec(
                select(ActorOverviewTranslation.source_hash).where(col(ActorOverviewTranslation.actor_id) == target_id)
            )
        ).all()
    )
    for part in chunks(list(source_ids)):
        rows = (
            await session.exec(select(ActorOverviewTranslation).where(col(ActorOverviewTranslation.actor_id).in_(part)))
        ).all()
        for row in rows:
            if row.source_hash in have:
                continue
            have.add(row.source_hash)
            moved = row.model_copy()
            moved.actor_id = target_id
            session.add(ActorOverviewTranslation.model_validate(moved.model_dump()))
    await session.flush()
    await delete_overview_records(session, source_ids)


MAX_OVERVIEW_ATTEMPTS = 4
"""(fork) 同一段原文因译文不合格累计失败这么多次 (首次加 3 次重试) 后不再自动重试; 手动重译不受限."""
_QUALITY_FAILURES = ("invalid_output", "names_altered")


class ActorOverviewRepoMixin(RepositoryMixinBase):
    async def _overview_rows(self, session: AsyncSession, ids: list[int]) -> dict[int, list[ActorOverviewTranslation]]:
        found: dict[int, list[ActorOverviewTranslation]] = {}
        for part in chunks(ids):
            rows = await session.exec(
                select(ActorOverviewTranslation).where(col(ActorOverviewTranslation.actor_id).in_(part))
            )
            for row in rows:
                found.setdefault(row.actor_id, []).append(row)
        return found

    async def live_overview_translations(self, actors: Sequence[Actor]) -> dict[int, ActorOverviewTranslation]:
        """每个演员对应当前原文 (哈希一致) 的译文记录; 没有的不出现."""
        ids = unique_ids([a.id for a in actors if a.id is not None])
        if not ids:
            return {}
        async with self._session() as session:
            by_actor = await self._overview_rows(session, ids)
        out: dict[int, ActorOverviewTranslation] = {}
        for actor in actors:
            if actor.id is None or not normalize_source(actor.overview):
                continue
            current = source_hash(actor.overview)
            match = next((r for r in by_actor.get(actor.id, []) if r.source_hash == current), None)
            if match is not None:
                out[actor.id] = match
        return out

    async def overview_statuses(
        self, actor_ids: Sequence[int] | None = None
    ) -> dict[int, OverviewTranslationStatus | Literal["pending"]]:
        """演员简介的翻译状态 (列表、筛选与详情同一口径, 见 ``overview_status``); 没有简介的不出现. ``None`` = 全部演员."""
        async with self._session() as session:
            stmt = select(Actor.id, Actor.overview).where(col(Actor.overview).is_not(None), col(Actor.overview) != "")
            queries = [stmt]
            if actor_ids is not None:
                ids = unique_ids(actor_ids)
                if not ids:
                    return {}
                queries = [stmt.where(col(Actor.id).in_(chunk)) for chunk in chunks(ids)]
            actors = [(int(i), o) for q in queries for i, o in (await session.exec(q)).all() if i is not None]
            by_actor = await self._overview_rows(session, [a[0] for a in actors])
        out: dict[int, OverviewTranslationStatus | Literal["pending"]] = {}
        for actor_id, overview in actors:
            status = overview_status(overview, by_actor.get(actor_id, []))
            if status is not None:
                out[actor_id] = status
        return out

    async def list_overview_translate_candidates(
        self, *, actor_ids: Sequence[int] | None = None, include_done: bool = False, include_manual: bool = False
    ) -> list[int]:
        """要处理的演员 id (升序): 有简介, 且没有对应当前原文的记录或记录是 ``failed``; 手写的简介 (``kind=manual``) 默认不算; ``include_manual`` 让任务把它们也取出来记为 ``skipped`` (不再停在待翻译).

        锁定只防重刮覆盖原文, 不挡翻译. ``include_done`` 为真时不看记录 (重新翻译). 用哈希列在 SQL 里先筛, 再分批读演员剔除手写的.
        """
        stmt = select(Actor.id).where(col(Actor.overview_hash).is_not(None))
        if not include_done:
            matching = (
                select(ActorOverviewTranslation.actor_id)
                .where(
                    col(ActorOverviewTranslation.actor_id) == col(Actor.id),
                    col(ActorOverviewTranslation.source_hash) == col(Actor.overview_hash),
                    ~translation_refused(col(ActorOverviewTranslation.translated_text)),  # (fork) 拒答句要重译
                    or_(
                        col(ActorOverviewTranslation.status) != OverviewTranslationStatus.FAILED,
                        and_(  # (fork) 试满次数就停
                            col(ActorOverviewTranslation.attempts) >= MAX_OVERVIEW_ATTEMPTS,
                            col(ActorOverviewTranslation.error_kind).in_(_QUALITY_FAILURES),
                        ),
                    ),
                )
                .exists()
            )
            stmt = stmt.where(~matching)
        queries = [stmt]
        if actor_ids is not None:
            ids = unique_ids(actor_ids)
            if not ids:
                return []
            queries = [stmt.where(col(Actor.id).in_(chunk)) for chunk in chunks(ids)]
        async with self._session() as session:
            found = [i for q in queries for i in (await session.exec(q)).all()]
            candidates = sorted(int(i) for i in found if i is not None)
            out: list[int] = []
            for part in chunks(candidates):
                actors = (await session.exec(select(Actor).where(col(Actor.id).in_(part)))).all()
                kept = {
                    a.id
                    for a in actors
                    if (src := overview_source(a)) is not None and (include_manual or src.kind != "manual")
                }
                out.extend(i for i in part if i in kept)
        return out

    async def save_overview_translation(
        self, actor_id: int, *, expected_overview: str, record: ActorOverviewTranslation
    ) -> bool:
        """写 (覆盖同键的) 译文记录; 演员的简介已不是 ``expected_overview`` (被刮削或编辑换过) 时作废, 返回 False.

        只写第二层, 不改 ``Actor.overview``.
        """
        async with self._write_session() as session:
            actor = await session.get(Actor, actor_id)
            if actor is None or source_hash(actor.overview) != source_hash(expected_overview):
                return False
            existing = await session.get(ActorOverviewTranslation, (actor_id, record.source_hash))
            now = _utcnow()
            if existing is None:
                record.actor_id = actor_id
                record.created_at = record.updated_at = now
                session.add(record)
            else:
                for name in (
                    "status",
                    "source_lang",
                    "translated_text",
                    "target_lang",
                    "model",
                    "prompt_digest",
                    "error_kind",
                    "error_status_code",
                    "error_retry",
                    "translated_at",
                ):
                    setattr(existing, name, getattr(record, name))
                existing.attempts = existing.attempts + record.attempts
                existing.updated_at = now
                session.add(existing)
            await session.commit()
            return True

    async def overview_retry_candidates(self, error_kinds: Collection[str], strategy: str) -> list[int]:
        """(fork) 当前原文的译文记录停在 ``error_kinds`` 这类失败、还没用 ``strategy`` 这种问法试过的演员. 只读: 记不记由翻译任务
        真试过之后定 (任务没跑成、服务连不上时留着, 下次再排)."""
        async with self._session() as session:
            rows = await session.exec(
                select(
                    col(ActorOverviewTranslation.actor_id),
                    col(ActorOverviewTranslation.source_hash),
                    col(Actor.overview),
                )
                .join(Actor, col(Actor.id) == col(ActorOverviewTranslation.actor_id))
                .where(
                    col(ActorOverviewTranslation.error_kind).in_(list(error_kinds)),
                    or_(
                        col(ActorOverviewTranslation.error_retry).is_(None),
                        col(ActorOverviewTranslation.error_retry) != strategy,
                    ),
                )
                .order_by(col(ActorOverviewTranslation.actor_id))
            )
            return [actor_id for actor_id, hashed, overview in rows.all() if hashed == source_hash(overview)]

    async def mark_overview_retried(self, actor_id: int, *, source_hash: str, strategy: str) -> None:
        """(fork) 这种问法试过了而现有译文不用换: 只记下问法, 不算一次失败."""
        async with self._write_session() as session:
            existing = await session.get(ActorOverviewTranslation, (actor_id, source_hash))
            if existing is None:
                return
            existing.error_retry = strategy
            session.add(existing)
            await session.commit()

    async def note_overview_translation_failure(
        self, actor_id: int, *, source_hash: str, error_kind: str, error_retry: str | None = None
    ) -> bool:
        """在已有的译文记录上记一次失败尝试 (次数加一、记失败原因), 状态、译文与 ``translated_at`` 不动
        (``translated_at`` 仍是现有译文的生成时间); 记录不存在返回 False.

        重译失败时用: 旧译文保留显示, 失败原因留在 ``error_kind`` 里 (状态仍是 ok).
        """
        async with self._write_session() as session:
            existing = await session.get(ActorOverviewTranslation, (actor_id, source_hash))
            if existing is None:
                return False
            existing.attempts += 1
            existing.error_kind = error_kind
            if error_retry is not None:
                existing.error_retry = error_retry
            existing.updated_at = _utcnow()
            session.add(existing)
            await session.commit()
            return True

    async def list_actor_taglines(self, actor_ids: Sequence[int] | None = None) -> list[str]:
        """(fork) 有一句话介绍的演员的全部写法 (去重, 排序); ``actor_ids`` 为 None = 全部演员."""
        async with self._session() as session:
            stmt = select(Actor.tagline).where(col(Actor.tagline).is_not(None), col(Actor.tagline) != "")
            if actor_ids is None:
                return sorted({str(t) for t in (await session.exec(stmt)).all() if t})
            found: set[str] = set()
            for part in chunks(unique_ids(actor_ids)):
                found.update(str(t) for t in (await session.exec(stmt.where(col(Actor.id).in_(part)))).all() if t)
            return sorted(found)

    async def tagline_translations(self, texts: Sequence[str | None]) -> dict[str, ActorTaglineTranslation]:
        """(fork) 原文 -> 译文记录; 没有记录的不出现."""
        by_hash = {source_hash(t): t for t in texts if t}
        out: dict[str, ActorTaglineTranslation] = {}
        async with self._session() as session:
            for part in chunks(list(by_hash)):
                rows = await session.exec(
                    select(ActorTaglineTranslation).where(col(ActorTaglineTranslation.source_hash).in_(part))
                )
                out.update({by_hash[r.source_hash]: r for r in rows})
        return out

    async def save_tagline_translation(self, record: ActorTaglineTranslation) -> None:
        """(fork) 写 (覆盖同一原文的) 一句话介绍译文; ``attempts`` 累加."""
        async with self._write_session() as session:
            existing = await session.get(ActorTaglineTranslation, record.source_hash)
            if existing is None:
                session.add(record)
            else:
                for name in ("status", "translated_text", "target_lang", "model", "error_kind"):
                    setattr(existing, name, getattr(record, name))
                existing.attempts += record.attempts
                existing.updated_at = _utcnow()
                session.add(existing)
            await session.commit()

    async def drop_unused_tagline_translation(self, text: str) -> None:
        """(fork) 这句一句话介绍没有演员再用时删掉它的译文记录 (第二层, 按写法存, 可重新生成)."""
        async with self._write_session() as session:
            if (await session.exec(select(Actor.id).where(col(Actor.tagline) == text).limit(1))).first() is not None:
                return
            row = await session.get(ActorTaglineTranslation, source_hash(text))
            if row is not None:
                await session.delete(row)
                await session.commit()

    async def reopen_tagline_failures(self, error_kind: str) -> list[int]:
        """(fork) 停在这类失败上的一句话介绍次数清零 (判法改了, 让翻译任务再看一遍); 返回用着这些介绍的演员 (升序)."""
        async with self._write_session() as session:
            rows = (
                await session.exec(
                    select(ActorTaglineTranslation).where(
                        col(ActorTaglineTranslation.status) == OverviewTranslationStatus.FAILED,
                        col(ActorTaglineTranslation.error_kind) == error_kind,
                    )
                )
            ).all()
            for row in rows:
                row.attempts = 0
                session.add(row)
            found: set[int] = set()
            for part in chunks([row.source_text for row in rows]):
                ids = await session.exec(select(Actor.id).where(col(Actor.tagline).in_(part)))
                found.update(i for i in ids.all() if i is not None)
            await session.commit()
            return sorted(found)

    async def get_overview_push_digests(self, actor_ids: Sequence[int]) -> dict[int, tuple[str | None, str | None]]:
        """演员 -> (确认在服务器上的摘要, 准备推而没收到应答的摘要)."""
        ids = unique_ids(actor_ids)
        out: dict[int, tuple[str | None, str | None]] = {}
        async with self._session() as session:
            for part in chunks(ids):
                rows = await session.exec(select(ActorPushMark).where(col(ActorPushMark.actor_id).in_(part)))
                out.update({r.actor_id: (r.overview_digest or None, r.pending_digest) for r in rows})
        return out

    async def set_overview_push_digest(self, actor_id: int, digest: str) -> None:
        async with self._write_session() as session:
            if await session.get(Actor, actor_id) is None:
                return
            mark = await session.get(ActorPushMark, actor_id)
            if mark is None:
                session.add(ActorPushMark(actor_id=actor_id, overview_digest=digest))
            else:
                mark.overview_digest = digest
                mark.pending_digest = None
                mark.pushed_at = _utcnow()
                session.add(mark)
            await session.commit()

    async def set_overview_push_pending(self, actor_id: int, digest: str) -> None:
        """写请求发出前记下要推的文本摘要; 应答丢失时下次靠它认出服务器上是我们的文本."""
        async with self._write_session() as session:
            if await session.get(Actor, actor_id) is None:
                return
            mark = await session.get(ActorPushMark, actor_id)
            if mark is None:
                session.add(ActorPushMark(actor_id=actor_id, overview_digest="", pending_digest=digest))
            else:
                mark.pending_digest = digest
                session.add(mark)
            await session.commit()
