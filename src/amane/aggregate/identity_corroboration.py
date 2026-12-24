"""(fork) 身份存疑里「文件已经证明了哪一边」的判断: 片长与文件吻合、标题相同的来源够多时不请人看.

纯函数. 条件: 没被挡下、也没被点名的来源里, 片长与文件相差不超过 ``MAX_GAP_MINUTES`` 分钟的, 至少两个独立来源组 (或一个官方组)
且标题相同; 被点名的来源要么已被挡下 (值不进字段), 要么标题相同 (同一部, 按版次处理), 否则仍交人.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

from ..crawlers.models import MediaMetadata
from .actor_merge import OFFICIAL_ACTOR_SITES, site_group
from .identity import SiteView, build_views, titles_identical

MAX_GAP_MINUTES = 5
_BARRED = frozenset({"excluded", "held", "demoted"})
_OFFICIAL_GROUPS = frozenset(site_group(site) for site in OFFICIAL_ACTOR_SITES)


def _barred(snapshot: Mapping[str, Any]) -> bool:
    mark = snapshot.get("_identity")
    return isinstance(mark, Mapping) and mark.get("state") in _BARRED


def _views(raw: Mapping[str, Any]) -> tuple[dict[str, SiteView], set[str]]:
    """各站一个视图 (不含旧 NFO、旧快照、兜底补的), 与其中被身份核对挡下的站."""
    items: dict[str, MediaMetadata] = {}
    barred: set[str] = set()
    for key, snapshot in raw.items():
        site = key.split(":", 1)[0]
        if (
            site == "local_nfo"
            or not isinstance(snapshot, Mapping)
            or snapshot.get("_stale")
            or snapshot.get("_rescue")
        ):
            continue
        if _barred(snapshot):
            barred.add(site)
        if site in items and items[site].runtime:
            continue
        try:
            items[site] = MediaMetadata.model_validate(
                {k: v for k, v in snapshot.items() if not str(k).startswith("_")}
            )
        except ValueError:
            continue
    return {view.site: view for view in build_views(list(items.items()))}, barred


def corroborating_sites(raw: Mapping[str, Any], doubted: Collection[str], file_seconds: float | None) -> list[str]:
    """证明文件是哪部片的来源; 条件不满足返回空."""
    if not file_seconds:
        return []
    views, barred = _views(raw)
    minutes = file_seconds / 60

    def fits(view: SiteView) -> bool:
        runtime = view.runtime
        return bool(runtime) and abs(minutes - (runtime or 0)) <= MAX_GAP_MINUTES

    matched = [v for site, v in views.items() if site not in barred and site not in doubted and fits(v)]
    groups = {site_group(v.site) for v in matched}
    if len(groups) < 2 and not groups & _OFFICIAL_GROUPS:
        return []

    def same_title(view: SiteView) -> bool:
        return any(titles_identical(view, other) for other in matched if other.site != view.site)

    if len(matched) > 1 and not all(same_title(v) for v in matched):
        return []
    for site in doubted:
        view = views.get(site)
        if site not in barred and view is not None and not any(titles_identical(view, other) for other in matched):
            return []
    return sorted(v.site for v in matched)
