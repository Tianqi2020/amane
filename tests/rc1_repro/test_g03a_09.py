"""G03a-09: 存档多出口门在节点失败后把它从出口表里去掉, 不应出现剩 0 个出口再 ``min([])`` 抛 ``ValueError``.

剩 0 个的必要条件是这个主机的原线路出口 (``NodeHost.base.exits``) 为空. 用真的路由构造核对: 节点开着、存档站配了不存在的出口名或
没配出口时原线路出口数; 再让节点 429, 看后续请求抛什么."""

from __future__ import annotations

from typing import Any

import pytest

from amane.crawlers import archive
from amane.crawlers.archive import find_snapshots_cdx
from amane.crawlers.http import HttpClient
from amane.net import surfshark_line
from amane.net.errors import RequestError, SourceError

from ..net.test_surfshark_exits import AA, GLOBAL, ByProxy, Rig, _StubResponse


@pytest.fixture
def rig(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Rig:
    monkeypatch.setattr(surfshark_line, "CHECK_S", 0.001)
    return Rig(tmp_path, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exits",
    [[], ["no-such-exit"], ["jp1"]],
    ids=["none", "unknown-name", "named"],
)
async def test_dropping_a_node_never_leaves_zero_exits(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, exits: list[str]
) -> None:
    monkeypatch.setattr(archive, "ARCHIVE_MIN_INTERVAL", 0.0)
    jp = "http://jp1.test:1"
    hot = rig.hot(surfshark={"sites": ["archive"]}, network={"proxy_exits": {"jp1": {"url": jp}}})
    hot.scraping.site_config["wayback_dmm"].proxy_exits = exits
    session = ByProxy({AA: [_StubResponse(status=429)] * 5})
    client = await rig.client(session, hot, site="archive")
    router = client.exit_router
    assert router is not None
    hosts = router.node_hosts  # type: ignore[attr-defined]
    assert hosts and all(found.base.exits for found in hosts.values()), hosts
    http = HttpClient(web=client)
    async def ask() -> None:
        try:
            await find_snapshots_cdx(http, "https://www.example.com/a")
        except (RequestError, SourceError):
            pass  # 站点应答的失败是预期的; ValueError 会直接冒出来
        rig.clock.now += 1

    for _ in range(8):
        await ask()
        if AA in session.proxies:
            break
    assert AA in session.proxies, session.proxies
    for proxy in (GLOBAL, jp, None):  # 节点丢掉之后原线路也开始 429
        session.replies[proxy] = [_StubResponse(status=429)] * 20
    for _ in range(6):
        await ask()
