"""(fork) 图片现值是否还跟得上当前规则: 库里正在用的海报 / 封面 / 预告片 / 剧照, 已不在按当前规则与快照算出的候选里.

离线重算 (``lineage/recompute.py::compare``) 与离线采用 (``handlers/scrape.py``) 共用这一个判据: 重算据此把图片字段算进差异,
采用据此排一次「只重做图片」的刮削 (先用缓存, 联网只为下载图片). 只看现值在不在候选里, 不看排第几: 物化按能否下载与清晰度在候选里再挑,
现值不排第一不一定是错.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, Any

from ..enums import MetadataField

if TYPE_CHECKING:
    from ..aggregate.models import AggregatedMetadata
    from ..db.models import Metadata

LIST_FIELDS: tuple[MetadataField, ...] = (
    MetadataField.THUMB_URLS,
    MetadataField.POSTER_URLS,
    MetadataField.TRAILER_URLS,
)
"""现值是列表第一项的字段 (封面 / 海报 / 预告片)."""


def _remote(url: str) -> bool:
    """来源站地址; 本地资源 (裁切出的海报、手动导入的图) 不是哪个站给的, 不拿来比."""
    return url.startswith(("http://", "https://"))


def _first_remote(urls: Iterable[str]) -> str | None:
    first = next(iter(urls), None)
    return first if first is not None and _remote(first) else None


def _stills(urls: dict[str, list[str]]) -> list[str]:
    return [url for items in urls.values() for url in items if _remote(url)]


def image_drift(
    stored: Metadata, candidate: AggregatedMetadata, locked: Collection[str] = ()
) -> dict[str, dict[str, Any]]:
    """图片字段 -> ``{stored, candidate}``: 库里的现值已不在当前候选里的字段.

    封面 / 海报 / 预告片看列表第一项 (正在用的那张), 现值是本地资源 (海报由封面裁切等) 时不比; 剧照看全部地址, 一张都不在候选里才算.
    候选为空的不算 (离线算不出候选, 不等于现值不对); 锁着的字段 (``locked``, 用户选定过的图) 不动.
    """
    out: dict[str, dict[str, Any]] = {}
    for field in LIST_FIELDS:
        name = str(field)
        if name in locked:
            continue
        current = _first_remote(getattr(stored, name) or [])
        options: list[str] = list(getattr(candidate, name) or [])
        if current is None or not options or current in options:
            continue
        out[name] = {"stored": current, "candidate": options[0]}
    if str(MetadataField.EXTRAFANART) not in locked:
        current_stills = _stills(stored.extrafanart_urls or {})
        option_stills = _stills(candidate.extrafanart_urls or {})
        if current_stills and option_stills and not set(current_stills) & set(option_stills):
            out["extrafanart_urls"] = {"stored": current_stills[0], "candidate": option_stills[0]}
    return out
