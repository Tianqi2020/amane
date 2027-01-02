"""身份待审: 旧 NFO 导入没能确认视频就是刮到的这部片时, 整理前搁置该文件, 直到人工确认."""

import dataclasses
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..aggregate.identity import FALLBACK_DIMENSION, RESCUE_UNVERIFIED_DIMENSION, USER_WITNESS_BASIS
from ..aggregate.identity_corroboration import corroborating_sites  # (fork)
from ..aggregate.reconcile import DifferenceReason
from ..crawlers.same_number import UNDECIDED_DIMENSION
from ..db.models import IdentityResolution, IdentityReview, IdentityReviewStatus, IdentityVerdict
from ..observability import current
from .legacy_nfo import IdentityFinding

if TYPE_CHECKING:
    from ..db.models import MediaFile
    from ..db.repository import Repository


async def identity_gate(repo: Repository, media_file: MediaFile) -> IdentityReview | None:
    """文件有待确认的旧 NFO 身份审核、或所在副本有待确认的片长不符审核时返回它 (不可整理); 两种都查, 否则 None."""
    if media_file.id is None:
        return None
    review = await repo.get_identity_review_by_media(media_file.id)
    if review is not None and review.status is IdentityReviewStatus.PENDING:
        return review
    # 片长不符是一份副本 (多段 CD 合计) 的问题, 审核只挂在副本的第一个文件上: 副本的其余分段一并拦下, 确认后一起放行.
    return await repo.get_pending_duration_review_for_file(media_file.id)


async def record_identity(
    repo: Repository, media_file_id: int, metadata_id: int, finding: IdentityFinding | None
) -> None:
    """按本次旧 NFO 导入的结论更新身份待审.

    ``finding`` 为 None (差别不大, 或判定是同一部且把握够高) 时清掉该文件旧的待审; 否则记 / 刷新待审.
    """
    if finding is None:
        await repo.clear_pending_identity(media_file_id, IdentityResolution.RECHECKED)
        return
    await repo.hold_identity(
        media_file_id,
        metadata_id,
        verdict=finding.verdict,
        confidence=finding.confidence,
        reason=finding.reason,
        file_duration=finding.file_duration,
        difference_reasons=finding.difference_reasons,
        differences=finding.differences,
    )


SOURCE_REASON_PREFIX = "网上来源之间认成了不同的片"
FALLBACK_REASON_PREFIX = "只有兜底放行的"
"""兜底放行取得的结果记成待审时理由的开头 (站级部分的一行, 与 ``SOURCE_REASON_PREFIX`` 一样不属于旧 NFO 部分)."""
WITNESS_CONFLICT_PREFIX = "用户文件与一部分网上来源不是同一部"
WITNESS_OVERRIDE_PREFIX = "用户文件的证据推翻了网上来源的多数"
"""(旧记录) 用户文件证据参与站级核对留下的待审理由的开头 (站级部分的一行); 现在不再产生, 只为认得旧待审行."""
UNVERIFIED_REASON_PREFIX = "兜底来源"
"""主链全部落空、兜底结果没有参照也没凑够独立佐证时的待审理由开头 (站级部分的一行)."""
USER_UNMATCHED_PREFIX = "你手改的"
"""(fork, Q591) 手改锁定的值与所有来源都对不上时待审理由的开头 (站级部分的一行)."""
_SITE_REASON_PREFIXES = (
    USER_UNMATCHED_PREFIX,
    SOURCE_REASON_PREFIX,
    FALLBACK_REASON_PREFIX,
    WITNESS_CONFLICT_PREFIX,
    WITNESS_OVERRIDE_PREFIX,
    UNVERIFIED_REASON_PREFIX,
)


def _fallback_reason(sites: Collection[str]) -> str:
    return f"{FALLBACK_REASON_PREFIX} {'、'.join(sites)} 给出结果, 没有别的来源印证 (番号前缀不在该站前缀表内, 须人工确认是同一部)"


def _unverified_reason(sites: Collection[str]) -> str:
    return (
        f"{UNVERIFIED_REASON_PREFIX} {'、'.join(sites)} 给出了结果, 但前面各来源都没找到这部片, 兜底结果之间也没凑够独立佐证 "
        "(需要两个独立来源在片名 / 日期 / 演员 / 片长里至少两项一致, 或片长与文件吻合加一项印证); 这些值没有写入任何字段, 须人工确认是同一部"
    )


"""站级存疑理由的固定开头. 合并待审时各部分的理由按行分开存 (不加迁移), 据此把站级那一行摘出来."""

_DIMENSION_LABEL = {
    "date": "日期",
    "runtime": "时长",
    "actors": "演员",
    "title": "标题",
    "maker": "片商",
    FALLBACK_DIMENSION: "兜底放行",
    RESCUE_UNVERIFIED_DIMENSION: "兜底结果未印证",
    UNDECIDED_DIMENSION: "同号多部未定",
}


def source_identity_finding(
    disputes: Sequence[Mapping[str, Any]], file_duration: float | None
) -> IdentityFinding | None:
    """站级身份核对里存疑的站 (没有足够把握排除, 取值照旧) 汇成一份待审结论; 没有则 None.

    差异行沿用 ``{field, nfo, online}`` 并带 ``site``: ``nfo`` 是主群 (或权威来源) 的取值, ``online`` 是存疑站的取值.
    """
    if not disputes:
        return None
    parts: list[str] = []
    fallback_sites: list[str] = []
    unverified_sites: list[str] = []
    undecided_sites: list[str] = []
    user_sites: list[str] = []
    user_fields: list[str] = []
    differences: list[dict[str, Any]] = []
    for item in disputes:
        dimensions: list[str] = list(item.get("dimensions", []))
        differences.extend(dict(row) for row in item.get("differences", []))
        main = "、".join(item.get("conflicts_with", []))
        if item.get("basis") == USER_WITNESS_BASIS:  # (fork, Q591)
            user_sites.append(item["site"])
            user_fields.extend(_DIMENSION_LABEL.get(d, d) for d in dimensions)
            continue
        if RESCUE_UNVERIFIED_DIMENSION in dimensions:
            unverified_sites.append(item["site"])
            continue
        if FALLBACK_DIMENSION in dimensions and not main:
            fallback_sites.append(item["site"])
            continue
        if UNDECIDED_DIMENSION in dimensions and not main:
            undecided_sites.append(item["site"])
            continue
        labels = "、".join(_DIMENSION_LABEL.get(d, d) for d in dimensions) or "可比的信息不够, 核对不上"  # (fork)
        main = main or "其余来源"
        parts.append(f"{item['site']} 与 {main} 不是同一部 ({labels})")
    lines = []
    if user_sites:
        lines.append(
            f"{USER_UNMATCHED_PREFIX}{'、'.join(dict.fromkeys(user_fields)) or '字段'}与所有来源都对不上 ({'、'.join(user_sites)}): "
            "各来源的值照常使用, 锁定的字段保持你改的值; 是同一部就选「是网上那部」, 不是就改番号重刮"
        )
    if parts:
        lines.append(f"{SOURCE_REASON_PREFIX}, 没有足够把握判断哪边对: " + "; ".join(parts))
    if fallback_sites:
        lines.append(_fallback_reason(fallback_sites))
    if unverified_sites:
        lines.append(_unverified_reason(unverified_sites))
    if undecided_sites:
        lines.append(
            f"{SOURCE_REASON_PREFIX}: {'、'.join(dict.fromkeys(undecided_sites))} 同一个番号有多部不同的片, 文件时长与路径线索分不出是哪一部, "
            "这次没有写入它的结果 (候选见差异行); 须人工确认这个文件是哪一部"
        )
    return IdentityFinding(
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason="\n".join(lines),
        file_duration=file_duration,
        difference_reasons=[str(DifferenceReason.SOURCE_CONFLICT)],
        differences=differences,
    )


def merge_identity_findings(*findings: IdentityFinding | None) -> IdentityFinding | None:
    """旧 NFO 的结论与站级核对的结论合并: 任一有就保留, 都没有才是 None. 先给出的结论决定判定与把握."""
    present = [f for f in findings if f is not None]
    if not present:
        return None
    first = present[0]
    if len(present) == 1:
        return first
    reasons = list(dict.fromkeys(r for f in present for r in f.difference_reasons))
    return IdentityFinding(
        verdict=first.verdict,
        confidence=first.confidence,
        reason="\n".join(f.reason for f in present if f.reason),
        file_duration=first.file_duration,
        difference_reasons=reasons,
        differences=[row for f in present for row in f.differences],
    )


_SOURCE_CONFLICT = str(DifferenceReason.SOURCE_CONFLICT)
_SITE_LEVEL_REASONS = frozenset(
    {_SOURCE_CONFLICT, str(DifferenceReason.WITNESS_CONFLICT), str(DifferenceReason.WITNESS_OVERRIDE)}
)
"""站级部分的待审原因 (相对于旧 NFO 导入留下的原因)."""


def _site_rows(review: IdentityReview) -> list[dict[str, Any]]:
    return [dict(row) for row in review.differences if "site" in row]


def site_part_of(review: IdentityReview, only_sites: Collection[str] | None = None) -> IdentityFinding | None:
    """待审里站级的那部分 (带 site 的差异行, 可只取指定站); 没有时 None."""
    rows = [row for row in _site_rows(review) if only_sites is None or row["site"] in only_sites]
    if not rows:
        return None
    reasons = [r for r in review.difference_reasons if r in _SITE_LEVEL_REASONS] or [_SOURCE_CONFLICT]
    if all(row.get("field") == RESCUE_UNVERIFIED_DIMENSION for row in rows):
        reason = _unverified_reason(sorted({row["site"] for row in rows}))
    elif all(row.get("field") == FALLBACK_DIMENSION for row in rows):
        reason = _fallback_reason(sorted({row["site"] for row in rows}))
    elif str(DifferenceReason.WITNESS_CONFLICT) in reasons:
        reason = f"{WITNESS_CONFLICT_PREFIX} ({'、'.join(sorted({row['site'] for row in rows}))}), 还没有重新核对"
    elif str(DifferenceReason.WITNESS_OVERRIDE) in reasons:
        reason = f"{WITNESS_OVERRIDE_PREFIX} ({'、'.join(sorted({row['site'] for row in rows}))}), 还没有重新核对"
    else:
        reason = f"{SOURCE_REASON_PREFIX}, 没有足够把握判断哪边对"
    return IdentityFinding(
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason=reason,
        file_duration=review.file_duration,
        difference_reasons=reasons,
        differences=rows,
    )


def merge_site_findings(old: IdentityFinding | None, new: IdentityFinding | None) -> IdentityFinding | None:
    """原有的站级待审与这次追加的结论合成一份 (差异行与理由取并集, 说明依次写出); 任何一方为空就是另一方."""
    if old is None or new is None:
        return new if old is None else old
    rows = [dict(r) for r in old.differences]
    seen = {(r.get("site"), r.get("field")) for r in rows}
    rows.extend(dict(r) for r in new.differences if (r.get("site"), r.get("field")) not in seen)
    reasons = list(dict.fromkeys([*old.difference_reasons, *new.difference_reasons]))
    return dataclasses.replace(
        new,
        reason=new.reason if new.reason in old.reason else f"{old.reason}; {new.reason}",
        difference_reasons=reasons,
        differences=rows,
        file_duration=new.file_duration if new.file_duration is not None else old.file_duration,
    )


_PROVABLE_REASONS = frozenset({str(DifferenceReason.SOURCE_CONFLICT), str(DifferenceReason.WITNESS_CONFLICT)})
_UNPROVABLE_ROWS = frozenset({FALLBACK_DIMENSION, RESCUE_UNVERIFIED_DIMENSION, UNDECIDED_DIMENSION})


async def _file_proves(repo: Repository, media_file_id: int, metadata_id: int, finding: IdentityFinding) -> bool:
    """(fork) 站与站认成不同片, 但文件片长与标题已经证明了哪一边 (``identity_corroboration``): 不请人看."""
    if not set(finding.difference_reasons) <= _PROVABLE_REASONS:
        return False
    if any(row.get("field") in _UNPROVABLE_ROWS for row in finding.differences) or "同一个番号有多部" in finding.reason:
        return False
    if any(mark in finding.reason for mark in (FALLBACK_REASON_PREFIX, UNVERIFIED_REASON_PREFIX)):
        return False
    meta = await repo.get_metadata(metadata_id)
    if meta is None:
        return False
    doubted = {str(row["site"]) for row in finding.differences if row.get("site")}
    proof = corroborating_sites(meta.raw or {}, doubted, await repo.copy_duration(media_file_id))
    if proof:
        current().info("identity doubt settled by file runtime", media_file_id=media_file_id, sites=proof)
    return bool(proof)


async def update_identity(
    repo: Repository,
    media_file_id: int,
    metadata_id: int,
    *,
    site_finding: IdentityFinding | None,
    unverified_sites: Collection[str],
) -> None:
    """按本次刮削更新身份待审: 只看站与站之间的核对 (站级存疑) 与文件片长; 有就搁置, 没有就清掉.

    (fork, A1) 旧 NFO 不是可信来源 (用户 2026-12-19), 不再产生、也不再保留「旧 NFO 与网上差别很大」类的待审: 以前的 NFO 类待审
    (没有站级差异行的) 在下一次刮削 / 重算 / 重判时按新规则重新得出结果, 不存在站级存疑就清掉 (结案记 ``recheck_passed``).

    站级部分本次没有结论时, 上次标出的站只有这次核对成了才算清掉: 抓到了、或站点明确回答没有这部片 (not_found)
    都算核对过, 本次不在路由里 / 没被查询的站也可以清; 因网络错误 / 过盾失败等没抓到的站 (``unverified_sites``) 沿用上次的差异行.
    """
    review = await repo.get_identity_review_by_media(media_file_id)
    pending = review if review is not None and review.status is IdentityReviewStatus.PENDING else None
    old_rows = _site_rows(pending) if pending is not None else []
    site_part = site_finding
    if site_part is None and pending is not None and old_rows:
        unfetched = {row["site"] for row in old_rows} & set(unverified_sites)
        if unfetched:
            site_part = site_part_of(pending, unfetched)
    if site_part is not None and await _file_proves(repo, media_file_id, metadata_id, site_part):  # (fork)
        site_part = None
    if site_part is None:
        if pending is not None:
            if not old_rows:
                current().info(
                    "legacy nfo identity review cleared: old nfo no longer judges identity",
                    media_file_id=media_file_id,
                    reasons=list(pending.difference_reasons),
                )
            await repo.clear_pending_identity(media_file_id, IdentityResolution.RECHECKED)
        return
    await record_identity(repo, media_file_id, metadata_id, site_part)
