"""(fork) Q391: WAAP 的请求经主机门, 默认设置下每秒 2 次."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.config import HotSettings
from amane.crawlers import archive, host_gate
from amane.crawlers.http import HttpClient
from amane.crawlers.models import SearchQuery
from amane.crawlers.sites.waap import WaapCrawler


@pytest.mark.asyncio
async def test_q391_default_waap_requests_wait_half_a_second(monkeypatch: pytest.MonkeyPatch) -> None:
    """Q391: 默认设置下发出的请求在门上按 0.5 秒间隔排队 (用户 12-31 定保持每秒 2 次)."""
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 1.0, raising=False)
    used: list[float] = []

    async def run(_self: object, interval: float, call: Any, **_: object) -> Any:
        used.append(interval)
        return await call()

    monkeypatch.setattr(archive.ArchiveGate, "run", run)
    web = AsyncMock()
    web.get_text.return_value = (Path(__file__).parent / "fixtures" / "waap" / "search_ecb173.html").read_text(
        encoding="utf-8"
    )
    config = HotSettings().scraping.site_config["waap"]
    await WaapCrawler(HttpClient(web=web), config).fetch(SearchQuery(number="ECB-999"))
    assert used and set(used) == {0.5}
