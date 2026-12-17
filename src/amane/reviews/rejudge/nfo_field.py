"""NFO 字段冲突待审的重审 (``nfo_field_reviews``).

按现行规则把同一部片的待审字段重判一遍: 规则层 (``plan_rule_pass`` / ``finish_rule_pass``, 与审核页「重试」同一套)
能定的字段就按规则定 (状态记大模型、理由「规则: ...」, 取值与重试一致); 规则定不下、要问大模型的只计数 (``needs_model``);
用户锁着或值被改过的字段不动. 不联网、不调大模型 (所以不翻译: 取值要经翻译或译名表的字段记 ``needs_model``)、不排整理、不排 NFO 同步.
改了影片取值的, 日志 ``follow_ups`` 记旧值与旧来源 / 锁, 撤销时一并还原.
"""

from __future__ import annotations

import dataclasses
from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from ...aggregate.reconcile import NFO_NEVER_FIELDS, OrderRule, majority_site
from ...config import NfoConfig
from ...db.models import (
    Metadata,
    NfoFieldReview,
    NfoReviewChoice,
    NfoReviewStatus,
)
from ...db.review_rejudge_models import ReviewRejudgeLog
from ...enums import MetadataField
from ...handlers.actor_final import (
    adopted_in_list,
    clear_tidy_evidence,
    merge_tidy,
    record_adopted,
    record_adopted_male,
    record_online_only,
    record_screen_evidence,
    record_tidy_evidence,
)
from ...handlers.conflict_rules import ActorTidy, adopted_extras, genders_from_raw
from ...handlers.genre_canon import tag_target
from ...handlers.legacy_nfo import (
    NFO_SOURCE,
    chosen_value,
    clean_chosen_tags,
    metadata_update,
    site_evidence,
)
from ...handlers.review_retry import (
    RulePass,
    _online_source,
    finish_rule_pass,
    plan_rule_pass,
)
from .protocol import (
    ApplyResult,
    RejudgeContext,
    RejudgeKind,
    RejudgeOutcome,
    RejudgeScope,
    RejudgeVerdict,
)
from .rows import capture, snapshot_of

_VERSION_COLUMNS = ("status", "choice", "nfo_value", "online_value", "evidence", "confidence", "reason", "metadata_id")
_CHANGE_COLUMNS = ("status", "choice", "confidence", "reason", "evidence")
_NEEDS_TRANSLATION = frozenset({MetadataField.TITLE, MetadataField.PLOT, MetadataField.TAGS})


class _Decision:
    """一条可自动处理的判定要落库的内容 (``judge_all`` 备好, ``apply`` 用)."""

    def __init__(
        self,
        *,
        new: Any,
        updates: Any,
        source: tuple[str, str | None] | None,
        plan: RulePass,
        unlock: bool,
        evidence: dict[str, Any] | None,
    ) -> None:
        self.new = new
        self.updates = updates
        self.source = source
        self.plan = plan
        self.unlock = unlock
        self.evidence = evidence


class NfoFieldRejudger:
    kind = RejudgeKind.NFO_FIELD

    def __init__(self, repo: Any, hot: Any) -> None:
        self._repo = repo
        self._hot = hot
        self._decisions: dict[int, _Decision] = {}

    # --- 判定 (只读) ---
    async def _pending(
        self, ids: Sequence[int] | None = None, metadata_ids: Sequence[int] | None = None
    ) -> list[NfoFieldReview]:
        return await self._repo.rejudge_rows(
            "nfo_field_reviews",
            where=[NfoFieldReview.status == NfoReviewStatus.PENDING],
            ids=ids,
            metadata_ids=metadata_ids,
        )

    async def candidates(self, scope: RejudgeScope) -> list[int]:
        return [r.id for r in await self._pending(scope.ids, scope.metadata_ids) if r.id is not None]

    async def digest(self, scope: RejudgeScope) -> list[tuple[int, str]]:
        return [
            (r.id, snapshot_of(r, _VERSION_COLUMNS))
            for r in await self._pending(scope.ids, scope.metadata_ids)
            if r.id is not None
        ]

    def group_of(self, row_id: int) -> str:
        return ""

    def _order(self, content_type: Any) -> OrderRule:
        hot = self._hot
        return OrderRule(
            frozenset(hot.nfo_import.order_fields), tuple(hot.scraping.content_routes.get(content_type, ()))
        )

    async def judge_all(self, ids: Sequence[int]) -> list[RejudgeVerdict]:
        if not ids:
            return []
        by_meta: dict[int, list[NfoFieldReview]] = defaultdict(list)
        for row in await self._pending(ids):
            by_meta[row.metadata_id].append(row)
        out: list[RejudgeVerdict] = []
        for metadata_id, rows in by_meta.items():
            out.extend(await self._judge_film(metadata_id, rows))
        out.sort(key=lambda v: v.row_id)
        return out

    def _verdict(self, row: NfoFieldReview, number: str, outcome: RejudgeOutcome, reason: str) -> RejudgeVerdict:
        assert row.id is not None
        return RejudgeVerdict(
            row_id=row.id,
            outcome=outcome,
            subject=f"{number} · {row.field.value}",
            reason=reason,
            detail={"field": row.field.value, "metadata_id": row.metadata_id},
            snapshot=snapshot_of(row, _VERSION_COLUMNS),
            metadata_id=row.metadata_id,
        )

    async def _judge_film(self, metadata_id: int, rows: list[NfoFieldReview]) -> list[RejudgeVerdict]:
        meta = await self._repo.get_metadata(metadata_id)
        if meta is None:
            return [self._verdict(r, str(metadata_id), RejudgeOutcome.KEEP, "影片已不存在") for r in rows]
        number = meta.number
        hot = self._hot
        plan = await plan_rule_pass(
            self._repo,
            meta,
            rows,
            order=self._order(meta.content_type),
            tag_rules=[hot.nfo.tags, NfoConfig().tags],
            tag_target=tag_target(hot),
            translator=None,
            duration_percent=hot.video_info.duration_tolerance_percent,
            duration_minutes=hot.video_info.duration_tolerance_minutes,
        )
        out = [
            self._verdict(
                r,
                number,
                RejudgeOutcome.KEEP,
                "系列不再取旧 NFO, 这条待审不会再按旧 NFO 的值重定 (可在审核页驳回)"
                if r.field in NFO_NEVER_FIELDS
                else "两边的值不全, 离线无法重判",
            )
            for r in plan.unusable
        ]
        out += [
            self._verdict(r, number, RejudgeOutcome.KEEP, "字段被用户锁着或值已被改过, 留待人工")
            for r in plan.user_held
        ]
        out += [
            self._verdict(r, number, RejudgeOutcome.KEEP, "影片的值已不是导入写下的样子, 留待人工")
            for r in plan.touched
        ]
        if not plan.usable:
            return out
        asked_fields = {c.field for c in plan.asked}
        # 要问大模型的字段只计数; 其余字段用规则层结果定 (不套需要大模型答复的兜底规则).
        keep_idx = [i for i, r in enumerate(plan.usable) if r.field not in asked_fields]
        out += [
            self._verdict(r, number, RejudgeOutcome.NEEDS_MODEL, "规则判不定, 要大模型裁决 (重审不调大模型)")
            for r in plan.usable
            if r.field in asked_fields
        ]
        if not keep_idx:
            return out
        sub = dataclasses.replace(
            plan,
            usable=[plan.usable[i] for i in keep_idx],
            comparisons=[plan.comparisons[i] for i in keep_idx],
            asked=[],
        )
        done = await finish_rule_pass(sub, {}, min_confidence=hot.nfo_import.min_confidence)
        for review, comparison, new in zip(done.reviews, done.comparisons, done.decided, strict=True):
            if new.status is not NfoReviewStatus.LLM:
                out.append(self._verdict(review, number, RejudgeOutcome.KEEP, new.reason or "规则仍判不定, 留待人工"))
                continue
            decision = self._build_decision(review, comparison, new, sub, done)
            if decision is None:
                out.append(
                    self._verdict(
                        review, number, RejudgeOutcome.NEEDS_MODEL, "取值要经翻译 / 译名表, 重审不联网不调大模型"
                    )
                )
                continue
            assert review.id is not None
            self._decisions[review.id] = decision
            out.append(self._verdict(review, number, RejudgeOutcome.AUTO, new.reason))
        return out

    def _build_decision(
        self, review: NfoFieldReview, comparison: Any, new: Any, plan: RulePass, done: Any
    ) -> _Decision | None:
        raw, order = plan.raw, plan.order
        updates = None
        source = None
        final_actors: list[str] = []
        if new.choice not in (None, NfoReviewChoice.NFO):
            assert new.choice is not None and review.nfo_value is not None and review.online_value is not None
            nfo_side = comparison.nfo if comparison.nfo is not None else review.nfo_value
            online_side = (
                comparison.online
                if review.field is MetadataField.ACTORS and isinstance(comparison.online, list)
                else review.online_value
            )
            value = chosen_value(new.choice, nfo_side, online_side, comparison.majority)
            value = clean_chosen_tags(
                review.field,
                value,
                [self._hot.nfo.tags, NfoConfig().tags],
                plan.meta.number,
            )
            if review.field is MetadataField.ACTORS and isinstance(value, list) and isinstance(review.nfo_value, list):
                added, _ = adopted_extras(
                    plan.adopted, review.nfo_value, plan.male_removed.get(review.field, []), value
                )
                value = [*value, *added]
                final_actors = [str(n) for n in value]
            if review.field in _NEEDS_TRANSLATION and value != getattr(plan.meta, str(review.field), None):
                return None
            updates = metadata_update(review.field, value)
            if new.choice is NfoReviewChoice.UNION:
                site: str | None = NFO_SOURCE
            elif new.choice is NfoReviewChoice.CUSTOM:
                site = majority_site(site_evidence(review.evidence), value) or _online_source(review, raw, order)
            else:
                site = _online_source(review, raw, order)
            source = (str(review.field), site)
        evidence = None
        if review.field is MetadataField.ACTORS and review.field in (done.screens | done.tidies):
            new.evidence = clear_tidy_evidence(dict(review.evidence))
            new.nfo_value = list(review.nfo_value) if isinstance(review.nfo_value, list) else new.nfo_value
            if (screen := done.screens.get(review.field)) is not None:
                record_screen_evidence(new, screen)
            record_online_only(new, plan.online_only.get(review.field))
            tidy_ = merge_tidy(done.tidies.get(review.field, ActorTidy()), plan.male_removed.get(review.field, []))
            if tidy_.removed and isinstance(review.nfo_value, list):
                record_tidy_evidence(new, tidy_, review.nfo_value)
            if isinstance(review.nfo_value, list) and isinstance(review.online_value, list):
                blocked = adopted_extras(
                    plan.adopted, review.nfo_value, plan.male_removed.get(review.field, []), review.online_value
                )[1]
                record_adopted_male(new, blocked)
                kept = adopted_in_list(
                    plan.adopted,
                    review.nfo_value,
                    plan.male_removed.get(review.field, []),
                    review.online_value,
                    final_actors,
                )
                record_adopted(new, None, kept)
            evidence = new.evidence
        return _Decision(
            new=new,
            updates=updates,
            source=source,
            plan=plan,
            unlock=review.field in plan.ruled_fields,
            evidence=evidence,
        )

    # --- 落库 ---
    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        decision = self._decisions.get(verdict.row_id)
        if verdict.outcome is not RejudgeOutcome.AUTO or decision is None or verdict.metadata_id is None:
            return ApplyResult(applied=False)
        new = decision.new
        hook = _SettleHook(self, verdict, ctx, decision)
        settled = await ctx.repo.settle_nfo_review(
            verdict.row_id,
            metadata_id=verdict.metadata_id,
            status=new.status,
            choice=new.choice,
            confidence=new.confidence,
            reason=new.reason,
            updates=decision.updates,
            source=decision.source,
            actor_genders=genders_from_raw(decision.plan.raw),
            unlock=decision.unlock,
            evidence=decision.evidence,
            rejudge=hook,
        )
        if settled is None or hook.wrote is None:
            return ApplyResult(applied=False)
        # 日志与审核行同一写事务落库; 这里按 (类别, 任务, 行) 取回它的编号, 让任务结果里的撤销 / 日志链接带上 NFO 的改动.
        logs, _ = await ctx.repo.list_rejudge_log(
            kind=self.kind.value, task_id=ctx.task_id, row_id=verdict.row_id, include_undone=False, limit=1
        )
        return ApplyResult(applied=True, log_ids=[log.id for log in logs if log.id is not None])


class _SettleHook:
    """``settle_nfo_review`` 的写锁内钩子: 核对行版本、读旧值 / 旧来源 / 旧锁 / 旧评分, 写完后产生同事务的日志行."""

    def __init__(
        self, owner: NfoFieldRejudger, verdict: RejudgeVerdict, ctx: RejudgeContext, decision: _Decision
    ) -> None:
        self._owner = owner
        self._verdict = verdict
        self._ctx = ctx
        self._decision = decision
        self._before: dict[str, Any] = {}
        self._undo: dict[str, Any] | None = None
        self.wrote: bool | None = None

    def begin(self, review: NfoFieldReview, metadata: Metadata) -> bool:
        if (
            snapshot_of(review, _VERSION_COLUMNS) != self._verdict.snapshot
            or review.status is not NfoReviewStatus.PENDING
        ):
            return False
        field = str(review.field)
        self._before = capture(review, _CHANGE_COLUMNS)
        value = getattr(metadata, field, None)
        decision = self._decision
        if decision.updates or decision.unlock:  # 动影片取值 / 锁的才记撤销信息
            self._undo = {
                "undo": "nfo_value",
                "metadata_id": metadata.id,
                "field": field,
                "before_updates": metadata_update(review.field, value) if value is not None else {field: None},
                "before_source": (metadata.field_sources or {}).get(field),
                "before_locks": list(metadata.locked_fields or []),
                "before_rating": metadata.rating,
            }
        return True

    def finish(self, review: NfoFieldReview, metadata: Metadata) -> ReviewRejudgeLog:
        follow_ups: list[dict[str, Any]] = []
        if self._undo is not None:
            self._undo["after_value"] = getattr(metadata, str(review.field), None)
            follow_ups.append(self._undo)
        self.wrote = True
        return ReviewRejudgeLog(
            task_id=self._ctx.task_id,
            kind=self._owner.kind.value,
            row_table="nfo_field_reviews",
            row_id=self._verdict.row_id,
            outcome=self._verdict.outcome.value,
            reason=self._verdict.reason,
            before=self._before,
            after=capture(review, _CHANGE_COLUMNS),
            follow_ups=follow_ups,
        )
