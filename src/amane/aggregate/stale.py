"""站点这次没取到时, 库里旧快照的「最近失败」标记.

数据三层: ``Metadata.raw`` / ``Actor.raw`` 的站点快照是外部原始数据, 某站这次失败 (网络、登录墙、限流、超时、被拦截、
查无此片) 不能让旧快照消失; 只有站级身份核对排除 (``excluded_sources``) 才删. 失败只在旧快照里多一个内部键
``_last_failure`` (不是 ``MediaMetadata`` 字段, 反序列化时被忽略; 与 ``rescue.RESCUE_MARK`` 同类), 记失败时间与原因.
站点下次成功时整份快照被新的取代, 标记随之消失.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from ..observability.models import SiteOutcomeKind, SiteOutcomeRecord

LAST_FAILURE_MARK = "_last_failure"


def failure_marks(
    failed_sites: Iterable[str],
    outcomes: Sequence[SiteOutcomeRecord],
    *,
    at: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """站名 (去掉语言后缀) -> 失败标记 ``{at, reason, http_status?, detail?}``; 一个站有多个节点失败时取先到的那个."""
    stamp = (at or datetime.now(UTC)).isoformat()
    by_key = {row.site: row for row in outcomes if row.outcome is SiteOutcomeKind.FAILED}
    marks: dict[str, dict[str, Any]] = {}
    for key in failed_sites:
        site = key.split(":", 1)[0]
        if site in marks:
            continue
        row = by_key.get(key)
        mark: dict[str, Any] = {"at": stamp, "reason": str(row.reason) if row and row.reason else "unknown"}
        if row is not None and row.http_status is not None:
            mark["http_status"] = row.http_status
        if row is not None and row.detail:
            mark["detail"] = row.detail[:300]
        marks[site] = mark
    return marks


def stale_sites(raw: Mapping[str, Any] | None, stamp: str) -> list[str]:
    """``raw`` 里失败标记时间等于 ``stamp`` 的快照键 (本次任务沿用旧快照的站)."""
    out: list[str] = []
    for key, snap in (raw or {}).items():
        mark = snap.get(LAST_FAILURE_MARK) if isinstance(snap, dict) else None
        if isinstance(mark, dict) and mark.get("at") == stamp:
            out.append(key)
    return out
