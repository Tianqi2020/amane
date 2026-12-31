"""(fork, Q577) 来源的主机门间隔跟着限速设置调快; 默认设置下间隔不变."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, cast

import pytest

from amane.config.manager import SiteConfig, default_site_rate
from amane.crawlers import host_gate
from amane.crawlers.sites.avwiki import AvWikiCrawler
from amane.enums import SiteName
from amane.net.errors import SourceError

if TYPE_CHECKING:
    from amane.crawlers.http import HttpClient

HOST = "example.invalid"


class _Web:
    def __init__(self, rates: dict[str, float]) -> None:
        self.network_rate = rates.get
        self.offline_replay = False


class _Client:
    def __init__(self, rates: dict[str, float] | None = None) -> None:
        self.web_client = _Web(rates or {})

    async def get_html(self, url: str, **kwargs: object) -> str:
        return "<html></html>"


def _interval(site: SiteName, rate: float | None, default: float, network: dict[str, float] | None = None) -> float:
    config = SiteConfig(rate_limit=rate)
    return host_gate.site_interval(cast("HttpClient", _Client(network)), HOST, config, site, default)


@pytest.mark.parametrize(
    ("site", "default"),
    [
        (SiteName.AVWIKI, 5.0),
        (SiteName.JAVDATABASE, 5.0),
        (SiteName.JAVTRAILERS, 5.0),
        (SiteName.SURUGAYA, 6.0),
        (SiteName.AV_LEAGUE, 3.0),
        (SiteName.DMM, 1.0),
        (SiteName.WIKIDATA, 1.0),
    ],
)
def test_default_settings_keep_the_interval(site: SiteName, default: float) -> None:
    assert _interval(site, default_site_rate(site), default) == pytest.approx(default)


def test_faster_rate_shortens_and_slower_rate_keeps() -> None:
    base = default_site_rate(SiteName.SURUGAYA)
    assert _interval(SiteName.SURUGAYA, base * 3, 6.0) == pytest.approx(2.0)
    assert _interval(SiteName.SURUGAYA, base / 3, 6.0) == 6.0  # 调慢由限速器管
    assert _interval(SiteName.SURUGAYA, None, 6.0) == 6.0


def test_network_rate_of_the_host_wins() -> None:
    base = default_site_rate(SiteName.AVWIKI)
    assert _interval(SiteName.AVWIKI, base, 5.0, {HOST: base * 5}) == pytest.approx(1.0)
    assert _interval(SiteName.AVWIKI, base * 5, 5.0, {HOST: base}) == 5.0


@pytest.mark.parametrize(("rate", "expected"), [(0.2, 5.0), (1.0, 1.0)])
@pytest.mark.asyncio
async def test_crawler_passes_the_site_setting_to_the_gate(
    monkeypatch: pytest.MonkeyPatch, rate: float, expected: float
) -> None:
    seen: list[float] = []

    async def fake_paced(client: object, host: str, interval: float, call: object) -> str:
        seen.append(interval)
        return "<html></html>"

    monkeypatch.setattr("amane.crawlers.sites.avwiki.paced", fake_paced)
    crawler = AvWikiCrawler(cast("HttpClient", _Client()), SiteConfig(rate_limit=rate))
    with contextlib.suppress(SourceError):  # 空网页解析不出内容
        await crawler._load("https://av-wiki.net/abc-001/", None)
    assert seen == [pytest.approx(expected)]
