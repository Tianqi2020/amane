"""分类重名待审的重审 (``facet_dedup_reviews``): 只处理逐条追加的两类来源, 其余来源由查重任务整体重算.

- ``sougouwiki`` (演员刮削 / 存量核对时, 页面标题里的另一艺名): 用演员库里已存的 sougouwiki 快照 (``Actor.raw``)、身份记录
  (``actor_identity_records``)、影片关联与「用户判过 / 钉住」按 ``StageNameUpdater`` 的口径重判, 两个方向都试 (页面可能属于任一方):
  无快照 -> 需重刮 (演员刮削); 名字已不存在 / 用户判过不是同一个 / 页面所属演员的 sougouwiki 结果未被采信 / 页面标题已不列出另一方 -> 撤回;
  结果被采信、别名未锁、没被钉住、独立作品佐证不少于 ``MIN_MERGE_FILMS`` -> 自动合并 (``archive_actors=True``, 可撤销, 默认不排 NFO 同步);
  独立作品不足时看**第二条独立证据** (``aggregate/actor_second_evidence.py``, 只读库里已存的其它站快照): 另一个站点组的页面同时列出两边的名字 /
  站点 id 一致 / 页面作品表列出对方独有的影片, 任一成立且没有反证 (同站 id 不同) 同样自动合并, 依据写进合并记录; 没有或有反证的仍交人工;
  其余不动.
- 一方在库里没有作品 (``has_no_films``) 的撤回规则只作用于 ``sougouwiki`` 来源; ``site_id`` 来源的待审不看作品数 (站点 id 一致本身就是证据).
- ``unmask`` (非演员, 打码 / 通配写法并入完整写法): 按 ``mask_candidates`` + ``mask_auto_verdict`` 现行规则对组内名字重算; 现行规则下能自动合并的 (和谐打码只对上一个完整写法、占位符 / 数字有同 DMM 系列编号或共同片商, 且无编号 / 片商冲突) -> 自动合并 (可撤销);
  通配对上多个不同完整写法且词表定不了 (多种意思) -> 旧的整组待审撤回, 改成逐个完整写法各提一条、不给建议名 (重跑分类查重生成).
- ``site_id`` (资料站 id 核对): 用 ``judge_actor_duplicates`` 对全库重判 (不核交叉署名, 所以不会自动合并); 这两个演员已不在任何候选组里 -> 撤回.
- (fork) ``cast_name`` (演员刮削: 靠影片侧证据采信的页面名字是另一位演员的名字): 只有单人片署名证据够的自动合并 (``actor_cast_namesake.namesake_merge``, 可撤销), 其余只撤回不合并. 名字已不存在 / 用户判过 / 一方没有作品 -> 撤回;
  任一方靠影片侧证据采信的站点快照仍命中对方时, 连接按 ``StageNameUpdater.link_weakness`` 判: 有一条可靠就保持待审, 命中的全是多人共用别名 /
  短假名 -> 撤回; 找不到命中对方的快照时不离线判, 保持.
- (fork) ``cast_name`` 与 ``site_id`` 待审里一位是影片名单写错一个字建出来的 (``actor_cast_namesake.miscredit_merge``) -> 自动合并;
  ``cast_name`` 待审里各站给两人各立一页 (``actor_borrowed_name.separate_people``) 且同片名单并列两人的 -> 记为不是同一人; 只有前者的撤回.
- (fork) 单人片署名投票 (``actor_cast_namesake.pair_votes``): 现在仍有票的保持待审, 下一条的推断也不撤它; 凭票提的行 (``affected[NAMESAKE_KEY]``) 票没了、页面也连不上 -> 撤回.
- (fork) 演员的待审按上面判为保持的, 再看库里材料是否已说明不构成同一人的证据 (``aggregate/actor_pair_settle.py``, 与提待审同一口径) -> 撤回.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import structlog
from pydantic import ValidationError

from ... import task_issues
from ...aggregate.actor_dup import (
    NO_CROSS_CREDIT_REASON,
    ActorDupInput,
    DupGroup,
    FilmCredits,
    Verdict,
    judge_actor_duplicates,
)
from ...aggregate.actor_identity import SiteStatus, page_entity_names  # (fork)
from ...aggregate.actor_second_evidence import UNTRUSTED_STATUSES
from ...aggregate.name_strength import is_generic_name
from ...aggregate.unmask import MASK_CHARS, UnmaskOptions
from ...crawlers.actor import ActorMetadata
from ...db.actor_person import locked_fields_of
from ...db.models import Actor, FacetDedupReview, FacetDedupSource, FacetDedupStatus, FacetKind, TaskType
from ...db.repo_types import NAMESAKE_KEY, _utcnow
from ...db.repos.facet_dedup_reviews import pending_evidence
from ...enum_text import enum_text  # (fork)
from ...enums import ActorField, SiteName
from ...handlers.actor_borrowed_name import DECLINE_PREFIX, co_listed_films, separate_people  # (fork)
from ...handlers.actor_cast_namesake import describe_votes, miscredit_merge, namesake_merge, votes_between  # (fork)
from ...handlers.actor_dup_refine import RefinedAction, conflicting_merges, demote, kept_by_votes, refine_group
from ...handlers.actor_official_name import official_name_of  # (fork)
from ...handlers.actor_stage_name import MIN_MERGE_FILMS, UNBACKED_PAGE, StageNameUpdater
from ...handlers.facet_dedup import (
    FacetDedupHandler,
    SeriesEvidence,
    load_series_evidence,
    mask_auto_verdict,
    mask_candidates,
)
from ...handlers.facet_official_ids import OFFICIAL_ID_KINDS, judge_official  # (fork)
from ...handlers.nfo_field_sync import nfo_sync_payload
from ...handlers.nfo_follow import follow_nfo
from ...utils.jp_variants import to_standard
from ...utils.name_key import match_key
from .base import RowRejudger
from .protocol import (
    ApplyResult,
    RejudgeContext,
    RejudgeKind,
    RejudgeOutcome,
    RejudgeVerdict,
)

logger = structlog.get_logger()

WITHDRAW_PREFIX = "重审撤回: "
_UNTRUSTED = UNTRUSTED_STATUSES
_SOUGOUWIKI = str(SiteName.SOUGOUWIKI)


def _meta_of(actor: Actor) -> ActorMetadata | None:
    payload = (actor.raw or {}).get(_SOUGOUWIKI)
    if not isinstance(payload, dict):
        return None
    try:
        return ActorMetadata.model_validate(payload)
    except ValidationError:
        return None


def _metas_of(actor: Actor) -> dict[str, ActorMetadata]:
    """(fork) 演员 ``raw`` 里能解析成档案的各站快照."""
    out: dict[str, ActorMetadata] = {}
    for site, payload in (actor.raw or {}).items():
        if isinstance(payload, dict):
            try:
                out[site] = ActorMetadata.model_validate(payload)
            except ValidationError:
                continue
    return out


@dataclass
class _DupIndex:
    by_id: dict[int, ActorDupInput]
    groups: dict[frozenset[str], DupGroup]
    updater: StageNameUpdater


class FacetDedupRejudger(RowRejudger):
    kind = RejudgeKind.FACET_DEDUP
    table = "facet_dedup_reviews"
    version_columns = ("status", "names", "counts", "reason", "source", "suggested_canonical", "decided_at")
    change_columns = ("status", "reason", "decided_at")

    def pending_where(self) -> list[Any]:
        return [FacetDedupReview.status == FacetDedupStatus.PENDING]

    async def judge_rows(self, rows: Sequence[FacetDedupReview]) -> list[RejudgeVerdict]:
        updater = StageNameUpdater(self._repo, self._hot)
        declined = await self._repo.list_facet_dedup_declined(FacetKind.ACTOR)
        dup_index: _DupIndex | None = None
        series_ctx: SeriesEvidence | None = None
        out: list[RejudgeVerdict] = []
        for row in rows:
            assert row.id is not None
            if row.source is FacetDedupSource.SOUGOUWIKI and row.kind is FacetKind.ACTOR:
                outcome, reason, detail = await self._judge_sougouwiki(row, updater, declined)
            elif row.source is FacetDedupSource.SITE_ID and row.kind is FacetKind.ACTOR:
                if dup_index is None:
                    dup_index = await self._dup_index(updater)
                outcome, reason, detail = await self._judge_site_id(row, dup_index, declined)
            elif row.source is FacetDedupSource.CAST_NAME and row.kind is FacetKind.ACTOR:  # (fork)
                outcome, reason, detail = await self._judge_cast_name(row, updater, declined)
            elif row.source is FacetDedupSource.UNMASK and row.kind is not FacetKind.ACTOR:
                if series_ctx is None:
                    series_ctx = await self._series_context()
                outcome, reason, detail = await self._judge_unmask_group(row, series_ctx)
            elif row.kind in OFFICIAL_ID_KINDS:  # (fork)
                outcome, reason, detail = await judge_official(row, self._hot)
            else:
                outcome, reason, detail = (
                    RejudgeOutcome.KEEP,
                    f"来源为「{enum_text(row.source)}」的待审由分类查重任务整体重算, 重审不处理",
                    {},
                )
            if detail.pop("link_lost", False) and len(sources := [s.value for s, _ in pending_evidence(row)]) > 1:
                # (fork, 审查第 3 轮) 这一来源的证据不成立了, 行上还有别的来源的证据: 不撤
                outcome = RejudgeOutcome.KEEP
                reason = f"{reason}; 但另有证据 ({'、'.join(sources[1:])}), 仍交人工"
            if (
                outcome in (RejudgeOutcome.KEEP, RejudgeOutcome.NEEDS_RESCRAPE) and row.kind is FacetKind.ACTOR
            ):  # (fork)
                if len(set(row.names)) < 2:
                    outcome, reason = RejudgeOutcome.WITHDRAW, "两个名字已是同一位演员 (改过名 / 合并过)"
                elif (settled := await updater.settled_names(row.names)) is not None:
                    if (
                        link := await self._official_link(row)
                        or await self._namesake_link(row)
                        or await self._shared_id_link(row, updater)
                    ):
                        reason = f"{reason}; {link}"
                    else:
                        outcome, reason = RejudgeOutcome.WITHDRAW, settled
            out.append(
                RejudgeVerdict(
                    row_id=row.id,
                    outcome=outcome,
                    subject=f"{row.kind.value}: {' / '.join(row.names)}",
                    reason=reason,
                    detail={"source": row.source.value, **detail},
                    snapshot=self.row_snapshot(row),
                )
            )
        if dup_index is None and any(v.outcome is RejudgeOutcome.AUTO and "ids" in v.detail for v in out):  # (fork)
            dup_index = await self._dup_index(updater)
        if dup_index is not None:
            out = await self._cross_check_merges(out, dup_index)
        return out

    async def _official_link(self, row: FacetDedupReview) -> str | None:
        """(fork) 官方出演者栏现在仍把一方的影片署成另一方的名字 (``unify_official_name`` 因名字被占而记的待审): 材料说明不了, 留给人工."""
        if FacetDedupSource.RULE not in {source for source, _ in pending_evidence(row)}:
            return None
        for actor in await self._repo.get_actors_by_names(row.names):
            if actor.id is None or (found := await official_name_of(self._repo, actor.id)) is None:
                continue
            if found.name != actor.name and found.name in row.names:
                return f"官方出演者栏把 {actor.name} 的影片署名为「{found.name}」({found.basis}; 影片 {', '.join(found.films[:5])})"
        return None

    async def _namesake_link(self, row: FacetDedupReview) -> str | None:
        """(fork) 单人片里别的来源现在仍把一方署成另一方 (``actor_cast_namesake.votes_between``): 资料页与身材的推断盖不过它, 留给人工."""
        if not (films := await votes_between(self._repo, row.names)):
            return None
        return f"单人片别的来源仍把一位署成另一位 ({describe_votes(films)})"

    async def _cross_check_merges(self, verdicts: list[RejudgeVerdict], index: _DupIndex) -> list[RejudgeVerdict]:
        """同一个演员出现在 >=2 条要自动合并的行里 (甲/乙、甲/丙 各自判强, 合并后乙丙也成了同一人): 行与行之间两两再核硬反证, 有冲突整块转保留."""
        merges = {
            i: [int(m) for m in v.detail["ids"]]
            for i, v in enumerate(verdicts)
            if v.outcome is RejudgeOutcome.AUTO and not v.detail.get("decline") and "ids" in v.detail
        }
        if not merges:
            return verdicts
        out = list(verdicts)
        for i, why in (await conflicting_merges(merges, index.by_id, index.updater)).items():
            out[i] = replace(
                out[i], outcome=RejudgeOutcome.KEEP, reason=why, detail={"source": out[i].detail["source"]}
            )
        return out

    async def _series_context(self) -> SeriesEvidence:
        """系列的 DMM 编号 / 片商 / 片名 (自动合并的冲突与佐证判定用; 只在有打码行时读一次)."""
        return (await load_series_evidence(self._repo))[0]

    async def _judge_unmask_group(
        self, row: FacetDedupReview, ctx: SeriesEvidence
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        """打码 / 通配写法组 (非演员): 按现行规则 (``mask_candidates`` + ``mask_auto_verdict``) 对组内名字重算.

        - 现行规则下这一组能自动合并 (词表唯一还原、和谐打码只对上一个完整写法、占位符 / 数字有同 DMM 系列编号或共同片商佐证, 且无编号 / 片商冲突)
          -> AUTO (按现行规则本来就会自动合并, 可在审核页撤销, 依据写进合并记录).
        - 带打码的名字能对上几个不同的完整写法、词表又选不出其中一个 (旧文件夹的 ``○○`` 通配对上 CA / 人妻 两个子系列) 是多种意思:
          现行规则不再把它们整组提成「并进其中一个」, 而是逐个完整写法各提一条、不给建议名. 旧的整组待审 (带建议名) 撤回,
          新的逐条待审由重跑分类查重生成.
        - 名字已不在库里 / 已对不上完整写法 -> 撤回; 还整组成立但要人看的保持待审."""
        masked = [n for n in row.names if any(c in n for c in MASK_CHARS)]
        fulls = [n for n in row.names if n not in masked]
        if not masked or not fulls:
            return RejudgeOutcome.KEEP, "组里没有「打码 / 通配写法 + 完整写法」, 重审不处理", {}
        hot = self._hot.unmask
        options = UnmaskOptions(lexicon_auto=hot.lexicon_auto, maker_masks=hot.maker_masks, minor_words=hot.minor_words)
        live = {e.name: e for e in await self._repo.list_facet_dedup_entities(row.kind)}
        gone = [n for n in row.names if n not in live]
        if gone:
            return RejudgeOutcome.WITHDRAW, f"名字已不存在: {'、'.join(gone)} (被合并 / 改名)", {}
        found = mask_candidates(list(live.values()), options)
        names = set(row.names)
        mine = [m for m in found if names & (m.masked | m.full)]
        for match in mine:
            if match.ambiguous or not (match.masked | match.full) >= names:
                continue
            verdict = mask_auto_verdict(match, sorted(match.masked | match.full), ctx)
            if verdict.auto:
                # 与分类查重同口径: 关了自动合并 (``facet_dedup.auto_merge``) 或用户判过不是同一个的组不自动合并.
                if not self._hot.facet_dedup.auto_merge:
                    return RejudgeOutcome.KEEP, "现行规则本可自动合并, 但「自动合并」设置已关闭, 保持待审", {}
                declined = await self._repo.list_facet_dedup_declined(row.kind)
                if FacetDedupHandler._overlaps_declined(sorted(names), declined):
                    return RejudgeOutcome.KEEP, "用户判过其中的名字不是同一个, 不自动合并", {}
                ranked = sorted(match.full, key=lambda n: (-live[n].count, live[n].id))
                canonical = ranked[0]
                basis = verdict.evidence or match.reason
                return (
                    RejudgeOutcome.AUTO,
                    f"按现行规则自动合并成 {canonical}: {basis}",
                    {"names": [*ranked, *sorted(match.masked)], "canonical": canonical, "basis": basis},
                )
        if len(fulls) < 2:
            if any(not m.ambiguous and (m.masked | m.full) >= names for m in mine):
                return RejudgeOutcome.KEEP, "现行规则下这一组仍整组成立但需要人工确认, 保持待审", {}
            return RejudgeOutcome.KEEP, "只有一个完整写法, 离线不重判 (由分类查重重算)", {}
        if any(not m.ambiguous and (m.masked | m.full) >= names for m in mine):
            return RejudgeOutcome.KEEP, "现行规则下这一组仍整组成立, 保持待审", {}
        if found and all(m.ambiguous for m in found):
            return (
                RejudgeOutcome.WITHDRAW,
                "打码 / 通配写法能对上多个不同的完整写法, 词表也定不了 (多种意思): 现行规则不整组提合并也不给建议名, "
                "已改为逐个完整写法各提一条 (重跑分类查重生成)",
                {},
            )
        return RejudgeOutcome.WITHDRAW, "现行规则下这组打码 / 通配写法已对不上这些完整写法", {}

    async def _judge_cast_name(
        self, row: FacetDedupReview, updater: StageNameUpdater, declined: Sequence[frozenset[str]]
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        """(fork) ``cast_name`` 待审: 与生成时同一口径 (``ActorScrapeHandler._propose_cast_name_merges`` / ``_propose_cast_namesakes``);
        只有单人片署名证据够的 (``namesake_merge``) 自动合并, 其余只撤回不合并."""
        names = list(dict.fromkeys(row.names))
        if len(names) != 2:
            return RejudgeOutcome.KEEP, "名字组不是两个名字, 离线不重判", {}
        actors = {a.name: a for a in await self._repo.get_actors_by_names(names)}
        missing = [n for n in names if n not in actors]
        if missing:
            return RejudgeOutcome.WITHDRAW, f"名字已不存在: {'、'.join(missing)} (被合并 / 改名)", {}
        if updater.is_declined(names, declined):
            return RejudgeOutcome.WITHDRAW, "用户已判过这两个名字不是同一个 (或合并后撤销过)", {}
        if empty := await updater.has_no_films(names):
            return (
                RejudgeOutcome.WITHDRAW,
                f"{'、'.join(empty)} 在库里没有作品, 合并对片库没有影响, 不值得请人看",
                {},
            )
        first, second = actors[names[0]], actors[names[1]]
        if miscredit := await self._miscredit(updater, names):
            return miscredit
        if merge := await namesake_merge(self._repo, updater, first, second):
            gone, kept, basis = merge
            assert gone.id is not None and kept.id is not None
            return (
                RejudgeOutcome.AUTO,
                f"单人片别的来源把「{gone.name}」署成「{kept.name}」, 是同一人: {basis}, 合并成 {kept.name}",
                {"names": [gone.name, kept.name], "canonical": kept.name, "basis": basis, "ids": [kept.id, gone.id]},
            )
        if found := await self._namesake_link(row):
            return RejudgeOutcome.KEEP, f"{found}, 仍交人工", {}
        # (fork) 各站给两人各立一页; 单人片还有票的不走到这里
        if why := await separate_people(self._repo, first, second):
            if not (films := await co_listed_films(self._repo, first, second)):
                return (  # 撤回不算判过「不是同一个」: 以后有新证据可再提出
                    RejudgeOutcome.WITHDRAW,
                    f"证据不足, 可重开: {why}; 但没有同片并列的正面反证, 两条目照旧分开",
                    {},
                )
            why = f"{why}; 网上出演名单把两人并列 ({'、'.join(films[:3])})"
            return RejudgeOutcome.AUTO, f"明确不是同一人: {why}", {"decline": True, "names": names}
        weak: list[str] = []
        for owner, other in ((first, second), (second, first)):
            assert owner.id is not None
            metas = _metas_of(owner)
            for record in await self._repo.list_actor_identity_records(owner.id):
                meta = metas.get(record.site)
                if (
                    meta is None
                    or record.status != SiteStatus.ACCEPTED
                    or not record.detail.get("cast_matched_numbers")
                ):
                    continue
                if other.id not in await updater.entity_ids_named(page_entity_names(meta, metas.values())):
                    continue
                why = await updater.cast_link_weakness(other, meta, owner.name)
                if why is None:
                    return (
                        RejudgeOutcome.KEEP,
                        f"{owner.name} 的 {record.site} 页面名字仍可靠地连到 {other.name}, 仍交人工",
                        {},
                    )
                weak.append(why)
        if (row.affected or {}).get(NAMESAKE_KEY):  # (fork) 凭单人片署名投票提的, 票没了, 页面也连不上
            return RejudgeOutcome.WITHDRAW, "单人片里已没有别的来源把一位署成另一位", {"link_lost": True}
        if weak:
            return RejudgeOutcome.WITHDRAW, weak[0], {"link_lost": True}
        return RejudgeOutcome.KEEP, "找不到命中对方的已采信页面快照, 离线不重判", {}

    async def _miscredit(
        self, updater: StageNameUpdater, names: Sequence[str]
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]] | None:
        """(fork) 一位是影片名单写错一个字建出来的 (``miscredit_merge``): 自动合并."""
        actors = await self._repo.get_actors_by_names(list(names))
        if len(actors) != 2 or not (merge := await miscredit_merge(self._repo, updater, actors[0], actors[1])):
            return None
        gone, kept, basis = merge
        assert gone.id is not None and kept.id is not None
        return (
            RejudgeOutcome.AUTO,
            f"影片名单写错一个字, 别的来源把「{gone.name}」署成「{kept.name}」, 是同一人: {basis}, 合并成 {kept.name}",
            {"names": [gone.name, kept.name], "canonical": kept.name, "basis": basis, "ids": [kept.id, gone.id]},
        )

    async def _judge_sougouwiki(
        self, row: FacetDedupReview, updater: StageNameUpdater, declined: Sequence[frozenset[str]]
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        names = list(dict.fromkeys(row.names))
        if len(names) != 2:
            return RejudgeOutcome.KEEP, "名字组不是两个名字, 离线不重判", {}
        actors = {a.name: a for a in await self._repo.get_actors_by_names(names)}
        missing = [n for n in names if n not in actors]
        if missing:
            return RejudgeOutcome.WITHDRAW, f"名字已不存在: {'、'.join(missing)} (被合并 / 改名)", {}
        if updater.is_declined(names, declined):
            return RejudgeOutcome.WITHDRAW, "用户已判过这两个名字不是同一个 (或合并后撤销过)", {}
        empty = await updater.has_no_films(names)
        if empty:
            return (
                RejudgeOutcome.WITHDRAW,
                f"{'、'.join(empty)} 在库里没有作品, 合并对片库没有影响, 不值得请人看",
                {},
            )
        first, second = actors[names[0]], actors[names[1]]
        # 页面可能属于任一方, 两个方向都算; 命中与生成待审时同一个函数 (展示名 / 别名 / 比对键命中标题里任一艺名).
        metas = {first.name: _meta_of(first), second.name: _meta_of(second)}
        if all(m is None for m in metas.values()):
            return RejudgeOutcome.NEEDS_RESCRAPE, "两个演员都没有 sougouwiki 快照, 要演员刮削才能重判", {}
        hits: list[tuple[Actor, Actor, ActorMetadata]] = []
        for candidate, peer in ((first, second), (second, first)):
            cand_meta = metas[candidate.name]
            if cand_meta is not None and peer.id is not None and peer.id in await updater.page_entity_ids(cand_meta):
                hits.append((candidate, peer, cand_meta))
        if not hits:
            return RejudgeOutcome.WITHDRAW, "sougouwiki 快照的页面标题 / 别名已不再命中另一个演员", {"link_lost": True}
        # 任一方采信且命中, 就按那一方判定.
        owner: Actor | None = None
        other: Actor | None = None
        meta: ActorMetadata | None = None
        untrusted: list[str] = []
        page_backed = False
        for candidate, peer, cand_meta in hits:
            assert candidate.id is not None
            record = next(
                (r for r in await self._repo.list_actor_identity_records(candidate.id) if r.site == _SOUGOUWIKI), None
            )
            if record is not None and record.status in _UNTRUSTED:
                untrusted.append(f"{candidate.name} ({record.status})")
                continue
            if record is None and not await updater.films_match(candidate.id, cand_meta):
                untrusted.append(f"{candidate.name} (无身份记录且作品对不上)")
                continue
            # (fork, 审查第 3 轮) 页面得有本演员自己的身份证据才能据此合并 (与刮削同口径); 两个方向都命中时先用有证据的那一页
            page_backed = await updater.page_backs(candidate, cand_meta)
            if page_backed or owner is None:
                owner, other, meta = candidate, peer, cand_meta
            if page_backed:
                break
        if owner is None or other is None or meta is None:
            return (
                RejudgeOutcome.KEEP,
                f"页面所属演员的 sougouwiki 结果都未被采信 ({'、'.join(untrusted)}); 标题仍列出对方, 现行规则不自动处理, 保持交人工",
                {},
            )
        assert owner.id is not None
        assert other.id is not None
        page_ids = await updater.page_entity_ids(meta)
        evidence = await updater.evidence(other.id, page_ids, meta.film_numbers, updater.title_names(meta))
        # 独立作品够多 (>= MIN_MERGE_FILMS) 时生成待审的路径本来就直接合并, 不看连接强弱; 这里同口径.
        need = updater.merge_min_films
        weak = await updater.link_weakness(other, meta, evidence, owner.name) if evidence < MIN_MERGE_FILMS else None
        if weak is not None:
            return RejudgeOutcome.WITHDRAW, weak, {"evidence": evidence, "link_lost": True}
        if ActorField.ALIASES in locked_fields_of(owner):
            return RejudgeOutcome.KEEP, f"{owner.name} 的别名被锁定, 现行规则不处理", {}
        if await self._repo.facet_name_pinned(FacetKind.ACTOR, owner.name):
            return RejudgeOutcome.KEEP, f"{owner.name} 的展示名是用户亲手定的, 不自动合并", {}
        check = await updater.pair_check(owner.id, other.id)
        if hard := check.hard:
            return (
                RejudgeOutcome.KEEP,
                f"有冲突: {'; '.join(hard)}, 现行规则不自动合并, 仍交人工",
                {"evidence": evidence, "contradictions": hard},
            )
        if not page_backed and not check.second.strong:
            if is_generic_name(owner.name):  # (fork)
                why = f"「{owner.name}」是通用名, 按它搜到的页面没有她的片, 多半是同名的另一个人, 页面上的名字不算她的"
                return RejudgeOutcome.WITHDRAW, why, {"evidence": evidence, "link_lost": True}
            return RejudgeOutcome.KEEP, f"有冲突: {UNBACKED_PAGE}, 现行规则不自动合并, 仍交人工", {"evidence": evidence}
        second_summary = ""
        backed = updater.profile_backs(meta, evidence)  # (fork) 页面有资料 / 头像、不是占位: 不再要求独立作品数 (#9)
        if evidence < need and not backed:
            second = check.second
            if not second.ok:
                if second.contradictions:
                    why = f"有反证: {'; '.join(second.contradictions)}"
                elif second.items:
                    why = "没有第二条独立证据 (其它站的页面只是弱名, 或不能确定页面就是这一位)"
                elif second.snapshot_count:
                    why = "其它站有快照但没有命中 (没互列名字、站点 id 不一致、作品表没列对方独有的片)"
                else:
                    why = "库里没有其它站的快照能再佐证 (要等演员刮削补快照)"
                return (
                    RejudgeOutcome.KEEP,
                    f"独立作品佐证 {evidence} 部, 不足 {need} 部, {why}, 仍交人工",
                    {"evidence": evidence, "contradictions": list(second.contradictions)},
                )
            second_summary = second.summary()
        elif note := check.note:
            second_summary = note
        # (fork) 靠第二条证据合并的不写「靠单一信息源放宽」
        single_note = "" if second_summary and evidence < need else updater.single_source_note(evidence, profile=backed)
        # 标准名按现行规则: 页面记载的现名与展示名不是同一写法 / 异体字时, 先改成现名再合并.
        # (fork) 现名与刮削同一口径 (avbase 原创作品署名 > 资料站主名 > sougouwiki 跳转, ``StageNameUpdater.latest_name``)
        decided = await updater.latest_name(owner, meta)
        current = decided.name if decided is not None else ""
        renames_to_current = (
            bool(current)
            and current != owner.name
            and match_key(current) != match_key(owner.name)
            and to_standard(current) != to_standard(owner.name)
        )
        canonical = current if renames_to_current else owner.name
        basis = f"另有第二条独立证据 ({second_summary})" if second_summary else ""
        if single_note:
            basis = f"{basis}; {single_note}" if basis else single_note
        return (
            RejudgeOutcome.AUTO,
            f"按现行规则: 页面结果已采信, 独立作品佐证 {evidence} 部{', ' + basis if basis else ''}, 合并成 {canonical}",
            {"evidence": evidence, "canonical": canonical, "names": names, "second_evidence": second_summary},
        )

    async def _dup_index(self, updater: StageNameUpdater) -> _DupIndex:
        """现行规则下的候选重复 (离线: 不核交叉署名, 用空署名当「核过没有」, 要靠署名才强的组一律判成弱): 每对展示名 -> 候选组."""
        inputs = await self._repo.list_actor_dup_inputs()
        by_id = {a.id: a for a in inputs}
        groups: dict[frozenset[str], DupGroup] = {}
        judged = await asyncio.to_thread(  # (fork) 纯计算, 全库两三千位演员要算一阵, 不占事件循环
            judge_actor_duplicates,
            inputs,
            FilmCredits(),
            single_source_min=self._hot.facet_dedup.actor_single_source_min,
        )
        for group in judged:
            members = [by_id[m].name for m in group.members if m in by_id]
            for i, a in enumerate(members):
                for b in members[i + 1 :]:
                    groups.setdefault(frozenset((a, b)), group)
        return _DupIndex(by_id, groups, updater)

    async def _shared_id_link(self, row: FacetDedupReview, updater: StageNameUpdater) -> str | None:
        """(fork, Q328) 站点编号提的待审, 两人仍给着同一个编号 (一方那页因这条待审挂起): 撤了页面就一直挂着, 仍交人工."""
        if all(source is not FacetDedupSource.SITE_ID for source, _ in pending_evidence(row)):
            return None
        sites = await updater.shared_id_sites(row.names)
        return f"两人仍给着同一个站点编号 ({'、'.join(sites)}): 仍交人工" if sites else None

    async def _same_page(self, updater: StageNameUpdater, names: Sequence[str]) -> tuple[str, ...]:
        """(fork) 两位在库的演员被站点列在同一页的站 (``PairCheck.same_page``); 不是正好两位时为空."""
        ids = [a.id for a in await self._repo.get_actors_by_names(list(names)) if a.id is not None]
        return (await updater.pair_check(ids[0], ids[1])).same_page if len(ids) == 2 else ()

    async def _judge_site_id(
        self, row: FacetDedupReview, index: _DupIndex, declined: Sequence[frozenset[str]]
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        names = list(dict.fromkeys(row.names))
        found = {a.name for a in await self._repo.get_actors_by_names(names)}
        if len(found) < len(names):
            return RejudgeOutcome.WITHDRAW, "名字已不存在 (被合并 / 改名)", {}
        if any(frozenset(names) <= known for known in declined):
            return RejudgeOutcome.WITHDRAW, "用户已判过这两个名字不是同一个 (或合并后撤销过)", {}
        if len(names) == 2 and (miscredit := await self._miscredit(index.updater, names)):  # (fork)
            return miscredit
        wanted = [frozenset((a, b)) for i, a in enumerate(names) for b in names[i + 1 :]]
        group = next((index.groups[p] for p in wanted if p in index.groups), None)
        if group is None and len(names) == 2 and (same := await self._same_page(index.updater, names)):
            # (fork) 站点把两人列在同一页 (``ActorScrapeHandler._propose_same_person`` 提的): 与生成时同一口径
            return RejudgeOutcome.KEEP, f"{'、'.join(same)} 的同一页仍列着两人的展示名, 仍交人工", {}
        if group is None:
            if link := await self._shared_id_link(row, index.updater):  # (fork, Q328) 挂起的页不计票, 分不成组
                return RejudgeOutcome.KEEP, link, {}
            return (
                RejudgeOutcome.WITHDRAW,
                "现行规则下这两个演员已不是疑似重复 (站点 id 不再一致 / 别名关联已不成立)",
                {"link_lost": True},
            )
        if len(names) != 2 or len(group.members) != 2:
            return RejudgeOutcome.KEEP, "名字组不是两个名字 / 候选组多于两人, 离线不重判", {}
        refined = await refine_group(group, index.by_id, index.updater)
        evidence = list(group.evidence)
        if votes := await kept_by_votes(refined, names, self._repo, index.updater):  # (fork)
            return RejudgeOutcome.KEEP, f"单人片别的来源仍把一位署成另一位 ({votes}), 仍交人工", {}
        match refined.action:
            case RefinedAction.DECLINE:
                return (
                    RejudgeOutcome.AUTO,
                    "明确不是同一人: " + "; ".join(refined.reasons),
                    {"decline": True, "names": names, "evidence": evidence},
                )
            case RefinedAction.WITHDRAW:
                if link := await self._shared_id_link(row, index.updater):  # (fork, Q328)
                    return RejudgeOutcome.KEEP, f"{'; '.join(refined.reasons)}; 但{link}", {}
                return RejudgeOutcome.WITHDRAW, "; ".join(refined.reasons), {"evidence": evidence, "link_lost": True}
            case RefinedAction.MERGE:
                merged = demote(refined.group, index.by_id, declined)
                if merged.verdict is not Verdict.STRONG:
                    return RejudgeOutcome.KEEP, "; ".join(merged.weak_reasons), {}
                canonical = index.by_id[merged.primary].name
                basis = merged.basis or "站点 id 一致 (一方在库里没有作品, 交叉署名无从佐证, 已核性别与名单分列)"
                return (
                    RejudgeOutcome.AUTO,
                    f"按现行规则 (演员重复核对): {basis}, 合并成 {canonical}",
                    {"names": names, "canonical": canonical, "evidence": merged.evidence, "ids": list(merged.members)},
                )
            case _:
                if NO_CROSS_CREDIT_REASON in group.weak_reasons:
                    return (
                        RejudgeOutcome.KEEP,
                        "现行规则下仍是候选重复; 离线不核交叉署名, 不自动合并 (要跑演员重复核对任务)",
                        {},
                    )
                return (
                    RejudgeOutcome.KEEP,
                    "现行规则下仍是候选重复: " + "; ".join(refined.reasons or group.weak_reasons),
                    {},
                )

    # --- 写 ---

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[FacetDedupReview], None]:
        def mutate(row: FacetDedupReview) -> None:
            if verdict.detail.get("decline"):  # 明确不是同一人: 与用户点「不是同一人」同效果 (以后不再提), 日志里可撤销
                row.status = FacetDedupStatus.REJECTED
                row.reason = f"{DECLINE_PREFIX}{verdict.reason} | {row.reason}"
            else:
                row.status = FacetDedupStatus.WITHDRAWN
                row.reason = f"{WITHDRAW_PREFIX}{verdict.reason} | {row.reason}"
            row.decided_at = _utcnow()

        return mutate

    async def apply(self, verdict: RejudgeVerdict, ctx: RejudgeContext) -> ApplyResult:
        if verdict.outcome is not RejudgeOutcome.AUTO or verdict.detail.get("decline"):
            return await super().apply(verdict, ctx)
        row = (await ctx.repo.rejudge_rows(self.table, ids=[verdict.row_id]) or [None])[0]
        if row is None or self.row_snapshot(row) != verdict.snapshot or row.status is not FacetDedupStatus.PENDING:
            return ApplyResult(applied=False)
        try:
            merged = await ctx.repo.merge_facet_group(
                row.kind,
                list(verdict.detail["names"]),
                str(verdict.detail["canonical"]),
                review=verdict.row_id,
                archive_actors=row.kind is FacetKind.ACTOR,
                status=FacetDedupStatus.AUTO_MERGED,
                rejudge_log={"task_id": ctx.task_id, "kind": self.kind.value, "reason": verdict.reason},
            )
        except ValueError as exc:
            current = (await ctx.repo.rejudge_rows(self.table, ids=[verdict.row_id]) or [None])[0]
            if current is None or current.status is not FacetDedupStatus.PENDING:
                return ApplyResult(applied=False)  # 写锁内发现已不是待审
            logger.warning("facet dedup rejudge merge failed", review_id=verdict.row_id, exc_info=True)
            task_issues.warn("分类合并重审", verdict.subject, exc)
            return ApplyResult(applied=False)
        if merged is None:
            return ApplyResult(applied=False)
        follow_ups: list[dict[str, Any]] = [{"merged_review": verdict.row_id}]
        # 确认框里勾了「合并后同步 NFO」、设置也开着同步才排; 否则只把这些 NFO 标成需要重写
        if ctx.sync_nfo and ctx.hot.facet_dedup.sync_nfo:
            payload = nfo_sync_payload(merged.change.renames, merged.change.metadata_ids)
            if payload is not None:
                task = await ctx.repo.create_task(TaskType.NFO_FIELD_SYNC, payload, priority=-1)
                follow_ups.append({"nfo_sync_task": task.id})
        else:
            await follow_nfo(ctx.repo, merged.change, sync_nfo=False, enabled=False)
        return ApplyResult(applied=True, follow_ups=follow_ups)
