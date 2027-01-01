"""(fork) 共演待审 / 演员资料来源待审的「大模型先判、把握高的进建议批量确认」 (用户 12-18 #4).

三步: ``ask`` 让大模型对还没有有效建议的待审行出建议 (``aggregate/review_suggest.py``), 记进 ``review_suggestions``;
``suggested`` 列出把握度达到门槛的建议 (批量确认的清单); ``confirm`` 把清单里的建议按各审核页自己的决定一次执行 (共演: 采纳 / 撤回;
演员来源: 「不是同一人」→ 确认保留库里现值, 「是同一人」→ 确认页面就是这个演员 ``adopt_actor_source``, 与逐条确认同一条路径并排一次按缓存的演员刮削).
每条的依据 (理由、把握度、模型) 留在建议行里.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

import structlog

from ..aggregate.review_suggest import SUGGEST_BATCH, SuggestAsker, SuggestQuestion
from ..db.models import (
    ActorFieldReview,
    ActorFieldReviewStatus,
    CostarRecord,
    CostarStatus,
    ReviewSuggestion,
    ReviewSuggestionKind,
    TaskType,
)
from ..db.repos.review_suggestions import SuggestionDraft
from ..db.repository import Repository
from .models import ActorScrapePayload, CacheKind

logger = structlog.get_logger()

PAGE = 200


@dataclass(frozen=True)
class SuggestedItem:
    ref_id: int
    """待审行 id (共演记录 / 演员字段待审)."""
    subject: str
    choice: str
    confidence: float
    reason: str
    applies: bool
    """批量确认会执行它 (两个方向都执行)."""


@dataclass
class AskResult:
    asked: int = 0
    suggested: int = 0
    failed: int = 0
    unavailable: bool = False
    """没配大模型."""


@dataclass
class ConfirmResult:
    done: list[int] = field(default_factory=list)
    failed: dict[int, str] = field(default_factory=dict)
    skipped: list[int] = field(default_factory=list)


class ReviewSuggestService:
    def __init__(self, repo: Repository, asker: SuggestAsker | None, threshold: float) -> None:
        self._repo = repo
        self._asker = asker
        self._threshold = threshold

    # ---- 待审行
    async def _pending_costars(self) -> list[tuple[CostarRecord, str]]:
        out: list[tuple[CostarRecord, str]] = []
        offset = 0
        while True:
            rows, total = await self._repo.list_costar_rows(status=CostarStatus.PENDING, offset=offset, limit=PAGE)
            out.extend((r.record, r.number) for r in rows)
            offset += PAGE
            if offset >= total:
                return out

    async def _pending_sources(self) -> list[ActorFieldReview]:
        rows = await self._repo.list_actor_field_reviews(status=ActorFieldReviewStatus.PENDING)
        return [r for r in rows if r.field.startswith("source:")]

    @staticmethod
    def _fresh(suggestion: ReviewSuggestion | None, updated_at: datetime) -> bool:
        """建议比待审行新 (待审行之后被重算过的建议作废)."""
        if suggestion is None:
            return False
        return suggestion.created_at.replace(tzinfo=None) >= updated_at.replace(tzinfo=None)

    # ---- 出建议
    async def ask(self, kind: ReviewSuggestionKind, limit: int) -> AskResult:
        result = AskResult()
        if self._asker is None:
            result.unavailable = True
            return result
        questions_all: list[tuple[SuggestQuestion, tuple[int, str]]] = []
        if kind is ReviewSuggestionKind.COSTAR:
            pending = await self._pending_costars()
            have = await self._repo.get_review_suggestions(kind, {r.metadata_id for r, _ in pending})
            todo_costar = [
                (r, n) for r, n in pending if not self._fresh(have.get((r.metadata_id, r.name)), r.updated_at)
            ][:limit]
            for i, (record, number) in enumerate(todo_costar, 1):
                questions_all.append(
                    (await self._costar_question(i, record, number), (record.metadata_id, record.name))
                )
        else:
            reviews = await self._pending_sources()
            have = await self._repo.get_review_suggestions(kind, {r.actor_id for r in reviews})
            todo_source = [r for r in reviews if not self._fresh(have.get((r.actor_id, r.field)), r.updated_at)][:limit]
            for i, review in enumerate(todo_source, 1):
                questions_all.append((await self._source_question(i, review), (review.actor_id, review.field)))
        for start in range(0, len(questions_all), SUGGEST_BATCH):
            chunk = questions_all[start : start + SUGGEST_BATCH]
            questions = [SuggestQuestion(i, q.subject, q.facts) for i, (q, _) in enumerate(chunk, 1)]
            keys = {i: key for i, (_, key) in enumerate(chunk, 1)}
            result.asked += len(questions)
            rulings = await self._asker.suggest_reviews(kind, questions)
            if rulings is None:
                result.failed += len(questions)
                continue
            drafts = [
                SuggestionDraft(keys[r.id][0], keys[r.id][1], r.choice, r.confidence, r.reason)
                for r in rulings.values()
                if r.choice is not None and r.id in keys
            ]
            result.suggested += await self._repo.put_review_suggestions(kind, drafts)
        logger.info(
            "review suggestions asked",
            kind=str(kind),
            asked=result.asked,
            suggested=result.suggested,
            failed=result.failed,
        )
        return result

    async def _costar_question(self, qid: int, record: CostarRecord, number: str) -> SuggestQuestion:
        meta = await self._repo.get_metadata(record.metadata_id)
        facts = [
            f"影片: {number}",
            f"这部片现有的演员名单: {'、'.join(meta.actors) if meta and meta.actors else '(空)'}",
        ]
        facts.append(f"待审原因: {record.reason or '(无)'}; 列出他的独立站点组 {len(record.groups)} 个")
        facts.extend(f"来源 {site} 写的是「{name}」" for site, name in record.written.items())
        ids = await self._repo.actor_ids_by_name([record.name, *record.written.values()])
        found = sorted(set(ids.values()))
        if not found:
            facts.append("演员库: 没有这个名字的演员")
        for actor_id in found[:2]:
            actor = await self._repo.get_actor(actor_id)
            if actor is None:
                continue
            films = await self._repo.get_actor_film_numbers(actor_id)
            profile = [n for n in ("birthday", "birthplace", "height", "overview") if getattr(actor, n, None)]
            facts.append(
                f"演员库: 展示名「{actor.name}」, 性别 {actor.gender}, 资料项 {'、'.join(profile) or '无'}, "
                f"头像 {'有' if actor.image_urls else '无'}, 库里出演 {len(films)} 部"
            )
        return SuggestQuestion(qid, f"{number} · {record.name}", tuple(facts))

    async def _source_question(self, qid: int, review: ActorFieldReview) -> SuggestQuestion:
        actor = await self._repo.get_actor(review.actor_id)
        site = review.field.partition(":")[2]
        facts = [f"待审说明: {review.reason}"]
        if actor is not None:
            films = await self._repo.get_actor_film_numbers(actor.id or 0)
            facts.append(f"演员库里的演员: 展示名「{actor.name}」, 性别 {actor.gender}, 库里出演 {len(films)} 部")
            snap = (actor.raw or {}).get(site)
            if isinstance(snap, dict):
                facts.append(
                    f"站点 {site} 页面主名「{snap.get('name') or '(无)'}」, 别名 {len(snap.get('aliases') or [])} 个, "
                    f"作品表 {len(snap.get('film_numbers') or [])} 部, 头像 {'有' if snap.get('image_urls') else '无'}, "
                    f"资料项 {'、'.join(n for n in ('birthday', 'birthplace', 'height', 'overview') if snap.get(n)) or '无'}"
                )
        name = actor.name if actor is not None else str(review.actor_id)
        return SuggestQuestion(qid, f"{name} · {site}", tuple(facts))

    # ---- 清单与确认
    async def suggested(self, kind: ReviewSuggestionKind) -> list[SuggestedItem]:
        out: list[SuggestedItem] = []
        if kind is ReviewSuggestionKind.COSTAR:
            pending = await self._pending_costars()
            have = await self._repo.get_review_suggestions(kind, {r.metadata_id for r, _ in pending})
            for record, number in pending:
                s = have.get((record.metadata_id, record.name))
                if record.id is not None and s is not None and self._ok(s, record.updated_at):
                    out.append(
                        SuggestedItem(record.id, f"{number} · {record.name}", s.choice, s.confidence, s.reason, True)
                    )
        else:
            reviews = await self._pending_sources()
            have = await self._repo.get_review_suggestions(kind, {r.actor_id for r in reviews})
            for review in reviews:
                s = have.get((review.actor_id, review.field))
                if review.id is not None and s is not None and self._ok(s, review.updated_at):
                    actor = await self._repo.get_actor(review.actor_id)
                    label = f"{actor.name if actor else review.actor_id} · {review.field.partition(':')[2]}"
                    out.append(
                        SuggestedItem(review.id, label, s.choice, s.confidence, s.reason, s.choice in ("same", "other"))
                    )
        return out

    def _ok(self, s: ReviewSuggestion, updated_at: datetime) -> bool:
        return s.confidence >= self._threshold and self._fresh(s, updated_at)

    async def _queue_actor_merge(self, actor_id: int, batch: str = "") -> None:
        """确认「是同一人」后排一次按缓存的演员刮削 (不请求站点): 把这个站的资料按新的身份结论并进字段."""
        await self._repo.create_task(
            task_type=TaskType.ACTOR_SCRAPE,
            payload=ActorScrapePayload(
                actor_id=actor_id,
                use_cache={CacheKind.metadata, CacheKind.trans},
                sync_nfo=True,
                undo_batch=batch,
            ),
        )

    async def confirm(
        self, kind: ReviewSuggestionKind, picks: Mapping[int, str], *, batch: str | None = None
    ) -> ConfirmResult:
        """``batch``: 这一次确认的修改记录批次号, 可整批撤销."""
        result = ConfirmResult()
        # (fork) 结论和用户看到的不一样 (之后重问过) 的也跳过
        items = [i for i in await self.suggested(kind) if i.applies and picks.get(i.ref_id) == i.choice]
        found = {i.ref_id for i in items}
        result.skipped = [i for i in picks if i not in found]
        for item in items:
            try:
                if kind is ReviewSuggestionKind.COSTAR:
                    status = CostarStatus.ADOPTED if item.choice == "adopt" else CostarStatus.REVOKED
                    row = await self._repo.set_costar_decision(item.ref_id, status, pending_only=True, batch=batch)
                    if row is None:
                        result.failed[item.ref_id] = "记录已处理过或已不存在"
                        continue
                elif item.choice == "same":
                    review = await self._repo.adopt_actor_source(item.ref_id, batch=batch)
                    if review is None:
                        result.failed[item.ref_id] = "记录已不存在"
                        continue
                    await self._queue_actor_merge(review.actor_id, batch or "")
                else:
                    review = await self._repo.resolve_actor_field_review(item.ref_id, batch=batch)
                    if review is None:
                        result.failed[item.ref_id] = "记录已不存在"
                        continue
            except Exception as error:  # 一条失败不影响别的
                result.failed[item.ref_id] = str(error)
                continue
            result.done.append(item.ref_id)
            logger.info(
                "review suggestion confirmed",
                kind=str(kind),
                ref_id=item.ref_id,
                choice=item.choice,
                confidence=item.confidence,
                reason=item.reason,
            )
        # 建议留作依据 (理由、把握度): 不删, 待审行结案后它不再出现在清单里
        return result
