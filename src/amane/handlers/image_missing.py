"""(fork) 图片最终没下到而来源本来给了地址: 记「完成但有问题」(哪个站、什么原因), 并给只重做图片的办法.

网络类原因 (连不上、超时、429、5xx) 走现有的自动重试 (``transient.RETRY_DELAYS_S``); 其余只给「重做失败项」.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from .. import task_issues
from ..enums import DownloadableResource
from .models import CacheKind, ScrapePart
from .protocol import RetryPlan

if TYPE_CHECKING:
    from datetime import datetime

    from ..media.resource_store import DownloadProblem, ResourceStore
    from .models import ScrapePayload

_STEPS = {"cover": "封面没下到", "poster": "海报没下到", "stills": "剧照没下全"}


@dataclass(frozen=True)
class Missing:
    kind: str
    site: str
    cause: str
    status: int | None
    transient: bool
    count: int = 1
    held_until: datetime | None = None
    """可能过一会就好的那些网址这次都没发请求 (还在再试间隔内) 时, 最早哪个到期."""

    def text(self) -> str:
        if self.cause == "network":
            what = "连不上"
        elif self.cause == "http":
            what = f"服务器返回 {self.status}"
        elif self.cause == "gone":
            what = "来源上已经没有这张图"
        elif self.cause == "broken":
            what = "下到的不是完好的图"
        elif self.cause == "rejected":
            what = "下到的图不采用"
        else:
            what = "原因见任务日志"
        return f"{self.site}: {what}" + (f" ({self.count} 张)" if self.kind == "stills" else "")


async def _have(store: ResourceStore, urls: Sequence[str]) -> set[str]:
    rows = await store.rows_for(list(urls))
    return {u for u in urls if u in rows or not u.startswith("http")}


def _describe(
    kind: str, urls: Sequence[str], store: ResourceStore, sites: Mapping[str, str], count: int = 1
) -> Missing:
    problems: list[tuple[str, DownloadProblem]] = [(u, p) for u in urls if (p := store.problem(u)) is not None]
    url, problem = next((item for item in problems if item[1].transient), problems[0] if problems else (urls[0], None))
    retryable = [p for _, p in problems if p.transient]
    held = [p.held_until for p in retryable if p.held_until is not None]
    return Missing(
        kind,
        sites.get(url) or "?",
        problem.cause if problem is not None else "unknown",
        problem.status if problem is not None else None,
        problem.transient if problem is not None else False,
        count,
        min(held) if held and len(held) == len(retryable) else None,
    )


async def find_missing(
    store: ResourceStore,
    *,
    kinds: Sequence[DownloadableResource],
    cover_missing: bool,
    thumbs: Sequence[str],
    posters: Sequence[str],
    stills: Mapping[str, Sequence[str]],
    sources: Mapping[str, Mapping[str, str]],
    locked: set[str],
) -> list[Missing]:
    """``thumbs`` / ``posters`` / ``stills`` 是最终写库的值; ``sources``: 字段名 -> 网址 -> 站键."""
    out: list[Missing] = []
    if cover_missing and thumbs and "thumb_urls" not in locked:
        out.append(_describe("cover", thumbs, store, sources.get("thumb_urls", {})))
    if (
        DownloadableResource.poster in kinds
        and "poster_urls" not in locked
        and posters
        and posters[0].startswith("http")
        and not await _have(store, posters[:1])
    ):
        out.append(_describe("poster", posters, store, sources.get("poster_urls", {})))
    urls = [u for group in stills.values() for u in group]
    if DownloadableResource.extrafanart in kinds and "extrafanart_urls" not in locked and urls:
        have = await _have(store, urls)
        sites = {u: site for site, group in stills.items() for u in group}
        if not have:
            out.append(_describe("stills", urls, store, sites, len(urls)))
        elif lost := [u for u in urls if u not in have and (p := store.problem(u)) is not None and p.transient]:
            out.append(_describe("stills", lost, store, sites, len(lost)))
    return out


def report_missing(number: str, found: Sequence[Missing]) -> None:
    for item in found:
        task_issues.warn(
            _STEPS[item.kind],
            number,
            item.text(),
            code="image_missing",
            params={
                "kind": item.kind,
                "cause": item.cause,
                "site": item.site,
                "status": str(item.status or ""),
                "count": str(item.count),
            },
        )


def images_retry(payload: ScrapePayload, found: Sequence[Missing]) -> RetryPlan | None:
    """只重做图片的办法 (条目已经写好: 不挂文件、不整理). 离线重算和缺项补问不排."""
    if not found:
        return None
    plan = images_redo(
        payload,
        "; ".join(f"{_STEPS[i.kind]} ({i.text()})" for i in found),
        len(found),
        network=any(i.transient for i in found),
    )
    waiting = [i.held_until for i in found if i.transient]
    until = min((t for t in waiting if t is not None), default=None)
    if plan is None or until is None or None in waiting:  # 有一项是真去取了没取到: 照常计次
        return plan
    return replace(plan, held_until=until.timestamp())


def images_redo(payload: ScrapePayload, reason: str, items: int, *, network: bool = True) -> RetryPlan | None:
    """``network`` 为真时任务执行器按 ``transient.RETRY_DELAYS_S`` 自动排 (次数有限、间隔递增), 否则只给手动的「重做失败项」."""
    if payload.offline or payload.backfill:
        return None
    again = payload.model_copy(
        update={
            "parts": {ScrapePart.images},
            "only_sites": [],
            "fresh_sites": [],
            "use_cache": {CacheKind.metadata, CacheKind.trans},
            "media_file_id": None,
            "legacy_nfo": False,
            "no_organize": True,
            "refetch_images": False,
        }
    )
    return RetryPlan(reason, again.model_dump(mode="json"), items, network=network)
