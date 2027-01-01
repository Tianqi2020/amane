"""视频身份待审的重审 (``identity_reviews``).

- 片长不符 (``kind=duration``): 只读复刻 ``sync_duration_review`` 的判定 (``copy_groups`` / ``judge_duration_group``), 用库里现在的
  标称片长与文件时长. 相符或副本已不成立 -> 撤回 (按「重新核对通过」结案, 旧结论进 ``prior_findings``); 数字变了 -> 改写;
  缺数据 / 同目录分段没凑齐 -> 不动. 不调 ``check_durations`` (它会新建待审、也能补排整理); 这里只改已有的待审行.
- (fork, A1) 旧 NFO 不是可信来源 (用户 2026-12-19), 不再有「旧 NFO 对网上」的身份待审: 以前由旧 NFO 触发的待审 (演员无交集 / 多项冲突 /
  文件片长与旧 NFO 吻合 / 证据定不下 / 证据多数推翻) 没有站级差异行的, 按新规则不成立, 自动按「重新核对通过」结案 (理由写明); 带站级差异行的
  只看站与站之间的核对加文件片长 (见下).
- 站级存疑 (带 ``site`` 的差异行): 先用库里存着的各站快照、文件时长和当前演员库, 按现行规则离线重跑一次站级身份核对
  (``aggregate.identity.judge_sites``, 与刮削同一个判定: 文件时长先行、站点别名 / 假名归一): 点名的站现在已在主群或已确定排除
  -> 自动按「重新核对通过」结案; 仍存疑 / 被扣住: 点名的站在库里没有可用快照 (没取过、或是 ``_stale`` 旧快照) 才要重刮 (重刮能拿到新的); 快照在 (含带 ``_identity`` 标记的) 而仍存疑, 不论缺不缺判据, 重刮读缓存结果不会变,
  留给人 (``KEEP``, 理由写明站、冲突的维度与缺什么), 不再标需重刮 (那会反复重刮而永远结不掉). 离线判成确定排除、库里却只记着存疑 (值可能已被采用) 的不自动结案.
- 存的比对不完整的老记录 (没有可重建的差异): 要重刮才能判 (计入需重刮).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

import structlog

from ...aggregate.identity import (  # (fork)
    FALLBACK_DIMENSION,
    NO_POSITIVE_CONFLICT_BASIS,
    RESCUE_UNVERIFIED_DIMENSION,
    FileWitness,
    SiteView,
    actor_entity_scope,
    build_views,
    is_nfo_witness_mark,
    judge_sites,
    protected_first_site,
)
from ...aggregate.identity_corroboration import corroborating_sites  # (fork)
from ...aggregate.rescue import is_rescue_snapshot
from ...aggregate.stale import IDENTITY_MARK, vote_sources
from ...crawlers.models import MediaMetadata
from ...crawlers.same_number import UNDECIDED_DIMENSION
from ...crawlers.sites.wayback_mgstage import mgs_detail_url
from ...db.models import (
    IdentityReview,
    IdentityReviewKind,
    IdentityReviewStatus,
    Metadata,
)
from ...db.repo_types import _utcnow
from ...db.repos.identity_reviews import IdentityReviewsRepoMixin, _recheck_passed, mgs_probe_fresh
from ...handlers.conflict_rules import load_actor_identity
from ...handlers.file_witness import build_file_witness
from ...handlers.identity import site_part_of
from ...parsing import (
    copy_groups,
    duration_judgeable,
    explain_duration_gap,
    judge_duration_group,
)
from ...parsing.actor_name import normalize_actor_name, split_actor_aliases
from .base import RowRejudger
from .protocol import RejudgeKind, RejudgeOutcome, RejudgeVerdict

logger = structlog.get_logger()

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
                outcome, reason, detail = await self._judge_duration(row, meta)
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

    async def _judge_duration(
        self, row: IdentityReview, source: Metadata | None
    ) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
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
        if facts.old_nfo_runtime:  # (fork, Q407)
            return RejudgeOutcome.WITHDRAW, "标称片长只来自旧 NFO, 旧 NFO 不能当判定依据, 不算片长不符", {}
        if group.ambiguous or not duration_judgeable(facts.runtime, durations):
            return RejudgeOutcome.KEEP, "标称片长或文件时长缺失 / 分集号对不上, 现在判不了, 不动", {}
        if await self._repo.duration_segments_pending(row.media_file_id):
            return RejudgeOutcome.KEEP, "同目录还有没挂上影片的同组分段, 凑齐后再判", {}
        mismatch = judge_duration_group(
            facts.runtime, durations, percent=cfg.duration_tolerance_percent, minutes=cfg.duration_tolerance_minutes
        )
        if mismatch is None:
            return RejudgeOutcome.WITHDRAW, f"按现行容差, 文件总时长与标称片长 {facts.runtime} 分钟相符", {}
        site_map = IdentityReviewsRepoMixin._site_runtime_map(source.raw) if source is not None else {}
        hits, context = IdentityReviewsRepoMixin._mgs_edition_hits(
            site_map,
            source.raw if source is not None else {},
            durations,
            percent=cfg.duration_tolerance_percent,
            minutes=cfg.duration_tolerance_minutes,
        )
        if hits:
            site, runtime = next(iter(hits.items()))
            bonus = next((c.get("bonus") for c in context if c.get("bonus")), None)
            matched = (
                f"来源 {site} 的普通版 {runtime} 分＋特典 {bonus} 分相符"
                if bonus
                else f"来源 {site} 的片长 {runtime} 分钟相符"
            )
            return (
                RejudgeOutcome.WITHDRAW,
                f"文件总时长与{matched}: MGS 配信版 (可能含特典), 不算片长不符",
                {"context": context, "matched_site": site},
            )
        if (
            source is not None
            and mgs_detail_url(source.number) is not None
            and not mgs_runtime_sites_present(site_map)
            and not mgs_probe_fresh(row.differences)
        ):
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                "番号属于 MGS 厂牌、库里没有 MGS 快照, 要补抓 mgstage / 网页存档里的 MGS 旧页核对片长 (只请求这两个站)",
                {"rescrape_sites": list(MGS_PROBE_SITES), "mgs_probe_review": row.id},
            )
        plain = [d for d in row.differences if not d.get("context")]
        expected = IdentityReviewsRepoMixin._duration_differences(mismatch)
        runtime_note = IdentityReviewsRepoMixin._site_runtime_context(site_map, mismatch)  # (fork)
        noted = not runtime_note or runtime_note[0] in row.differences
        if row.reason == mismatch.reason and plain == expected and noted:
            return RejudgeOutcome.KEEP, mismatch.reason, {}
        gap = explain_duration_gap(
            list(site_map.values()),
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
                    *runtime_note,
                ],
            },
        )

    # --- 旧 NFO / 站级 ---

    async def _judge_nfo(self, row: IdentityReview) -> tuple[RejudgeOutcome, str, dict[str, Any]]:
        if site_part_of(row) is not None:
            site_verdict = await self._judge_site_doubt(row)
            if site_verdict is not None:
                return site_verdict
        # 没有站级存疑 (或已不成立): 旧 NFO 对网上的差别不再是身份问题, 待审不成立.
        logger.info("identity review rejudged: legacy nfo no longer judges identity", review_id=row.id)
        return (
            RejudgeOutcome.AUTO,
            "旧 NFO 不是可信来源, 不再参与「是不是这部片」的判断; 按现行规则 (站与站之间的核对 + 文件片长) 这条待审不成立",
            {"rule": "nfo_not_judged"},
        )

    async def _judge_site_doubt(self, row: IdentityReview) -> tuple[RejudgeOutcome, str, dict[str, Any]] | None:
        """站级存疑 (带 ``site`` 的差异行) 的离线重判; 点名的站都已无存疑 -> 自动结案. 仍存疑返回要重刮 (快照缺东西) 或留给人 (快照已齐, 重刮不会变)."""
        meta = await self._repo.get_metadata(row.metadata_id)
        doubted = sorted({str(d["site"]) for d in row.differences if d.get("site")})
        if meta is None or not doubted:
            return RejudgeOutcome.NEEDS_RESCRAPE, "含站级存疑 (哪个站对), 要重刮核对才能判", {}
        only_sources = set(row.difference_reasons) <= {"source_conflict", "witness_conflict"}
        if only_sources and not any(
            d.get("field") in (FALLBACK_DIMENSION, RESCUE_UNVERIFIED_DIMENSION, UNDECIDED_DIMENSION)
            for d in row.differences
        ):  # (fork) 文件片长与标题已经证明了哪一边
            proof = corroborating_sites(meta.raw or {}, doubted, await self._repo.copy_duration(row.media_file_id))
            if proof:
                return (
                    RejudgeOutcome.AUTO,
                    f"文件片长与标题已经印证: {'、'.join(proof)} 与文件吻合, {'、'.join(doubted)} 按别的版次 / 别的片处理",
                    {"rule": "file_corroborated", "main": proof},
                )
        raw = vote_sources(meta.raw)  # 保留带 _identity 的快照: 被点名的站恰好带着这个标记
        items: list[tuple[str, MediaMetadata]] = []
        seen: set[str] = set()
        unreadable: set[str] = set()  # (fork)
        for key, snapshot in raw.items():
            site = key.split(":", 1)[0]
            if (
                site == "local_nfo"
                or site in seen
                or not isinstance(snapshot, dict)
                or is_rescue_snapshot(key, snapshot)
            ):
                continue
            try:
                items.append(
                    (site, MediaMetadata.model_validate({k: v for k, v in snapshot.items() if not k.startswith("_")}))
                )
            except ValueError:
                logger.warning("identity rejudge: snapshot unreadable", metadata_id=meta.id, site=key, exc_info=True)
                unreadable.add(site)
                continue
            seen.add(site)
        if broken := [site for site in doubted if site not in seen and site in unreadable]:
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                f"{'、'.join(broken)} 的快照读不出来 (解析失败), 要重刮拿到新的才能重判",
                {"unreadable_snapshots": broken},
            )
        missing = [site for site in doubted if site not in seen]
        if missing:
            return (
                RejudgeOutcome.NEEDS_RESCRAPE,
                f"库里没有 {'、'.join(missing)} 的快照, 要重刮拿到才能重判",
                {"missing_snapshots": missing},
            )
        cfg = self._hot.video_info
        media = await self._repo.get_media_file(row.media_file_id)
        copy_seconds = await self._repo.copy_duration(row.media_file_id) if media is not None else None
        witness = await build_file_witness(
            self._repo,
            number=meta.number,
            variant=meta.variant or "",
            bound=media,
            copy_seconds=copy_seconds,
            duration_percent=cfg.duration_tolerance_percent,
            duration_minutes=cfg.duration_tolerance_minutes,
            allow_disk=False,
        )
        views = build_views(items)
        with actor_entity_scope(await self._views_identity(views, witness)):
            judgement = judge_sites(views, protected_first_site(views, lambda _site: False), witness)
        by_site = {v.site: v for v in views}
        doubt = {*judgement.disputed, *judgement.held}
        still = [site for site in doubted if site in doubt]
        # 刮削时只是存疑 (值已被采用)、离线却判成已确定排除: 别的片的值可能留在库里, 不自动结案, 交人 (或先重算).
        risky = [
            site
            for site in doubted
            if site in judgement.excluded
            and any(
                key.split(":", 1)[0] == site
                and isinstance(snap, dict)
                and isinstance(snap.get(IDENTITY_MARK), dict)
                and snap[IDENTITY_MARK].get("state") in ("disputed", "held")
                # (fork) 库里本来就是 held (没供值), 现在按硬冲突改排除: 没有值要收回
                and not (
                    snap[IDENTITY_MARK].get("state") == "held"
                    and judgement.excluded[site].basis == NO_POSITIVE_CONFLICT_BASIS
                )
                # (fork) 以前用旧 NFO 当证人判出来的标记 (``is_nfo_witness_mark``) 已作废, 与离线重算 (``_rejudge_conflict``) 一致: 不拿它挡重判
                and not is_nfo_witness_mark(snap[IDENTITY_MARK])
                for key, snap in raw.items()
            )
        ]
        if risky:
            return (
                RejudgeOutcome.KEEP,
                f"离线重判把 {'、'.join(risky)} 判成确定排除, 但库里记的只是存疑 (值可能已被采用), 先重算再定",
                {"rule": "site_rejudge_exclusion_unapplied", "sites": risky},
            )
        if not still:
            return (
                RejudgeOutcome.AUTO,
                "按现行规则离线重判 (文件时长先行、站点别名 / 假名归一): "
                + "、".join(f"{site}{'已在主群' if site in judgement.main else '已确定排除'}" for site in doubted)
                + ", 站级存疑不再成立",
                {"rule": "site_rejudge", "main": list(judgement.main), "excluded": sorted(judgement.excluded)},
            )
        gaps = [
            f"{site} 没有{'、'.join(self._missing_dims(by_site[site]))}"
            for site in still
            if self._missing_dims(by_site[site])
        ]
        return (
            RejudgeOutcome.KEEP,
            f"按现行规则仍存疑 ({'、'.join(still)}), "
            + (
                f"快照缺判据 ({'; '.join(gaps)}), 重刮读缓存也补不上; "
                if gaps
                else "各站快照已齐、重刮读缓存结果不会变; "
            )
            + "留给人判断哪边对"
            + (
                f"; 文件 {round(witness.file_duration.seconds / 60)} 分"
                if witness and witness.file_duration
                else "; 没有文件时长"
            ),
            {"still_doubted": still},
        )

    @staticmethod
    def _missing_dims(view: SiteView) -> list[str]:
        """这个站的快照里缺哪些身份判据 (重刮可能补上): 片长、演员、发行日."""
        missing = []
        if not view.runtime:
            missing.append("片长")
        if not view.actors:
            missing.append("演员")
        if not view.dates:
            missing.append("发行日")
        return missing

    async def _views_identity(self, views: Sequence[SiteView], witness: FileWitness | None) -> dict[str, Any]:
        names: set[str] = set()
        for v in views:
            names.update(v.actor_names)
        if witness is not None and witness.view is not None:
            names.update(witness.view.actor_names)
        pieces: set[str] = set()
        for name in names:
            canonical, aliases = split_actor_aliases(normalize_actor_name(name))
            pieces.update(piece for piece in (name, canonical, *aliases) if piece)
        return await load_actor_identity(self._repo, pieces) if pieces else {}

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
