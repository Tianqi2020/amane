"""(fork) 同一外部页 (站点自己的人物编号) 被库里两位演员同时采用时的互斥: 站点页面 -> 用来比对的编号.

判定在 ``actor_identity._apply_page_claims``; 别的演员是否采用着同一页由 ``db/repos/actor_page_claims.py`` 查
(合并后的 ``Actor.provider_ids``, 加上身份记录 ``detail.page_ids`` 里采用的或因互斥没采用的).
"""

from collections.abc import Mapping

from ..crawlers.actor import ActorMetadata
from .actor_dup import SITE_KEYS, normalize_id

__all__ = ["own_page_ids"]

_EXTRA_KEYS: Mapping[str, frozenset[str]] = {
    "wikidata": SITE_KEYS["wikipedia"],
    "dmm": frozenset({"fanza"}),
}
"""``SITE_KEYS`` 之外, 站点自己给的人物编号键 (wikidata 与 wikipedia 同一套编号; DMM 女优页 (``dmm_actress``) 给 FANZA 编号)."""


def own_page_ids(site: str, meta: ActorMetadata) -> dict[str, str]:
    """页面自己的人物编号 (归一后): 站点名同名的键, 加上 ``SITE_KEYS`` / ``_EXTRA_KEYS`` 里这个站的键. 第三方转录的编号 (stash-box 的链接) 不算."""
    keys = {site} | SITE_KEYS.get(site, frozenset()) | _EXTRA_KEYS.get(site, frozenset())
    return {key: norm for key in sorted(keys) if (norm := normalize_id(key, meta.provider_ids.get(key)))}
