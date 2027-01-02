"""(fork) RC1 爬虫与网络几条台账的验收: Q485 Q577 Q374 Q376 Q454 Q536. 每条经已有接口测行为."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from amane.aggregate.media_urls import drop_unusable_media
from amane.aggregate.models import AggregatedMetadata
from amane.config.manager import NetworkConfig, SiteConfig, default_site_rate
from amane.crawlers.actor.sites.theporndb import ThePornDBActorCrawler
from amane.crawlers.http import HttpClient
from amane.crawlers.models import MediaMetadata
from amane.crawlers.sites.avwiki import AvWikiCrawler
from amane.enums import SiteName
from amane.net.errors import SourceError
from amane.net.proxy_pool import _known_exits

DOCS = Path(__file__).parents[2] / "docs" / "dev"


def test_q485_one_proxy_address_is_one_exit_group() -> None:
    """同一端口起两个名字 (含全局代理) 算同一个 IP, 主机门不当两份额度."""
    network = NetworkConfig.model_validate(
        {"proxy": "http://127.0.0.1:1001", "proxy_exits": {"jp1": {"url": "http://localhost:1001"}}}
    )
    named, _direct, global_spec = _known_exits(network)
    assert global_spec is not None
    assert named["jp1"].group == global_spec.group


@pytest.mark.asyncio
async def test_q577_a_faster_site_rate_shortens_the_host_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []

    async def paced(_client: object, _host: str, interval: float, _call: object) -> str:
        seen.append(interval)
        return ""

    monkeypatch.setattr("amane.crawlers.sites.avwiki.paced", paced)
    web = AsyncMock()
    web.network_rate = lambda _host: None
    faster = default_site_rate(SiteName.AVWIKI)
    assert faster
    crawler = AvWikiCrawler(HttpClient(web=web), SiteConfig(rate_limit=faster * 5))
    with contextlib.suppress(SourceError):  # 空网页解析不出内容
        await crawler._load("https://av-wiki.net/abc-001/", None)
    assert seen == [pytest.approx(1.0)]


@pytest.mark.asyncio
async def test_q374_graphql_errors_are_failures_not_misses() -> None:
    web = AsyncMock()
    web.get_json.return_value = {"errors": [{"message": "boom"}], "data": None}
    web.post_json.return_value = {"errors": [{"message": "boom"}], "data": None}
    with pytest.raises(SourceError):
        await ThePornDBActorCrawler(HttpClient(web=web), SiteConfig(api_token="FAKE-TOKEN")).fetch("Someone")


def test_q376_crawler_docs_match_the_code() -> None:
    crawlers = (DOCS / "crawlers.md").read_text(encoding="utf-8")
    testing = (DOCS / "crawler-testing.md").read_text(encoding="utf-8")
    assert not re.search(r"主机门约 7 秒", crawlers)
    assert not re.search(r"默认直连、每 3 秒一次", crawlers)
    assert not re.search(r"Wikipedia[^\n]*必须 `?get_text", testing)


@pytest.mark.asyncio
async def test_q454_unrecognised_page_is_a_failure() -> None:
    from amane.crawlers.actor.sites.sougouwiki import SougouWikiActorCrawler

    web = AsyncMock()
    web.get_text.return_value = "<html><head><title>notice</title></head><body><p>later</p></body></html>"
    with pytest.raises(SourceError):
        await SougouWikiActorCrawler(HttpClient(web=web)).fetch("葵つかさ")


def test_q536_trailer_under_the_maker_cover_code_is_kept() -> None:
    url = "https://cc3001.dmm.co.jp/litevideo/freepv/1/164/164abcr054r/164abcr054r_dmb_w.mp4"
    result = AggregatedMetadata(number="ABCS-054", trailer_urls=[url])
    fetched: dict[str, Any] = {
        "nagae": MediaMetadata(number="ABCS-054", thumb_urls=["https://x.example/2007/12/abcr-054_l.jpg"])
    }
    drop_unusable_media(result, fetched, "ABCS-054")
    assert result.trailer_urls == [url]
