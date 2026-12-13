"""库内影片 -> 判定输入 (``LibraryFilm``): 只用各站当前快照 (``aggregate.stale.current_sources``), 旧 NFO 的署名不算网上署名 (Q178)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..aggregate.stale import current_sources
from ..utils.name_key import match_key
from .categories import DMM_CATEGORIES
from .judge import LibraryFilm
from .numbers import key_of_number

_LOCAL_SITE = "local_nfo"
DMM_SITES = frozenset({"dmm", "r18dev", "wayback_dmm"})
"""类目取自这些站的快照 (DMM 本站、r18dev 数据包、DMM 的网页存档)."""


def site_of(key: str) -> str:
    return key.split(":", 1)[0]


def _actor_name(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        return str(item.get("name") or "")
    return ""


def film_from_row(metadata_id: int, number: str, raw: Mapping[str, Any] | None) -> LibraryFilm:
    sites_by_name: dict[str, set[str]] = {}
    dmm: dict[str, None] = {}
    for key, snapshot in current_sources(raw).items():
        site = site_of(key)
        if not isinstance(snapshot, Mapping) or site == _LOCAL_SITE:
            continue
        for item in snapshot.get("actors") or ():
            name = _actor_name(item).strip()
            if name:
                sites_by_name.setdefault(match_key(name), set()).add(site)
        if site in DMM_SITES:
            for tag in snapshot.get("tags") or ():
                if isinstance(tag, str) and tag.strip() in DMM_CATEGORIES:
                    dmm[tag.strip()] = None
    # 网上署名: 任一非旧 NFO 的站点给出的署名 (只来自旧 NFO 的不算, Q178).
    web = set(sites_by_name)
    return LibraryFilm(
        metadata_id=metadata_id,
        number=number,
        key=key_of_number(number),
        web_names=frozenset(web),
        dmm_names=tuple(dmm),
    )
