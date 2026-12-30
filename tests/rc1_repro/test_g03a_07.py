"""G03a-07: 认不出的 200 页 (维护页 / 拦截页 / 改版页) 应当报错, 不当「站内没有」(口径同 minnano).

前提: 站点 200 返回一张与站点版式毫无关系的页面. 三站真实的拦截页长什么样没有样本, 这里用最小的通用维护页 (联网核实不做)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor.sites.av_league import AvLeagueActorCrawler
from amane.crawlers.actor.sites.avwiki_perfect import AvWikiPerfectActorCrawler
from amane.crawlers.actor.sites.sougouwiki import SougouWikiActorCrawler
from amane.crawlers.http import HttpClient
from amane.net.errors import SourceError

PAGE = "<html><head><title>メンテナンス中</title></head><body><p>しばらくしてからお試しください</p></body></html>"


@pytest.mark.asyncio
@pytest.mark.parametrize("crawler", [AvLeagueActorCrawler, SougouWikiActorCrawler, AvWikiPerfectActorCrawler])
async def test_unrecognised_page_is_a_failure_not_a_miss(crawler: type) -> None:
    web = AsyncMock()
    web.get_text.return_value = PAGE
    with pytest.raises(SourceError):
        result = await crawler(HttpClient(web=web)).fetch("葵つかさ")
        print("returned", result)
