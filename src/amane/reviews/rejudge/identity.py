"""视频身份待审的重审 (``identity_reviews``).

- 片长不符 (``kind=duration``): 只读复刻 ``sync_duration_review`` 的判定 (``copy_groups`` / ``judge_duration_group``), 用库里现在的
  标称片长与文件时长. 相符或副本已不成立 -> 撤回 (按「重新核对通过」结案, 旧结论进 ``prior_findings``); 数字变了 -> 改写;
  缺数据 / 同目录分段没凑齐 -> 不动. 不调 ``check_durations`` (它会新建待审、也能补排整理); 这里只改已有的待审行.
- 旧 NFO 部分: 用审核行里存的比对 (``identity_inputs``) 加上**当前**演员库重跑 ``assess_difference`` (旧艺名 / 新艺名在演员库里
  现在是同一实体, 就不再算「演员无交集」). 结果为空 -> 自动按「重新核对通过」结案; 仍有差别 -> 不动 (没做过大模型判定的计入需大模型).
  离线拿不到判定时的聚合前主选来源名单 (``primary_actors``), 这里用库里存的网上名单近似, 所以只有「演员无交集」这一项靠别名佐证放行
  (``alias_matches`` 非空) 才自动.
- 旧 NFO 部分判不了、记「不可用」(``UNAVAILABLE``: 大模型没配 / 请求失败 / 内容审核拦截 / 答复无法解析) 的: 先按规则判 (``rule_same_film``:
  标题吻合、发行日相差不超过两周、时长相符、文件时长相符), 判得出就按「重新核对通过」结案, 理由写明是规则认定; 判不出才计入需大模型.
- 站级的 ``witness_override`` (旧 NFO 与至少两个独立站点组同片、多于对立组, 没有文件时长印证): 现在按多数认定, 不再待审. 离线从待审理由里读出
  两边的组数核对 (同片组数 >= 2 且多于对立组数), 且文件时长不站在对立站一边 (与对立站的时长相符而与旧 NFO 不符) 才结案; 否则仍要重刮核对.
- 其余站级存疑 (带 ``site`` 的差异行) 或存的比对不完整的老记录: 要重刮才能判 (计入需重刮).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from ...aggregate.reconcile import (
    SAME_FILM_RUNTIME_GAP_MINUTES,
    DifferenceReason,
    assess_difference,
    rule_same_film,
)
from ...crawlers.sites.wayback_mgstage import mgs_detail_url
from ...db.models import (
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    IdentityVerdict,
)
from ...db.repo_types import _utcnow
from ...db.repos.identity_reviews import IdentityReviewsRepoMixin, _recheck_passed
from ...enums import MetadataField
from ...handlers.conflict_rules import load_actor_identity
from ...handlers.identity import nfo_part_of, site_part_of, witness_vote_majority
from ...handlers.review_retry import identity_inputs
from ...parsing import (
    copy_groups,
    duration_judgeable,
    explain_duration_gap,
    judge_duration_group,
    matching_site_runtimes,
)
from ...parsing.actor_name import normalize_actor_name, split_actor_aliases
from .base import RowRejudger
from .protocol import RejudgeKind, RejudgeOutcome, RejudgeVerdict

WITHDRAW_PREFIX = "重审: "

MGS_PROBE_SITES = ("mgstage", "wayback_mgstage")
"""片长对不上、库里没有 MGS 快照时, 补抓只请求这两个站 (``ScrapePayload.only_sites``)."""


def mgs_runtime_sites_present(site_map: dict[str, int | None]) -> bool:
    """库里已有可用的 MGS 快照 (现行页或存档旧页; 不论有没有片长): 不必再补抓."""
    return any(site in MGS_PROBE_SITES for site in site_map)


VERSION_COLUMNS = (
    "status",
    "resolution",
    "verdict",
    "reason",
    "differences",
    "difference_reasons",
    "metadata_id",
    "updated_at",
)
CHANGE_COLUMNS = (
    "status",
    "resolution",
    "verdict",
    "confidence",
    "reason",
    "file_duration",
    "difference_reasons",
    "differences",
    "prior_findings",
    "metadata_id",
)


class IdentityRejudger(RowRejudger):
    kind = RejudgeKind.IDENTITY
    table = "identity_reviews"
    version_columns = VERSION_COLUMNS
    change_columns = CHANGE_COLUMNS

    def pending_where(self) -> list[Any]:
        return [IdentityReview.status == IdentityReviewStatus.PENDING]

    async def judge_rows(self, rows: Sequence[IdentityReview]) -> list[RejudgeVerdict]:
        out: list[RejudgeVerdict] = []
        for row in rows:
            assert row.id is not None
            meta = await self._repo.get_metadata(row.metadata_id)
            number = meta.number if meta is not None else str(row.metadata_id)
            if row.kind is IdentityReviewKind.DURATION:
                outcome, reason, detail = await self._judge_duration(row)
            else:
                outcome, reason, detail = await self._judge_nfo(row)
            out.append(
                RejudgeVerdict(
                    row_id=row.id,
                    outcome=outcome,
                    subject=f"{number} · {row.kind.value}",
                    reason=reason,
                    detail={"kind": row.kind.value, "metadata_id": row.metadata_id, **detail},
                    snapshot=self.row_snapshot(row),
                    metadata_id=row.metadata_id,
                )
            )
        return out

    # --- 片长 ---

    async def _judge_duration(self, row: IdentityReview) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        media = await self._repo.get_media_file(row.media_file_id)
        if media is None or media.metadata_id is None:
            return RejudgeOutcome.WITHDRAW, "文件已不存在或不再挂影片, 这条片长待审已无对象", {}
        if media.metadata_id != row.metadata_id:
            return RejudgeOutcome.KEEP, "文件已改挂别的影片, 由那部影片的片长核对接手", {}
        facts = (await self._repo.duration_facts([media.metadata_id])).get(media.metadata_id)
        if facts is None:
            return RejudgeOutcome.WITHDRAW, "这部影片已没有文件, 这条片长待审已无对象", {}
        groups = copy_groups(facts.files)
        group = next((g for g in groups if g and g[0].id == row.media_file_id), None)
        if group is None:
            return RejudgeOutcome.WITHDRAW, "副本的组成变了, 这个文件已不是某份副本的第一个文件", {}
        durations = [f.duration for f in group]
        cfg = self._hot.video_info
        if group.ambiguous or not duration_judgeable(facts.runtime, durations):
            return RejudgeOutcome.KEEP, "标称片长或文件时长缺失 / 分集号对不上, 现在判不了, 不动", {}
        if await self._repo.duration_segments_pending(row.media_file_id):
            return RejudgeOutcome.KEEP, "同目录还有没挂上影片的同组分段, 凑齐后再判", {}
        mismatch = judge_duration_group(
            facts.runtime, durations, percent=cfg.duration_tolerance_percent, minutes=cfg.duration_tolerance_minutes
        )
        if mismatch is None:
            return RejudgeOutcome.WITHDRAW, f"按现行容差, 文件总时长与标称片长 {facts.runtime} 分钟相符", {}
        site_map = await self._site_runtime_map(row.metadata_id)
        hits = matching_site_runtimes(
            site_map, durations, percent=cfg.duration_tolerance_percent, minutes=cfg.duration_tolerance_minutes
        )
        if hits:
            site, runtime = next(iter(hits.items()))
            context = IdentityReviewsRepoMixin._mgs_context(site_map, hits)
            label = "MGS 配信版 (可能含特典)" if any(c["matched"] for c in context) else "该来源的版本"
            return (
                RejudgeOutcome.WITHDRAW,
                f"文件总时长与来源 {site} 的片长 {runtime} 分钟相符: {label}, 不算片长不符",
                {"context": context, "matched_site": site},
            )
        meta = await self._repo.get_metadata(row.metadata_id)
        if (
            meta is not None
            and mgs_detail_url(meta.number) is not None
            and not mgs_runtime_sites_present(site_map)
            and not any(d.get("context") == "mgs_probe" for d in row.differences)
        ):
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                "番号属于 MGS 厂牌、库里没有 MGS 快照, 要补抓 mgstage / 网页存档里的 MGS 旧页核对片长 (只请求这两个站)",
                {"rescrape_sites": list(MGS_PROBE_SITES), "mgs_probe_review": row.id},
            )
        plain = [d for d in row.differences if not d.get("context")]
        expected = IdentityReviewsRepoMixin._duration_differences(mismatch)
        if row.reason == mismatch.reason and plain == expected:
            return RejudgeOutcome.KEEP, mismatch.reason, {}
        gap = explain_duration_gap(
            await self._site_runtimes(row.metadata_id),
            mismatch.total_seconds,
            percent=cfg.duration_tolerance_percent,
            minutes=cfg.duration_tolerance_minutes,
        )
        return (
            RejudgeOutcome.RETAG,
            f"数字变了: {mismatch.reason}",
            {
                "mismatch_reason": mismatch.reason,
                "total_seconds": mismatch.total_seconds,
                "differences": [
                    *expected,
                    *IdentityReviewsRepoMixin._duration_gap_context(gap),
                ],
            },
        )

    async def _site_runtime_map(self, metadata_id: int) -> dict[str, int | None]:
        meta = await self._repo.get_metadata(metadata_id)
        return IdentityReviewsRepoMixin._site_runtime_map(meta.raw) if meta is not None else {}

    async def _site_runtimes(self, metadata_id: int) -> list[int | None]:
        return list((await self._site_runtime_map(metadata_id)).values())

    # --- 旧 NFO / 站级 ---

    async def _judge_nfo(self, row: IdentityReview) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        if site_part_of(row) is not None:
            if (verdict := self._judge_witness_vote(row)) is not None:
                return verdict
            return RejudgeOutcome.NEEDS_RESCRAPE, "含站级存疑 (哪个站对), 要重刮核对才能判", {}
        inputs = identity_inputs(row)
        if inputs is None:
            return RejudgeOutcome.NEEDS_RESCRAPE, "存的比对不完整 (老记录), 要重刮才能判", {}
        _assessment, comparisons = inputs
        assessment = assess_difference(comparisons, row.file_duration)
        if DifferenceReason.ACTORS_DISJOINT in assessment.reasons:
            identity = await self._actor_identity(comparisons)
            assessment = assess_difference(comparisons, row.file_duration, actor_identity=identity)
        if not assessment.reasons:
            was_alias = str(DifferenceReason.ACTORS_DISJOINT) in row.difference_reasons
            if was_alias and not assessment.alias_matches:
                return RejudgeOutcome.KEEP, "差别规则不再触发, 但不是靠演员库别名佐证放行的, 离线不敢自动结案", {}
            return (
                RejudgeOutcome.AUTO,
                "按现行规则与当前演员库重判, 旧 NFO 与网上已无明显差别"
                + ("(演员靠演员库别名对上)" if was_alias else ""),
                {"alias_matches": len(assessment.alias_matches)},
            )
        if row.verdict is IdentityVerdict.UNAVAILABLE and (basis := rule_same_film(comparisons, row.file_duration)):
            return (
                RejudgeOutcome.AUTO,
                f"大模型没能作答 ({row.reason or '未配置'}), 按规则判定是同一部: {basis}",
                {"rule": "same_film"},
            )
        if row.verdict in (IdentityVerdict.UNAVAILABLE, IdentityVerdict.UNDECIDED):
            return RejudgeOutcome.NEEDS_MODEL, "差别仍然很大, 之前没有大模型明确判定, 要大模型裁决", {}
        return RejudgeOutcome.KEEP, "差别仍然很大, 大模型已有判定", {}

    @staticmethod
    def _judge_witness_vote(row: IdentityReview) -> tuple[RejudgeOutcome, str, dict[str, Any]] | None:
        """只剩 ``witness_override`` 的站级待审: 网上多数 (同片组数 >= 2 且多于对立组数) 本来就站在旧 NFO 一边, 按多数认定结案.

        不是这种行 (还有别的原因 / 旧 NFO 部分、读不出组数、组数不够) 返回 None, 走原来的「要重刮」. 文件时长站在对立站一边
        (与对立站的时长相符、与旧 NFO 的不符) 时不自动认定 (这是 ``DISCREDITED`` 的情形, 该由重刮重新判).
        """
        if set(row.difference_reasons) != {str(DifferenceReason.WITNESS_OVERRIDE)} or nfo_part_of(row) is not None:
            return None
        counts = witness_vote_majority(row.reason)
        if counts is None or counts[0] < 2 or counts[0] <= counts[1]:
            return None
        gap = SAME_FILM_RUNTIME_GAP_MINUTES
        if row.file_duration:
            minutes = row.file_duration / 60
            for diff in row.differences:
                nfo_rt, online_rt = diff.get("nfo"), diff.get("online")
                if (
                    diff.get("field") == "runtime"
                    and isinstance(nfo_rt, int)
                    and isinstance(online_rt, int)
                    and abs(minutes - online_rt) <= gap < abs(minutes - nfo_rt)
                ):
                    return None
        return (
            RejudgeOutcome.AUTO,
            f"旧 NFO 与 {counts[0]} 个独立站点组同片, 对立只有 {counts[1]} 组: 网上多数本来就站在旧 NFO 一边, 按多数认定",
            {"rule": "witness_vote", "support_groups": counts[0], "oppose_groups": counts[1]},
        )

    async def _actor_identity(self, comparisons: Sequence[Any]) -> Any:
        names: set[str] = set()
        for c in comparisons:
            if c.field is MetadataField.ACTORS:
                for side in (c.nfo, c.online):
                    for item in side if isinstance(side, Sequence) and not isinstance(side, str) else []:
                        canonical, aliases = split_actor_aliases(normalize_actor_name(item))
                        names.update(piece for piece in (item, canonical, *aliases) if piece)
        if not names:
            return {}
        return await load_actor_identity(self._repo, names)

    # --- 写 ---

    def mutate_for(self, verdict: RejudgeVerdict) -> Callable[[IdentityReview], None]:
        def mutate(row: IdentityReview) -> None:
            now = _utcnow()
            if verdict.outcome is RejudgeOutcome.RETAG:
                # 片长数字变了: 同 ``sync_duration_review`` 的刷新 (说明与差异 / 实际时长), 仍待审.
                row.reason = str(verdict.detail["mismatch_reason"])
                row.file_duration = float(verdict.detail["total_seconds"])
                row.differences = list(verdict.detail["differences"])
            else:
                context = verdict.detail.get("context")
                _recheck_passed(row, at=now, context=list(context) if isinstance(context, list) else None)
            row.updated_at = now

        return mutate
