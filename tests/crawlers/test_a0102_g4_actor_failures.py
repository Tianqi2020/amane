"""(fork) 演员资料站的失败不当「站内没有」(E-15; Q374), 取页一律走统一入口 (Q287), 主机门间隔跟着限速设置 (Q577).

网络一律是假的 ``WebClient``: 每个请求都得到一个认不出的应答 (维护页 / 改版页 / 出错对象), 每个来源都必须报失败, 不能返回 ``None``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from amane.config.manager import SiteConfig
from amane.crawlers import host_gate
from amane.crawlers.actor import actor_registry
from amane.crawlers.actor.base import known_site_ids
from amane.crawlers.actor.sites.wikipedia import WikipediaActorCrawler
from amane.crawlers.http import HttpClient
from amane.net.errors import SourceError

ODD_PAGE = "<html><head><title>Maintenance</title></head><body>Please try again later.</body></html>"
ODD_JSON: dict = {"error": {"code": "maintenance"}, "errors": [{"message": "maintenance"}]}

_JAPANESE = "三上悠亜"
NAMES = {"javdatabase": "Yua Mikami", "stashdb": "Yua Mikami", "theporndb": "Yua Mikami"}


def _web() -> AsyncMock:
    web = AsyncMock()
    web.get_text.return_value = ODD_PAGE
    web.get_json.return_value = ODD_JSON
    web.post_json.return_value = ODD_JSON
    web.get_bytes.return_value = ODD_PAGE.encode()
    web.exit_router = None
    web.network_rate = None
    web.cookie_source = None
    return web


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_gate, "INTERVAL_SCALE", 0.0)


@pytest.mark.parametrize("site", actor_registry.sites())
async def test_q374_unrecognized_answer_is_a_failure_for_every_actor_site(site: str, tmp_path: Path) -> None:
    cls = actor_registry.get(site)
    assert cls is not None
    web = _web()
    crawler = cls(HttpClient(web, source=site), SiteConfig(api_token="eyJhbGciOiJIUzI1NiJ9.e30.c2ln"))
    known_site_ids.set({"fanza": "1044099", "wikidata": "Q1", "tmdb": ""})
    with pytest.raises(SourceError):
        await crawler.fetch(NAMES.get(site, _JAPANESE))


# --- 守卫: 演员来源取页只走 ``HttpClient`` 的统一入口 (质询时能转浏览器 / 过盾) ---

_SOURCES = Path(__file__).parents[2] / "src" / "amane" / "crawlers" / "actor"
_ALLOWED = {("gfriends.py", "web_client.request")}  # 仓库索引的 HEAD 探测 (GitHub 原始文件, 不是网页)
_BYPASS = re.compile(
    r"(?:^|\.)(?:web_client\.\w+|client\.(?:request|get_text|get_bytes|download))$|^(?:httpx|curl_cffi|requests|aiohttp)\."
)


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def test_q287_actor_sources_only_fetch_through_the_shared_entry() -> None:
    found: set[tuple[str, str]] = set()
    for path in _SOURCES.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = _dotted(node.func)
            if _BYPASS.search(name):
                found.add((path.name, ".".join(name.split(".")[-2:])))
    assert found - _ALLOWED == set()


# --- Q577 ---


async def test_q577_wikipedia_wikidata_requests_follow_the_host_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[float] = []

    async def paced(_client: object, _host: str, interval: float, call: object) -> dict:
        seen.append(interval)
        return {}

    monkeypatch.setattr("amane.crawlers.actor.sites.wikipedia.paced", paced)
    web = _web()
    web.network_rate = lambda host: 5.0 if host == "www.wikidata.org" else None
    crawler = WikipediaActorCrawler(HttpClient(web, source="wikipedia"))
    await crawler._wikidata_json("https://www.wikidata.org/w/api.php?action=query")
    assert seen and seen[0] < 1.0


# --- Q375 ---


def test_q375_actor_base_has_no_literal_getattr() -> None:
    text = (_SOURCES / "base.py").read_text(encoding="utf-8")
    assert not re.search(r"""(getattr|hasattr)\([^,]+,\s*["']""", text)


def test_q375_unreadable_name_list_is_logged(tmp_path: Path) -> None:
    from amane.crawlers.actor.sites.av_league_names import _read

    path = tmp_path / "names.json"
    with capture_logs() as logs:
        assert _read(path) is None  # 还没有名单: 不算问题
        assert not logs
        path.write_text("{broken", encoding="utf-8")
        assert _read(path) is None
    assert [entry["log_level"] for entry in logs] == ["warning"]
