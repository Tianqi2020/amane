"""(fork) 演员简介取哪个站的: 维基词条优先, 别的站按资料来源顺序.

资料来源顺序 (``crawlers/actor/profile_order.py``) 按生日、身材等字段的覆盖排, minnano 在维基前面; 简介则相反: 维基是编辑过的词条,
minnano 是站点用户写的几句经历.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..enums import SiteName

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..crawlers.actor import ActorMetadata
    from .actor import AggregatedActor

_FIRST = SiteName.WIKIPEDIA.value


def prefer_wiki_overview(out: AggregatedActor, kept: Mapping[str, ActorMetadata]) -> None:
    """``kept`` 是通过身份核对的来源; 其中维基有简介时换成它的 (``out`` 原地改)."""
    page = kept.get(_FIRST)
    if page is not None and page.overview:
        out.overview = page.overview
        out.field_sources["overview"] = _FIRST
