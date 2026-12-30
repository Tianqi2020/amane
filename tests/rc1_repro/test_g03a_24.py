"""G03a-24: 同名多人时, 直取 slug 命中不应直接认定是查的那一位 (检索路径就拒绝同名多人).

前提: 站内有两位罗马字名相同的演员 (slug ``yua-mikami`` 与 ``yua-mikami-2``; 后缀形态按模块说明的推测, 未实测), 要查的可能是任一位.
页面用仓库里的真实样本, 检索结果在样本上多加一张同名卡片."""

from __future__ import annotations

import pytest

from amane.crawlers.actor.sites.javdatabase import JavDatabaseActorCrawler, idol_cards
from amane.crawlers.http import HttpClient

from ..crawlers.test_javdatabase import BASE, _page, _web

CARD = f'<div class="card-body"><p class="pcard"><a href="{BASE}/idols/yua-mikami-2/">Yua Mikami</a></p></div>'


@pytest.mark.asyncio
async def test_direct_slug_hit_is_not_trusted_when_the_name_is_shared() -> None:
    search = _page("search_yua_mikami").replace("</body>", CARD + "</body>")
    assert len({slug for name, slug in idol_cards(search, BASE) if name == "Yua Mikami"}) == 2
    web, requested = _web(
        {f"{BASE}/idols/yua-mikami/": _page("idol_yua-mikami"), f"{BASE}/?s=Yua%20Mikami": search}
    )
    meta = await JavDatabaseActorCrawler(HttpClient(web=web)).fetch("Yua Mikami")
    assert meta is None, f"took {meta.source_url} after {requested}"
