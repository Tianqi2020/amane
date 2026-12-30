"""「某个站这次没拿到新数据」的影片清单: 补抓该站用.

两个依据合并 (同一部片同一个站只出一条):

1. 库里 ``Metadata.raw`` 的快照状态 (刮削时给没取到的站写的 ``_stale`` 标记, 见 ``aggregate/stale.py``):
   - 该站在这部片的路由里, 却没有任何快照 -> ``missing``;
   - 快照带失败类 ``_stale`` (登录失效、质询、超时等, 原因见 ``reason``) 或「没查 / 路由外」(``not_in_route`` / ``not_fetched``) -> ``failed`` / ``missing``;
   - 「跳过 (番号前缀不符)」「同号分不清」「线索对不上」「没找到旧 NFO」是确定的结论, 不算没取到.
2. 第二层最近一次判定里该站的逐站结论 (``identity_site_verdicts.verdict == 'failed'``, 即快照本身没标记 stale 但这次刮削记为失败).

3. 兜底站 (第三段, 不在路由里, 库里没有它的快照) 的失败记录 ``rescue_failures`` (``handlers/rescue_failures.py``, 台账 Q214): 未解决的一行就是一条
   ``failed`` (``source == 'rescue'``); 之后该站对这部片有答复 (取到 / 查无此片) 就解决, 不再列.

清单只读, 不改任何数据; 实际补抓用 ``ScrapePayload.only_sites``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..aggregate.reconcile import base_site
from ..aggregate.stale import (
    PINNED_REASONS,
    REASON_NFO_NOT_FOUND,
    REASON_NOT_FETCHED,
    REASON_NOT_IN_ROUTE,
    REASON_SKIPPED_BY_PREFIX,
    STALE_MARK,
    is_failure_reason,
    stale_reason,
)
from ..rescue_permanent import is_permanent_row
from .fields import ACCESS_SKIP_BASES
from .store import JUDGMENTS, VERDICTS

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from ..db.repository import Repository
    from .store import LineageStore

GAP_STATES = ("failed", "missing", "circuit_skipped", "permanent")
DEFAULT_RESCRAPE_STATES = ("failed", "circuit_skipped")
"""补抓默认只补这两类: ``missing`` 含「站里本来就没有这部片」, ``permanent`` (固定失败, 重试也不会变好) 都要显式传."""
_DEFINITE = PINNED_REASONS | {REASON_SKIPPED_BY_PREFIX, REASON_NFO_NOT_FOUND}
"""确定的结论 (这个站对这部片没有可取的数据): 不算「没拿到」."""
_PAGE = 200
REASON_SITE_NOT_FOUND = "not_found"
"""站里查无此片 (``FailureReason.NOT_FOUND``): 确定的结论, 不是「没拿到」, 不列缺口、不自动重试 (台账 Q216)."""


def is_site_not_found(snapshots: Mapping[str, Any], site: str) -> bool:
    """这部片里 ``site`` 的快照带「查无此片」标记 (第二层的逐站 failed 结论不能把它再翻成缺口)."""
    return any(base_site(k) == site and stale_reason(v) == REASON_SITE_NOT_FOUND for k, v in snapshots.items())


@dataclass(frozen=True, slots=True)
class SiteGap:
    metadata_id: int
    number: str
    variant: str
    content_type: str
    state: str
    """``failed`` (请求失败过) / ``missing`` (没有快照或没查) / ``circuit_skipped`` (上次刮削因站点登录失效熔断被跳过, 没发请求) /
    ``permanent`` (固定失败, 原因见 ``reason``: 重试也不会变好, 不自动重试, 要重试手动补抓, ``rescue_permanent``)."""
    reason: str | None
    """快照 ``_stale.reason`` (失败原因); 只靠第二层结论判出时为 ``failed``, 没有快照时为 ``None``."""
    tried_at: str | None
    source: str
    """``raw`` (库里的快照状态) / ``lineage`` (第二层逐站结论) / ``rescue`` (兜底站失败记录)."""
    next_retry_at: str | None = None
    """(fork) 暂时失败的兜底站失败行下一次自动补抓的时刻 (ISO); 固定失败 / 次数用完 / 没开自动补抓 / 不是兜底站失败行时为 ``None``."""


def classify_snapshots(snapshots: Mapping[str, Any], site: str) -> tuple[str, str | None, str | None] | None:
    """这部片里 ``site`` 的快照状态: ``(state, reason, tried_at)``; 已取到数据或结论确定返回 ``None``; 没有任何快照返回 ``("missing", None, None)``."""
    mine = {k: v for k, v in snapshots.items() if base_site(k) == site}
    if not mine:
        return ("missing", None, None)
    worst: tuple[str, str | None, str | None] | None = None
    for snap in mine.values():
        reason = stale_reason(snap)
        if reason is None:
            return None  # 有一份正常快照 (多语言站任一语言取到即可)
        if reason in _DEFINITE or reason == REASON_SITE_NOT_FOUND:
            return None
        mark = snap.get(STALE_MARK) if isinstance(snap, dict) else None
        tried = str(mark.get("tried_at")) if isinstance(mark, dict) and mark.get("tried_at") else None
        if is_failure_reason(reason):
            worst = ("failed", reason, tried)
        elif worst is None and reason in {REASON_NOT_IN_ROUTE, REASON_NOT_FETCHED}:
            worst = ("missing", reason, tried)
    return worst


async def _by_lineage(store: LineageStore | None, site: str, where: str) -> set[tuple[str, str]]:
    """第二层当前判定里该站逐站结论满足 ``where`` 的 (番号, variant)."""
    if store is None:
        return set()
    conn = await store.connection()
    cursor = await conn.execute(
        f"SELECT DISTINCT v.number, v.variant FROM {VERDICTS} v JOIN {JUDGMENTS} j ON j.id = v.judgment_id "
        f"WHERE v.superseded_at IS NULL AND j.superseded_at IS NULL AND {where} "
        "AND (v.site_key = ? OR v.site_key LIKE ?)",
        (site, f"{site}:%"),
    )
    return {(row[0], row[1] or "") for row in await cursor.fetchall()}


async def _still_wanted(repo: Repository, metadata_id: int, wanted: Sequence[str]) -> bool:
    """兜底失败行当时想补的字段现在是否仍有空着的 (字段已被别的来源补齐就不再是缺口)."""
    from ..handlers.rescue_failures import empty_wanted_fields  # 延迟导入: handlers 反过来用本模块

    meta = await repo.get_metadata(metadata_id)
    return meta is not None and bool(empty_wanted_fields(meta, list(wanted)))


SKIP_BASES = ACCESS_SKIP_BASES
"""「没发请求」的跳过原因 (``circuit_skipped`` 缺口的依据)."""


async def list_site_gaps(
    repo: Repository,
    store: LineageStore | None,
    site: str,
    *,
    routes: Mapping[str, Collection[str]],
    states: Sequence[str] = GAP_STATES,
    limit: int | None = None,
    skip_bases: Sequence[str] = SKIP_BASES,
    auto_retry: bool = False,
    retry_max: int = 0,
) -> list[SiteGap]:
    """``routes``: 内容类型 -> 该类型路由里的站名 (``hot.scraping.content_routes``); 站不在路由里的影片不列.
    ``auto_retry`` / ``retry_max``: 自动补抓设置 (``scraping.rescue_auto_retry`` / ``rescue_retry_max``), 用来算兜底失败行的下次自动重试时间."""
    from ..handlers.rescue_backoff import next_auto_retry_at  # 延迟导入: handlers 反过来用本模块

    lineage_failed = await _by_lineage(store, site, "v.verdict = 'failed'")
    lineage_circuit: dict[tuple[str, str], str] = {}  # (fork) (番号, variant) -> 跳过的依据
    for basis in SKIP_BASES:
        if basis in skip_bases:
            found = await _by_lineage(store, site, f"v.verdict = 'skipped' AND v.basis = '{basis}'")
            lineage_circuit.update((key, basis) for key in found if key not in lineage_circuit)
    rescue_rows = {row.metadata_id: row for row in await repo.unresolved_rescue_failures(site)}
    out: list[SiteGap] = []
    offset = 0
    while True:
        page = await repo.list_metadata_raw(offset=offset, limit=_PAGE)
        if not page:
            break
        offset += _PAGE
        for row in page:
            if site not in {str(s) for s in routes.get(str(row["content_type"]), ())}:
                failure = rescue_rows.get(row["id"])
                if (
                    failure is not None
                    and not failure.costar_only
                    and not await _still_wanted(repo, row["id"], failure.wanted)
                ):
                    failure = None  # 当时想补的字段现在都有了: 不再算缺口
                gap_state = "permanent" if failure is not None and is_permanent_row(failure.status) else "failed"
                if failure is not None and gap_state in states:
                    retry_at = next_auto_retry_at(failure, auto_retry=auto_retry, retry_max=retry_max)
                    out.append(
                        SiteGap(
                            metadata_id=row["id"],
                            number=row["number"],
                            variant=row["variant"] or "",
                            content_type=str(row["content_type"]),
                            state=gap_state,
                            reason=failure.reason or failure.status,
                            tried_at=failure.last_failed_at.isoformat(),
                            source="rescue",
                            next_retry_at=retry_at.isoformat() if retry_at is not None else None,
                        )
                    )
                    if limit is not None and len(out) >= limit:
                        return out
                continue
            gap = classify_snapshots(row["raw"], site)
            source = "raw"
            if (
                gap is None
                and (row["number"], row["variant"] or "") in lineage_failed
                and not is_site_not_found(row["raw"], site)
            ):
                gap, source = ("failed", "failed", None), "lineage"
            skipped = lineage_circuit.get((row["number"], row["variant"] or ""))
            if skipped is not None and (gap is None or gap[0] == "missing"):
                gap, source = ("circuit_skipped", skipped, None), "lineage"
            if gap is None or gap[0] not in states:
                continue
            out.append(
                SiteGap(
                    metadata_id=row["id"],
                    number=row["number"],
                    variant=row["variant"] or "",
                    content_type=str(row["content_type"]),
                    state=gap[0],
                    reason=gap[1],
                    tried_at=gap[2],
                    source=source,
                )
            )
            if limit is not None and len(out) >= limit:
                return out
    return out


__all__ = ["DEFAULT_RESCRAPE_STATES", "GAP_STATES", "SiteGap", "classify_snapshots", "list_site_gaps"]
