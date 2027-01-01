"""演员字段待审的重审 (``actor_field_reviews``).

只用库里已存的数据 (演员资料里各站的原始快照、身份核对记录、库里影片), 不联网、不调大模型、不碰整理:

- **字段冲突 (CONFLICT)**: 先看给出候选取值的站点快照还在不在 (都不在了就撤回). 然后按「独立来源票数」重判
  (``aggregate/actor_identity.py::vote_fields`` 同一套: 互相抄的站算一票、有作品佐证的组优先; 库里已有的值,
  只有来源记录显示是多源核对或人工审定采用的, 才作为「库内」一票参与, 旧 NFO、单一来源、来源不明的不算):
  票数严格多的一方胜 -> ``auto_majority`` (库内值一方胜 = 保留库内值, 不写演员); 生日与身体数据平票 -> 按演员资料来源顺序取优先站的值
  -> ``auto_priority``; 但库内值卷进平票时不让来源覆盖它 (生日差 1 年以上、身体数据差出容差仍待人工审). 判定结果为自动时, 把胜出的值经 ``actor_corrections`` 写进演员 (可按批次还原, 字段已锁的不动),
  审核行记为已结案并保留各方候选, 用户可在审核页改判.
- **身份未核实 (UNVERIFIED) 与疑似错人 (SUSPECT)**: 按 ``aggregate/actor_unverified.py`` 定: 快照没了、页面已核对通过或已判不是她 -> 撤回;
  现在和库里影片重合、或经她核对通过的页面能证明 (人物编号 / 作品表) -> ``needs_rescrape``, 排一次只用缓存的离线演员重算 (不联网) 采用;
  其余 -> 结案 ``auto_no_evidence`` (不采用, 写依据). 依据变了下次重算改写结案行.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

import structlog

from ...aggregate.actor_conflict_settle import MEASUREMENTS, SETTLED_FIELDS, Settled, settle_conflict, user_decided
from ...aggregate.actor_identity import (
    BODY_HELD,
    CLAIM_HELD,
    FILL_ONLY,
    LIBRARY_SITE,
    TIEBREAK_FIELDS,
    VOTE_FIELDS,
    Evidence,
    FieldVote,
    LibraryValue,
    apply_year_only_rule,
    assess_film_overlap,
    fold_number,
    group_birthday_conflict,
    group_birthday_holds,
    identity_key,
    library_values,
    source_group,
    stored_values,
    vote_fields,
)
from ...aggregate.actor_unverified import (
    COMPILATION_ACTORS,
    chain_evidence,
    closing_reason,
    evidence_digest,
    rules_out,
)
from ...aggregate.actor_vote import STORED_SITE, heights_apart
from ...aggregate.birthday_precision import PlaceholderTable, lone_new_year, new_year_reduced, shift_survivors
from ...aggregate.birthday_slip import SHIFTED_SITES, slipped_placeholders, unshifted_birthday
from ...crawlers.actor import ActorMetadata
from ...db.actor_person import locked_fields_of
from ...db.alias_films import ALIAS_REVIEW_PREFIX
from ...db.models import ActorFieldReview, ActorFieldReviewKind, ActorFieldReviewStatus
from ...db.repos.actor_field_reviews import (
    AUTO_MAJORITY,
    AUTO_PRIORITY,
    NAME_OVERLAP_FIELD,
    SPLIT_REVIEW_FIELD,
    UNMERGE_REVIEW_PREFIX,
    ActorCorrectionDraft,
    ActorFieldReviewDraft,
    apply_corrections_in_session,
    draft_fingerprint,
)
from ...handlers.birthday_placeholders import load_placeholder_table
from ...utils.dates import date_precision
from .base import RowRejudger
from .protocol import ApplyResult, RejudgeContext, RejudgeKind, RejudgeOutcome, RejudgeVerdict

if TYPE_CHECKING:
    from sqlmodel.ext.asyncio.session import AsyncSession

ACTOR_FIELD_WITHDRAWN = "rejudge_withdrawn"
_NUMERIC_FIELDS = frozenset({"height", "bust", "waist", "hip"})

logger = structlog.get_logger()


def _parse_snapshot(site: str, snapshot: Mapping[str, Any]) -> ActorMetadata | None:
    """(fork) 一个站的演员快照; 读不出来记 warning 后返回 ``None`` (这个站不参与本次判定)."""
    try:
        return ActorMetadata.model_validate(snapshot)
    except ValueError as exc:  # 只记类型: 校验错误的文字带快照内容
        logger.warning("actor field rejudge: snapshot unreadable", site=site, error=type(exc).__name__)
        return None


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
    ``stored`` 是库里的现值 (不论核对过没有), 新值只有一个来源又与它差一年以上时仍按冲突转人工审 (Q207), 不被自动改判盖掉.
    (fork, Q538 第四轮) 候选里 xslist (``birthday_slip.SHIFTED_SITES``) 的完整生日是挪后一天的值: 与刮削一样先换回页面原值判占位,
    没降精度的再照挪后的值计票 (``birthday_precision.shift_survivors``)."""
    if field not in VOTE_FIELDS:
        return None
    results: dict[str, ActorMetadata] = {}
    demoted: dict[str, str] = {}
    lowered: dict[str, tuple[str, str]] = {}
    lone: Mapping[str, str] = {}
    pages: dict[str, str] = {}  # (fork, Q538 第四轮) 生日: 站点 -> 页面原值 (候选里 xslist 是挪后一天的值)
    if field == "birthday":
        pages = {
            s: unshifted_birthday(s, value) or value
            for value, sites in candidates.items()
            for s in sites
            if s not in (LIBRARY_SITE, STORED_SITE)
        }
        lone = lone_new_year(dict(pages), source_group)  # (fork) 单一来源的 1 月 1 日只算到年份
    for value, sites in candidates.items():
        try:
            parsed: str | int = int(value) if field in _NUMERIC_FIELDS else value
        except ValueError:
            return None
        for site in sites:
            if site in (LIBRARY_SITE, STORED_SITE):
                continue
            page = pages.get(site, parsed)
            site_value = page
            if site in lone and isinstance(page, str) and lone[site] == page:
                site_value = new_year_reduced(page)
                lowered[site] = (page, site_value)
            elif field == "birthday" and placeholders and isinstance(page, str):
                site_value = placeholders.demote(site, page) or page
                if site_value != page:
                    lowered[site] = (page, site_value)
            if site in lowered:  # 库内值与页面原值或候选里的值 (xslist 挪后的) 相同的一起降
                demoted[str(page)] = demoted[str(parsed)] = str(site_value)
            results[site] = ActorMetadata.model_validate({"name": "", field: site_value})
    if not results:
        return None
    given = {
        site: pages.get(site, str(value)) for value, sites in candidates.items() for site in sites if site in results
    }
    slipped = slipped_placeholders(given, lowered, source_group, confirmed_sites) if lowered else {}
    shown = {site: str(value) for value, sites in candidates.items() for site in sites if site in results}
    for site, (raw, reduced) in slipped.items():
        results[site] = ActorMetadata(name="", birthday=reduced)
        demoted.setdefault(raw, reduced)
        demoted.setdefault(shown[site], reduced)
    if field == "birthday":  # (fork, Q538) 占位按页面原值判过之后, 没降精度的照挪后的值计票
        for site, day in shift_survivors(given, {*lowered, *slipped}, source_group).items():
            results[site] = ActorMetadata(name="", birthday=day)
            if date_precision(day) != "day":
                demoted.setdefault(given[site], day)
                demoted.setdefault(shown[site], day)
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
    change_columns = ("status", "resolution", "fingerprint", "reason", "resolved_at", "updated_at")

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
            elif row.field.startswith(ALIAS_REVIEW_PREFIX):  # (fork) 按别名认的片: 要人定, 或等资料刮削改认后结案
                reason = "这几部片是不是她的要人定"
            elif row.field == NAME_OVERLAP_FIELD:  # (fork)
                reason = "现名要人定: 几个名字的使用时间重叠, 或新名像回到旧名 / 与现名写法相近"
            elif row.field.startswith(UNMERGE_REVIEW_PREFIX):  # (fork)
                reason = "要不要撤回这次合并要人定 (没有自动撤回的原因见待审行)"
            else:
                if row.kind is ActorFieldReviewKind.CONFLICT:
                    restored = await self._repo.restored_actor_values(row.actor_id)
                    decided = user_decided(
                        {row.field: getattr(actor, row.field, None)}, actor.field_sources or {}, restored.fields
                    )
                    outcome, reason, detail = self._judge_conflict(
                        row, actor, records[row.actor_id], order, placeholders, row.field in decided
                    )
                else:
                    outcome, reason, detail = await self._judge_source(row, actor, records[row.actor_id])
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
        decided: bool = False,
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        raw = actor.raw or {}
        sites = {s for given in row.candidates.values() for s in given}
        if sites and not any(s in raw for s in sites):
            return RejudgeOutcome.WITHDRAW, "给出候选取值的站点快照都已不在演员资料里", {}
        if row.field in locked_fields_of(actor):
            return RejudgeOutcome.WITHDRAW, "这个字段已被人工锁定, 以锁定值为准", {}
        if row.field == "height" and heights_apart(row.candidates, self._hot.actor_scraping.height_review_gap_cm):
            return RejudgeOutcome.KEEP, "各来源给出的身高差到了进审核的门槛, 只能人工定", {}  # (fork, Q587)
        contradiction = (  # (fork) 胜出值出自维基这组时留给人工, 下面两处自动结案前各看一次
            self._group_contradiction(raw, records, placeholders) if row.field == "birthday" else None
        )
        held = (
            RejudgeOutcome.KEEP,
            "胜出的值出自维基条目, 而条目自己的生日前后不一, 没有别的独立来源支持, 只能人工定",
            {},
        )
        confirmed = frozenset(r.site for r in records if r.evidence == Evidence.CONFIRMED.value)
        fill = {r.site for r in records if (r.detail or {}).get(FILL_ONLY)}  # (fork) 只填空的页不投票
        candidates = {
            value: kept for value, given in row.candidates.items() if (kept := [s for s in given if s not in fill])
        }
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
            candidates,
            order=order,
            confirmed_sites=confirmed,
            library=library,
            stored=stored,
            tiers=self._hot.actor_scraping.birthday_source_tiers,
            placeholders=placeholders,
            height_gap=self._hot.actor_scraping.height_review_gap_cm,
        )
        if row.field in SETTLED_FIELDS and (
            vote is None or vote.conflict or row.field in MEASUREMENTS  # (fork) 按规则定, 见 actor_conflict_settle
        ):
            settled = self._settle(
                row, actor, records, order, stored or library, library is not None, placeholders, decided
            )
            if settled is not None:
                if contradiction and group_birthday_holds(
                    contradiction, settled.winner, settled.winner_site, stored or library
                ):
                    return held
                kept = settled.winner_site == LIBRARY_SITE
                return (
                    RejudgeOutcome.AUTO,
                    settled.reason,
                    {
                        "resolution": AUTO_MAJORITY,
                        "field": row.field,
                        "winner": None if kept else settled.winner,
                        "winner_site": settled.winner_site,
                        "actor_id": row.actor_id,
                    },
                )
        if (
            decided
            and vote is not None
            and not vote.conflict
            and str(vote.winner) != str(getattr(actor, row.field, None))
        ):
            return RejudgeOutcome.KEEP, "库里现值是用户定的, 不由程序换掉", {}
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
        if contradiction and group_birthday_holds(contradiction, vote.winner, vote.winner_site, stored or library):
            return held  # (fork)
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

    @staticmethod
    def _group_contradiction(
        raw: Mapping[str, Any], records: Sequence[Any], placeholders: PlaceholderTable | None
    ) -> Collection[str] | None:
        unused = {r.site for r in records if r.status and r.status != "accepted"}
        metas: dict[str, ActorMetadata] = {}
        for site, snapshot in raw.items():
            if site in unused or not isinstance(snapshot, dict):
                continue
            meta = _parse_snapshot(site, snapshot)
            if meta is not None and not (placeholders and meta.birthday and placeholders.demote(site, meta.birthday)):
                metas[site] = meta
        found = group_birthday_conflict(metas)
        return found[0] if found else None

    def _settle(
        self,
        row: ActorFieldReview,
        actor: Any,
        records: Sequence[Any],
        order: Sequence[str],
        stored: LibraryValue | None,
        verified: bool,
        placeholders: PlaceholderTable | None,
        decided: bool = False,
    ) -> Settled | None:
        """(fork) 用本人各站快照 (身份核对没通过的不算) 定生日 / 三围的冲突.

        (fork, Q538 第四轮) 快照是页面原值: 占位按原值判完之后, 和刮削一样把 xslist 没降精度的生日挪一天再定."""
        unused = {  # 只填空的页 (``FILL_ONLY``) 不参与定值
            r.site for r in records if (r.status and r.status != "accepted") or (r.detail or {}).get(FILL_ONLY)
        }
        metas: dict[str, ActorMetadata] = {}
        written: dict[str, str | None] = {}  # (fork) 站点 -> 页面原值生日
        demoted: dict[str, tuple[str, str]] = {}  # (fork) 降过精度的站 -> (原值, 降后的值)
        for site, snapshot in (actor.raw or {}).items():
            if site in unused or not isinstance(snapshot, dict):
                continue
            meta = _parse_snapshot(site, snapshot)
            if meta is None:
                continue
            written[site] = meta.birthday
            if placeholders and meta.birthday and (lowered := placeholders.demote(site, meta.birthday)):
                if lowered != meta.birthday:
                    demoted[site] = (meta.birthday, lowered)
                meta = meta.model_copy(update={"birthday": lowered})
            metas[site] = meta
        for site, value in lone_new_year({s: m.birthday for s, m in metas.items()}, source_group).items():  # (fork)
            reduced = new_year_reduced(value)
            demoted[site] = (value, reduced)
            metas[site] = metas[site].model_copy(update={"birthday": reduced})
        evidence = {r.site: Evidence(r.evidence) for r in records if r.evidence}
        # (fork, Q538) xslist 写着别站占位日期的前一天: 与刮削一样降精度, 不能挪成那个占位日期
        confirmed = {site for site, found in evidence.items() if found is Evidence.CONFIRMED}
        for site, (value, reduced) in slipped_placeholders(written, demoted, source_group, confirmed).items():
            if site in SHIFTED_SITES:
                demoted[site] = (value, reduced)
                metas[site] = metas[site].model_copy(update={"birthday": reduced})
        for site, day in shift_survivors(written, demoted, source_group).items():  # (fork, Q538)
            metas[site] = metas[site].model_copy(update={"birthday": day})
        return settle_conflict(
            row.field,
            metas,
            evidence=evidence,
            stored=stored,
            order=order,
            tiers=self._hot.actor_scraping.birthday_source_tiers,
            verified=verified,
            decided=decided,
            filled=getattr(actor, row.field, None),  # (fork)
        )

    async def _judge_source(
        self, row: ActorFieldReview, actor: Any, records: Sequence[Any]
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        """(fork) 来源页面待审 (``UNVERIFIED`` / ``SUSPECT``), 规则见 ``aggregate/actor_unverified.py``."""
        if row.field == SPLIT_REVIEW_FIELD:
            return RejudgeOutcome.KEEP, "是不是混了两个人要人定: 拆开, 或确认就是一个人", {}
        site = row.field.partition(":")[2]
        snapshot = (actor.raw or {}).get(site)
        if not site or not isinstance(snapshot, dict):
            return RejudgeOutcome.WITHDRAW, f"站点 {site} 的快照已不在演员资料里", {}
        record = next((r for r in records if r.site == site), None)
        if record is not None and record.status in ("accepted", "foreign"):
            done = "核对通过" if record.status == "accepted" else "判定不是她"
            return RejudgeOutcome.WITHDRAW, f"{site} 页面现在已{done}: {record.reason}", {}
        meta = _parse_snapshot(site, snapshot)
        if meta is None:
            return RejudgeOutcome.KEEP, "站点快照读不出来, 离线无法重判", {}
        verified: dict[str, ActorMetadata] = {}
        for other in records:
            page = (actor.raw or {}).get(other.site)
            if (
                other.status == "accepted"
                and other.evidence == Evidence.CONFIRMED.value
                and isinstance(page, dict)
                and (parsed := _parse_snapshot(other.site, page))
            ):
                verified[other.site] = parsed
        refs = await self._repo.get_actor_film_refs(actor.id)
        adopted: dict[str, ActorMetadata] = {}
        for other in records:
            page = (actor.raw or {}).get(other.site)
            if (
                other.status == "accepted"
                and not (other.detail or {}).get(FILL_ONLY)
                and isinstance(page, dict)
                and (parsed := _parse_snapshot(other.site, page))
            ):
                adopted[other.site] = parsed
        shared = await self._repo.films_listed_by_many(
            {fold_number(n) for n in meta.film_numbers if n}, actors=COMPILATION_ACTORS
        )
        assessment = assess_film_overlap(meta, refs)
        claimed = record is not None and bool((record.detail or {}).get(CLAIM_HELD))  # 别人也采用着的页面不只看重合
        proof = chain_evidence(site, meta, verified, refs, actor.name, adopted=adopted, shared=shared)
        if proof is not None and proof.weak and assessment.evidence is not Evidence.CONFIRMED:
            return RejudgeOutcome.KEEP, f"{proof.reason}, 不够认定又没有旁证: 留给人工", {}
        if not claimed and (
            assessment.evidence is Evidence.CONFIRMED
            or (assessment.evidence is Evidence.NONE and proof is not None and identity_key(meta.name or "") != "")
        ):
            why = assessment.reason if assessment.evidence is Evidence.CONFIRMED else proof.reason if proof else ""
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                f"{why}: 有证据了, 按缓存重算一次演员资料采用",
                {"recheck_actor": row.actor_id},
            )
        if record is not None and (record.detail or {}).get(BODY_HELD) and not rules_out(meta, verified, refs):
            return RejudgeOutcome.KEEP, f"{record.reason}: 留给人工", {}
        resolution, reason = closing_reason(
            meta, verified, refs, record.reason if record else row.reason, (record.detail or {}) if record else {}
        )
        base = draft_fingerprint(ActorFieldReviewDraft(row.field, row.kind, row.candidates, None, ""))
        fingerprint = f"{base}+{evidence_digest(meta, verified, refs)}"
        assert row.id is not None
        if await self._repo.actor_field_close_undone(row.id, fingerprint):
            return RejudgeOutcome.KEEP, "撤销过这次结案, 依据没变, 留给人定", {}
        return RejudgeOutcome.AUTO, reason, {"resolution": resolution, "fingerprint": fingerprint}

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[ActorFieldReview], None]:
        from ...db.repo_types import _utcnow

        resolution = str(verdict.detail.get("resolution") or ACTOR_FIELD_WITHDRAWN)

        def mutate(row: ActorFieldReview) -> None:
            now = _utcnow()
            row.status = ActorFieldReviewStatus.RESOLVED
            row.resolution = resolution
            if fingerprint := verdict.detail.get("fingerprint"):
                row.fingerprint = str(fingerprint)
                row.reason = verdict.reason  # 结案依据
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
