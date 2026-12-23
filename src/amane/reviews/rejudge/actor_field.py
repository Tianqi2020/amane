"""演员字段待审的重审 (``actor_field_reviews``).

只用库里已存的数据 (演员资料里各站的原始快照、身份核对记录、库里影片), 不联网、不调大模型、不碰整理:

- **字段冲突 (CONFLICT)**: 先看给出候选取值的站点快照还在不在 (都不在了就撤回). 然后按「独立来源票数」重判
  (``aggregate/actor_identity.py::vote_fields`` 同一套: 互相抄的站算一票、有作品佐证的组优先; 库里已有的值,
  只有来源记录显示是多源核对或人工审定采用的, 才作为「库内」一票参与, 旧 NFO、单一来源、来源不明的不算):
  票数严格多的一方胜 -> ``auto_majority`` (库内值一方胜 = 保留库内值, 不写演员); 生日与身体数据平票 -> 按演员资料来源顺序取优先站的值
  -> ``auto_priority``; 但库内值卷进平票时不让来源覆盖它 (生日差 1 年以上、身体数据差出容差仍待人工审). 判定结果为自动时, 把胜出的值经 ``actor_corrections`` 写进演员 (可按批次还原, 字段已锁的不动),
  审核行记为已结案并保留各方候选, 用户可在审核页改判.
- **疑似错人 (SUSPECT)**: 不动 (只在快照已不在时撤回).
- **身份未核实 (UNVERIFIED)**: 用站点快照里的作品表与库里现有影片重新比对; 现在有重合 = 有了作品证据, 要重做一次演员刮削 (带缓存) 才能核实采用,
  报 ``needs_rescrape`` (离线不替它合并资料, 也不会自己排队). 没有作品表或仍无重合: 维持提示 (它早已不挡落盘).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ...aggregate.actor_identity import (
    LIBRARY_SITE,
    TIEBREAK_FIELDS,
    VOTE_FIELDS,
    Evidence,
    FieldVote,
    LibraryValue,
    apply_year_only_rule,
    assess_film_overlap,
    library_values,
    source_group,
    stored_values,
    vote_fields,
)
from ...aggregate.actor_vote import STORED_SITE
from ...aggregate.birthday_precision import PlaceholderTable
from ...aggregate.birthday_slip import slipped_placeholders
from ...crawlers.actor import ActorMetadata
from ...db.actor_person import locked_fields_of
from ...db.models import ActorFieldReview, ActorFieldReviewKind, ActorFieldReviewStatus
from ...db.repos.actor_field_reviews import (
    AUTO_MAJORITY,
    AUTO_PRIORITY,
    ActorCorrectionDraft,
    apply_corrections_in_session,
)
from ...handlers.birthday_placeholders import load_placeholder_table
from .base import RowRejudger
from .protocol import ApplyResult, RejudgeContext, RejudgeKind, RejudgeOutcome, RejudgeVerdict

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

ACTOR_FIELD_WITHDRAWN = "rejudge_withdrawn"
_NUMERIC_FIELDS = frozenset({"height", "bust", "waist", "hip"})


def vote_for_candidates(
    field: str,
    candidates: Mapping[str, Sequence[str]],
    *,
    order: Sequence[str],
    confirmed_sites: frozenset[str] = frozenset(),
    library: LibraryValue | None = None,
    stored: LibraryValue | None = None,
    tiers: Mapping[str, str] | None = None,
    placeholders: PlaceholderTable | None = None,
    height_gap: int = 10,
) -> FieldVote | None:
    """用审核行存的候选 (取值 -> 站点) 按现行计票规则重新定一次; 字段不参与计票或取值解析不了返回 ``None``.

    ``order`` 是演员资料来源顺序, 候选里不在其中的站排在最后. 与刮削时共用 ``vote_fields``, 容差与分组都一致.
    ``library`` 是当前库内值与来源 (``library_values`` 判过算一票的); 候选里记着的 ``LIBRARY_SITE`` 一项是当时的库内值, 不用,
    以现在库里的值为准.
    ``placeholders`` 是各站的生日占位写法: 候选里命中占位的生日按站降精度 (只有年份 / 年月), 与刮削时同一规则. 候选里代表库内现值的旧假站点 (``STORED_SITE``) 同样不计票.
    ``stored`` 是库里的现值 (不论核对过没有), 新值只有一个来源又与它差一年以上时仍按冲突转人工审 (Q207), 不被自动改判盖掉."""
    if field not in VOTE_FIELDS:
        return None
    results: dict[str, ActorMetadata] = {}
    demoted: dict[str, str] = {}
    lowered: dict[str, tuple[str, str]] = {}
    for value, sites in candidates.items():
        try:
            parsed: str | int = int(value) if field in _NUMERIC_FIELDS else value
        except ValueError:
            return None
        for site in sites:
            if site in (LIBRARY_SITE, STORED_SITE):
                continue
            site_value = parsed
            if field == "birthday" and placeholders and isinstance(parsed, str):
                site_value = placeholders.demote(site, parsed) or parsed
                if site_value != parsed:
                    demoted[parsed] = site_value
                    lowered[site] = (parsed, site_value)
            results[site] = ActorMetadata.model_validate({"name": "", field: site_value})
    if not results:
        return None
    given = {site: str(value) for value, sites in candidates.items() for site in sites if site in results}
    slipped = slipped_placeholders(given, lowered, source_group, confirmed_sites) if lowered else {}
    for site, (raw, reduced) in slipped.items():
        results[site] = ActorMetadata(name="", birthday=reduced)
        demoted.setdefault(raw, reduced)
    full_order = [*order, *(site for site in results if site not in order)]
    evidence = {site: (Evidence.CONFIRMED if site in confirmed_sites else Evidence.NONE) for site in results}
    if library is not None and str(library.value) in demoted:
        library = LibraryValue(demoted[str(library.value)], library.origin)
    lib = {field: library} if library is not None else None
    votes = vote_fields(
        results,
        evidence,
        order=full_order,
        fields=[field],
        tiebreak_fields=TIEBREAK_FIELDS,
        library=lib,
        stored={field: stored} if stored is not None else None,
        tiers=tiers,
        height_gap=height_gap,
    )
    # 生日只差年份的规则与刮削路径一致 (``aggregate/actor_identity.py::apply_year_only_rule``)
    apply_year_only_rule(votes)
    return votes.get(field)


class ActorFieldRejudger(RowRejudger):
    kind = RejudgeKind.ACTOR_FIELD
    table = "actor_field_reviews"
    version_columns = ("status", "resolution", "kind", "field", "candidates", "fingerprint", "actor_id")
    change_columns = ("status", "resolution", "resolved_at", "updated_at")

    def pending_where(self) -> list[Any]:
        return [ActorFieldReview.status == ActorFieldReviewStatus.PENDING]

    async def judge_rows(self, rows: Sequence[ActorFieldReview]) -> list[RejudgeVerdict]:
        order = [str(site) for site in self._hot.actor_scraping.profile_sites]
        placeholders = await load_placeholder_table(self._repo, self._hot.actor_scraping)
        out: list[RejudgeVerdict] = []
        actors: dict[int, Any] = {}
        records: dict[int, list[Any]] = {}
        for row in rows:
            assert row.id is not None
            row_id = row.id
            if row.actor_id not in actors:
                actors[row.actor_id] = await self._repo.get_actor(row.actor_id)
                records[row.actor_id] = await self._repo.list_actor_identity_records(row.actor_id)
            actor = actors[row.actor_id]
            subject = f"{actor.name if actor else row.actor_id} · {row.field}"
            outcome, reason, detail = RejudgeOutcome.KEEP, "站点结果仍在, 离线无法重判取值", {}
            if actor is None:
                reason = "演员已不存在"
            else:
                raw = actor.raw or {}
                if row.kind is ActorFieldReviewKind.CONFLICT:
                    outcome, reason, detail = self._judge_conflict(
                        row, actor, records[row.actor_id], order, placeholders
                    )
                elif row.kind is ActorFieldReviewKind.UNVERIFIED:
                    outcome, reason = await self._judge_unverified(row, actor)
                else:
                    site = row.field.partition(":")[2]
                    if site and site not in raw:
                        outcome, reason = RejudgeOutcome.WITHDRAW, f"站点 {site} 的快照已不在演员资料里"
            out.append(
                RejudgeVerdict(
                    row_id=row_id,
                    outcome=outcome,
                    subject=subject,
                    reason=reason,
                    detail=detail,
                    snapshot=self.row_snapshot(row),
                )
            )
        return out

    def _judge_conflict(
        self,
        row: ActorFieldReview,
        actor: Any,
        records: Sequence[Any],
        order: Sequence[str],
        placeholders: PlaceholderTable | None = None,
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        raw = actor.raw or {}
        sites = {s for given in row.candidates.values() for s in given}
        if sites and not any(s in raw for s in sites):
            return RejudgeOutcome.WITHDRAW, "给出候选取值的站点快照都已不在演员资料里", {}
        if row.field in locked_fields_of(actor):
            return RejudgeOutcome.WITHDRAW, "这个字段已被人工锁定, 以锁定值为准", {}
        confirmed = frozenset(r.site for r in records if r.evidence == Evidence.CONFIRMED.value)
        library = library_values(
            {row.field: getattr(actor, row.field, None)},
            actor.field_sources or {},
            fields=[row.field],
        ).get(row.field)
        stored = stored_values(
            {row.field: getattr(actor, row.field, None)}, actor.field_sources or {}, fields=[row.field]
        ).get(row.field)
        vote = vote_for_candidates(
            row.field,
            row.candidates,
            order=order,
            confirmed_sites=confirmed,
            library=library,
            stored=stored,
            tiers=self._hot.actor_scraping.birthday_source_tiers,
            placeholders=placeholders,
            height_gap=self._hot.actor_scraping.height_review_gap_cm,
        )
        if vote is None:
            return RejudgeOutcome.KEEP, "站点结果仍在, 离线无法重判取值", {}
        if vote.conflict:
            if vote.single_source:
                return (
                    RejudgeOutcome.KEEP,
                    "新值只有一个来源, 与库内值相差一年以上, 库内值不是多源核对或人工审定采用的, 只能人工定",
                    {},
                )
            return (
                RejudgeOutcome.KEEP,
                "各方独立来源票数仍相同, 且库内值卷在其中 (与库内值差得多又没有作品佐证, 不让来源覆盖), 只能人工定"
                if LIBRARY_SITE in {s for given in vote.candidates.values() for s in given}
                else "各方独立来源票数仍相同",
                {},
            )
        resolution = AUTO_PRIORITY if vote.tiebreak else AUTO_MAJORITY
        kept_library = vote.winner_site == LIBRARY_SITE
        how = (
            vote.tie_reason
            if vote.tiebreak
            else (
                "库内值一方票数严格多, 保留库内值"
                if kept_library
                else f"独立来源票数严格多的一方胜 ({vote.winner_site} 一方)"
            )
        )
        detail = {
            "resolution": resolution,
            "field": row.field,
            "winner": None if kept_library else vote.winner,  # 保留库内值: 不写演员, 只结案
            "winner_site": vote.winner_site,
            "actor_id": row.actor_id,
        }
        return RejudgeOutcome.AUTO, f"{how}, 采用 {vote.winner}", detail

    async def _judge_unverified(self, row: ActorFieldReview, actor: Any) -> tuple[RejudgeOutcome, str]:
        site = row.field.partition(":")[2]
        snapshot = (actor.raw or {}).get(site)
        if not site or not isinstance(snapshot, dict):
            return RejudgeOutcome.WITHDRAW, f"站点 {site} 的快照已不在演员资料里"
        try:
            meta = ActorMetadata.model_validate(snapshot)
        except ValueError:
            return RejudgeOutcome.KEEP, "站点快照读不出来, 离线无法重判"
        if not (meta.film_numbers or meta.film_titles):
            return RejudgeOutcome.KEEP, "站点快照没有作品表, 没有作品证据可查 (只作提示, 不挡落盘)"
        refs = await self._repo.get_actor_film_refs(actor.id)
        assessment = assess_film_overlap(meta, refs)
        if assessment.evidence is Evidence.CONFIRMED:
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                f"站点作品表现在与库里影片重合 {assessment.common} 部, 有作品证据了; 重做一次演员刮削 (带缓存) 才能核实采用",
            )
        return RejudgeOutcome.KEEP, "站点作品表与库里影片仍无重合, 没有作品证据 (只作提示, 不挡落盘)"

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[ActorFieldReview], None]:
        from ...db.repo_types import _utcnow

        resolution = str(verdict.detail.get("resolution") or ACTOR_FIELD_WITHDRAWN)

        def mutate(row: ActorFieldReview) -> None:
            now = _utcnow()
            row.status = ActorFieldReviewStatus.RESOLVED
            row.resolution = resolution
            row.resolved_at = now
            row.updated_at = now

        return mutate

    def in_transaction_for(
        self, verdict: RejudgeVerdict, ctx: RejudgeContext
    ) -> Callable[[AsyncSession], Awaitable[Sequence[dict[str, Any]]]] | None:
        """AUTO 采用来源的值: 写纠正行与审核行结案、重审日志同一个写事务 (一起成功或一起回滚, 不会行已结案而演员的值没改).

        胜出的值经 ``actor_corrections`` 写进演员 (记原值与依据, 可按批次还原; 值已相同或字段已锁的自动跳过); 日志的 follow_ups
        记下批次与纠正行, 撤销时连演员的值一并还原."""
        detail = verdict.detail
        winner = detail.get("winner")
        if verdict.outcome is not RejudgeOutcome.AUTO or winner is None:
            return None
        batch = f"rejudge-actor-field-{ctx.task_id or 'manual'}"
        draft = ActorCorrectionDraft(
            kind="field",
            actor_id=int(detail["actor_id"]),
            target=str(detail["field"]),
            new_value=winner,
            reason=verdict.reason,
            evidence={"resolution": detail.get("resolution"), "winner_site": detail.get("winner_site")},
            new_source=str(detail["winner_site"]) if detail.get("winner_site") else None,
        )

        async def write(session: AsyncSession) -> Sequence[dict[str, Any]]:
            corrected = await apply_corrections_in_session(session, batch, [draft], applied_by="review_rejudge")
            return [{"undo": "actor_corrections", "batch": batch, "ids": corrected.ids}] if corrected.ids else []

        return write

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        result = await super().apply(verdict, ctx)
        if result.applied and result.log_ids:
            log = await ctx.repo.get_rejudge_log(result.log_ids[0])
            if log is not None:
                result.follow_ups.extend(log.follow_ups)
        return result
