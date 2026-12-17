"""身份待审: 旧 NFO 导入没能确认视频就是刮到的这部片时, 整理前搁置该文件, 直到人工确认."""

import re
from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ..aggregate.identity import FALLBACK_DIMENSION, RESCUE_UNVERIFIED_DIMENSION
from ..aggregate.reconcile import DifferenceReason
from ..crawlers.same_number import UNDECIDED_DIMENSION
from ..db.models import IdentityResolution, IdentityReview, IdentityReviewStatus, IdentityVerdict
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
"""用户文件证据 (旧 NFO / 锁定值 / 文件时长) 参与站级核对留下的待审理由的开头 (站级部分的一行)."""
UNVERIFIED_REASON_PREFIX = "兜底来源"
"""主链全部落空、兜底结果没有参照也没凑够独立佐证时的待审理由开头 (站级部分的一行)."""
_SITE_REASON_PREFIXES = (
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
    differences: list[dict[str, Any]] = []
    for item in disputes:
        dimensions: list[str] = list(item.get("dimensions", []))
        differences.extend(dict(row) for row in item.get("differences", []))
        main = "、".join(item.get("conflicts_with", []))
        if RESCUE_UNVERIFIED_DIMENSION in dimensions:
            unverified_sites.append(item["site"])
            continue
        if FALLBACK_DIMENSION in dimensions and not main:
            fallback_sites.append(item["site"])
            continue
        if UNDECIDED_DIMENSION in dimensions and not main:
            undecided_sites.append(item["site"])
            continue
        labels = "、".join(_DIMENSION_LABEL.get(d, d) for d in dimensions)
        parts.append(f"{item['site']} 与 {main} 不是同一部 ({labels})")
    lines = []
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


def witness_identity_finding(
    witness: Mapping[str, Any] | None,
    held: Sequence[Mapping[str, Any]],
    excluded: Sequence[Mapping[str, Any]],
    file_duration: float | None,
) -> IdentityFinding | None:
    """用户文件的证据 (``AggregateResult.witness``) 留下的待审: 只有定不下 (``held``) => ``witness_conflict``, 对立站不供值.
    其余情形 (用户定的 / 文件印证 / 失信 / 无对立站 / 旧 NFO 加至少两个独立站点组且多于对立方的多数 ``vote``) 不进待审.

    ``vote`` 原先留一条 ``witness_override`` 待审 (「没有文件时长印证, 请确认」), 但它的前提就是网上多数 (至少两个独立站点组, 且多于对立方)
    本来站在旧 NFO 一边, 被排除的只是少数派 (用户 2026-12-16 第六批改成按多数认定); ``excluded`` 参数保留给调用方, 不再用.
    ``witness_conflict`` 待审挡住整理 (身份待审未处理就不可整理). 差异行带 ``site``: ``nfo`` 是用户文件 (旧 NFO / 锁定值) 的取值, ``online`` 是对立站的取值.
    """
    if not witness or witness.get("decision") != "held":
        return None
    rows = held
    sites = [str(item["site"]) for item in rows]
    if not sites:
        return None
    differences = [dict(row) for item in rows for row in item.get("differences", [])]
    note = str(witness.get("note") or "")
    return IdentityFinding(
        verdict=IdentityVerdict.UNDECIDED,
        confidence=None,
        reason=(
            f"{WITNESS_CONFLICT_PREFIX} ({'、'.join(sites)}), "
            "定不下哪边对: 对立站没有排除, 但它们的值不进任何字段 (没有站可取的字段改用旧 NFO 的值或保留原值)"
        )
        + (f"; {note}" if note else ""),
        file_duration=file_duration,
        difference_reasons=[str(DifferenceReason.WITNESS_CONFLICT)],
        differences=differences,
    )


_VOTE_NOTE = re.compile(r"旧 NFO 与 (?P<sites>[^\s(（;]+?) \((?P<sup>\d+) 组\) 同片, 对立 (?P<opp>\d+) 组")


def witness_vote_majority(reason: str) -> tuple[int, int] | None:
    """老的 ``witness_override`` 待审理由里记着的 (同片组数, 对立组数); 读不出返回 None. 离线重审按它认定多数 (见 ``rejudge.identity``)."""
    m = _VOTE_NOTE.search(reason or "")
    return (int(m["sup"]), int(m["opp"])) if m else None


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


def nfo_part_of(review: IdentityReview) -> IdentityFinding | None:
    """待审里旧 NFO 的那部分 (去掉站级的原因与带 site 的差异行), 判定与把握保留旧值; 没有旧 NFO 的原因时 None."""
    reasons = [r for r in review.difference_reasons if r not in _SITE_LEVEL_REASONS]
    if not reasons:
        return None
    # 合并待审的理由是按行分开存的: 站级那一行不属于旧 NFO 部分.
    nfo_reason = "\n".join(
        line for line in review.reason.split("\n") if line and not line.startswith(_SITE_REASON_PREFIXES)
    )
    return IdentityFinding(
        verdict=review.verdict or IdentityVerdict.UNDECIDED,  # 待确认的行必有判定; 结案行清空了, 不会走到这里
        confidence=review.confidence,
        reason=nfo_reason,
        file_duration=review.file_duration,
        difference_reasons=reasons,
        differences=[dict(row) for row in review.differences if "site" not in row],
    )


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


async def update_identity(
    repo: Repository,
    media_file_id: int,
    metadata_id: int,
    *,
    has_legacy: bool,
    nfo_finding: IdentityFinding | None,
    site_finding: IdentityFinding | None,
    unverified_sites: Collection[str],
) -> None:
    """按本次刮削更新身份待审: 旧 NFO 的结论与站级存疑的结论合并, 任一有就搁置, 都没有才清掉.

    - 有旧 NFO 的刮削: 旧 NFO 部分整体按本次结论替换.
    - 没有旧 NFO 的刮削: 不重新判断旧 NFO, 已有待审里旧 NFO 的原因与差异行、判定与把握保留, 只替换站级部分.
    - 站级部分本次没有结论时, 上次标出的站只有这次核对成了才算清掉: 抓到了、或站点明确回答没有这部片 (not_found)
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
    nfo_part = nfo_finding if has_legacy else (nfo_part_of(pending) if pending is not None else None)
    final = merge_identity_findings(nfo_part, site_part)
    if has_legacy:
        await record_identity(repo, media_file_id, metadata_id, final)
        return
    if final is None:
        if pending is not None and old_rows:
            await repo.clear_pending_identity(media_file_id, IdentityResolution.RECHECKED)
        return
    if site_part is not None or old_rows:
        await record_identity(repo, media_file_id, metadata_id, final)
