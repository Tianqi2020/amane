"""G03a-10: 库里记着的 Q 号在 Wikidata 被合并 (重定向) 后仍应取到合并后的条目.

前提: ``Special:EntityData/<旧号>.json`` 跟随重定向返回的 ``entities`` 以目标 Q 号为键 (Wikidata 的既有行为; 本次没联网实测,
应答按此构造, 条目内容用仓库里的真实样本). 只走「库里已有 wikidata 编号」这条路."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from amane.crawlers.actor.base import known_site_ids
from amane.crawlers.actor.sites.wikidata import WikidataActorCrawler
from amane.crawlers.http import HttpClient

from ..crawlers.test_wikidata_actor import QID, _json


@pytest.mark.asyncio
async def test_merged_entity_is_followed() -> None:
    web = AsyncMock()
    web.get_json.return_value = _json("entity_q11621180")  # 键是目标号 QID
    token = known_site_ids.set({"wikidata": "Q900000001"})  # 库里记的是被合并掉的旧号
    try:
        meta = await WikidataActorCrawler(HttpClient(web=web)).fetch("葵つかさ")
    finally:
        known_site_ids.reset(token)
    assert web.get_json.await_count == 1
    assert meta is not None, f"entity keyed {QID} was treated as missing"
