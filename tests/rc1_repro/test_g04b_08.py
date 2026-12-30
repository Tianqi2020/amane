"""G04b-08: 交给旧 NFO 比对的逐站证据里不应含旧 NFO 自己的快照.

``evidence_raw`` 本身不排除 ``local_nfo``; 这里走真实的刮削处理, 在两种能同时出现「旧 NFO 快照」和比对的情形下记下实际传进去的证据:
(1) 路由里有 local_nfo、带旧 NFO 文件且开了读取; (2) 库里存着 local_nfo 快照、之后不带文件重刮."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

import pytest

from amane.config import HotSettings, NfoImportConfig
from amane.enums import SiteName
from amane.handlers import ScrapeHandler

from ..handlers.test_legacy_nfo_import import OnlineCrawler, _media, _payload

if TYPE_CHECKING:
    from pathlib import Path

    from amane.db.repository import Repository
    from amane.media import ResourceStore


class NfoSite:
    async def fetch(self, query, options=None):  # type: ignore[no-untyped-def]
        return await OnlineCrawler().fetch(query)


class Factory:
    async def get_crawlers(self, names: Iterable[str]) -> dict:
        return {"javdb": OnlineCrawler(), "local_nfo": NfoSite()}


@pytest.mark.asyncio
async def test_legacy_nfo_is_never_its_own_evidence(
    repo: Repository, resource_store: ResourceStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []
    real = ScrapeHandler._fallback_from_nfo

    async def spy(self: ScrapeHandler, nfo: Any, online: Any, site_raw: Any, **kwargs: Any) -> Any:
        seen.append(sorted(site_raw))
        return await real(self, nfo, online, site_raw, **kwargs)

    monkeypatch.setattr(ScrapeHandler, "_fallback_from_nfo", spy)
    config = HotSettings(nfo_import=NfoImportConfig(auto_on_scrape=True))
    routes = config.scraping.content_routes
    for content_type in routes:
        routes[content_type] = [SiteName.JAVDB, SiteName.LOCAL_NFO]
    handler = ScrapeHandler(repo=repo, factory=Factory(), resource_store=resource_store, pipeline_config=config)
    media_id = await _media(repo, tmp_path)
    first = await handler.handle(_payload(media_id))
    assert first.success, first.error
    meta = await repo.get_metadata_by_number("ABC-123")
    assert meta is not None and "local_nfo" in meta.raw
    again = _payload(None)
    again.legacy_nfo = False
    second = await handler.handle(again)  # 路由里仍有 local_nfo: 结果里带着它, 快照比对被跳过
    assert second.success, second.error
    for content_type in routes:
        routes[content_type] = [SiteName.JAVDB]
    third = await handler.handle(again)  # 路由里拿掉 local_nfo: 用库里存的快照比对
    assert third.success, third.error
    assert len(seen) >= 2, f"comparison ran {len(seen)} time(s): {seen}"
    assert all("local_nfo" not in keys for keys in seen), seen
