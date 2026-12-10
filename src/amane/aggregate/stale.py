"""站点这次没取到时, 库里保留下来的旧快照的「旧数据」标记.

数据三层: ``Metadata.raw`` / ``Actor.raw`` 的站点快照是外部原始数据, 某站这次没取到 (网络、登录墙、限流、超时、被拦截、
查无此片, 或没查: 路由里删掉了、按番号前缀跳过、同号多条目分不清、结果与线索对不上) 不能让旧快照消失; 只有站级身份核对排除
(``excluded_sources``) 才删 (待数据三层第 0 期的「覆盖 / 删除前先归档」合入后改成先归档再删).

保留下来的快照多一个内部键 ``_stale: {at, reason, http_status?, detail?}``: ``at`` 是这次任务的时间, ``reason`` 是失败原因
(``FailureReason`` 的值) 或 ``skipped_by_prefix`` / ``not_in_route`` / ``not_fetched`` / ``ambiguous`` / ``clue_mismatch``.
它不是 ``MediaMetadata`` 字段 (反序列化时被忽略, 与 ``rescue.RESCUE_MARK`` 同类); 站点下次取到时整份快照被新的取代, 标记随之消失.

**读库的地方一律经 ``current_sources``**: 带 ``_stale`` 的快照是「最后一次取到的数据」, 可能已经过时或属于另一部片,
不能当作这部片现在的证据 (审核比对、完整性、分类 / 标签统计、评分人数、系列文件夹审核)、也不应让用户当现值去选.
唯一的例外是缓存复用: 重刮复用库里快照时, 带 ``_stale`` 的快照照常可用 (理由: 它是最后一次真正取到的数据, 总好过没有; 复用后
任务结果把它记为缓存命中, 库里的标记不被冲掉, 见 ``handlers/scrape.py``).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..observability.models import SiteOutcomeKind, SiteOutcomeRecord

STALE_MARK = "_stale"

REASON_SKIPPED_BY_PREFIX = "skipped_by_prefix"
REASON_NOT_IN_ROUTE = "not_in_route"
REASON_NOT_FETCHED = "not_fetched"
REASON_AMBIGUOUS = "ambiguous"
REASON_CLUE_MISMATCH = "clue_mismatch"


def is_stale(snapshot: object) -> bool:
    return isinstance(snapshot, Mapping) and STALE_MARK in snapshot


def current_sources(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """``raw`` 去掉带 ``_stale`` 的快照: 读库证据一律用它."""
    return {key: snap for key, snap in (raw or {}).items() if not is_stale(snap)}


def stale_marks(
    failed_sites: Iterable[str],
    outcomes: Sequence[SiteOutcomeRecord],
    *,
    skipped_by_prefix: Collection[str] = (),
    clue_mismatch: Collection[str] = (),
    at: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """站名 (去掉语言后缀) -> 旧数据标记. 同一站有多个理由时: 线索对不上 > 失败原因 > 前缀跳过; 一个站有多个节点失败取先到的."""
    stamp = (at or datetime.now(UTC)).isoformat()
    by_key = {row.site: row for row in outcomes if row.outcome is SiteOutcomeKind.FAILED}
    marks: dict[str, dict[str, Any]] = {}
    for key in skipped_by_prefix:
        marks.setdefault(key.split(":", 1)[0], {"at": stamp, "reason": REASON_SKIPPED_BY_PREFIX})
    for key in failed_sites:
        site = key.split(":", 1)[0]
        row = by_key.get(key)
        mark: dict[str, Any] = {"at": stamp, "reason": str(row.reason) if row and row.reason else "unknown"}
        if row is not None and row.http_status is not None:
            mark["http_status"] = row.http_status
        if row is not None and row.detail:
            mark["detail"] = row.detail[:300]
        if marks.get(site, {}).get("reason") in (None, REASON_SKIPPED_BY_PREFIX):
            marks[site] = mark
    for key in clue_mismatch:
        marks[key.split(":", 1)[0]] = {"at": stamp, "reason": REASON_CLUE_MISMATCH}
    return marks


def stale_sites(raw: Mapping[str, Any] | None, stamp: str) -> list[str]:
    """``raw`` 里 ``_stale.at`` 等于 ``stamp`` 的快照键 (本次任务沿用旧快照的站, 含失败与没查的)."""
    out: list[str] = []
    for key, snap in (raw or {}).items():
        mark = snap.get(STALE_MARK) if isinstance(snap, Mapping) else None
        if isinstance(mark, Mapping) and mark.get("at") == stamp:
            out.append(key)
    return out


@dataclass(frozen=True)
class StalePlan:
    """保存 ``raw`` 时怎样处理库里有、而本次没带来新快照的站."""

    at: str
    """这次任务的时间 (ISO); 写进 ``_stale.at``, ``stale_sites`` 凭它认出本次沿用的快照."""
    marks: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    """站名 -> 明确的旧数据标记 (失败原因 / 前缀跳过 / 线索对不上)."""
    default_reason: str = REASON_NOT_FETCHED
    """没有明确标记的站的原因 (同号多条目分不清时为 ``ambiguous``)."""
    routed_sites: Collection[str] | None = None
    """本次路由里的站名; 给出时, 不在其中的站原因记 ``not_in_route``."""
    untouched_sites: Collection[str] = ()
    """本次是缓存命中的节点键 / 站名: 库里的快照整份保留 (含内部键), 不打标记."""


def merge_raw_keep_stale(kept: Mapping[str, Any], incoming: Mapping[str, Any], plan: StalePlan) -> dict[str, Any]:
    """本次真正取到的站整份取代旧快照; 其余旧快照保留, 没有标记的补 ``_stale``, 缓存命中的原样不动 (含 ``_`` 开头的内部键)."""
    untouched = set(plan.untouched_sites)
    merged: dict[str, Any] = {}
    for key, snap in kept.items():
        site = key.split(":", 1)[0]
        if key in incoming or key in untouched or not isinstance(snap, Mapping):
            merged[key] = snap
            continue
        mark = plan.marks.get(site)
        if mark is None:
            if STALE_MARK in snap:
                merged[key] = snap
                continue
            reason = (
                REASON_NOT_IN_ROUTE
                if plan.routed_sites is not None and site not in plan.routed_sites
                else plan.default_reason
            )
            mark = {"at": plan.at, "reason": reason}
        merged[key] = {**snap, STALE_MARK: dict(mark)}
    merged.update(incoming)
    for key in untouched:
        if key in kept:
            merged[key] = kept[key]
    return merged
