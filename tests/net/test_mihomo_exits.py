"""(fork) 一个 mihomo 连接多个节点: 配置、部分不通、进程回收. 程序用 Python 替代, 做法同 ``tests/cloud115/fake_mihomo.py``."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from amane.net.mihomo_exits import mihomo_exits
from amane.net.mihomo_line import LineError, WireGuardNode
from tests.net.surfshark_fakes import fake_key

pytestmark = pytest.mark.asyncio

_PROBE = "https://probe.example/"
_PRIVATE_KEY = fake_key("PRIVATE")
_MAIN = """
import json, select, socket, sys
from pathlib import Path

config = json.loads(sys.stdin.read())
(Path(__file__).parent / "config.json").write_text(json.dumps(config))
if any(p["server"] == "192.0.2.3" for p in config["proxies"]):
    print("fatal: bad key", config["proxies"][0]["private-key"], flush=True)
    raise SystemExit(1)
listeners = [socket.create_server((i["listen"], i["port"])) for i in config["listeners"]]
while True:
    for ready in select.select(listeners, [], [])[0]:
        ready.accept()[0].close()
"""


@pytest.fixture
def home(tmp_path: Path) -> Path:
    folder = tmp_path / "exits"
    folder.mkdir()
    (folder / "__main__.py").write_text(_MAIN, encoding="utf-8")
    return folder


def _nodes(*names: str) -> dict[str, WireGuardNode]:
    return {
        name: WireGuardNode("10.0.0.2", _PRIVATE_KEY, fake_key(name), f"{name}.example.com", 51820) for name in names
    }


async def _resolve(host: str) -> list[str]:
    if host.startswith("nodns"):
        raise LineError("查不到节点的地址: 域名不存在或没有 IPv4 地址")
    return ["192.0.2.3" if host.startswith("broken") else "192.0.2.1"]


async def test_each_node_gets_its_own_port_and_bad_ones_are_reported(home: Path) -> None:
    async def probe(url: str, _site: str, _timeout: float) -> str | None:
        config = json.loads((home / "config.json").read_text())
        name = next(i["proxy"] for i in config["listeners"] if url.endswith(f":{i['port']}"))
        return "Timeout" if name == "deaf" else None

    nodes = _nodes("one", "deaf", "nodns", "two")
    async with mihomo_exits(
        Path(sys.executable), home, nodes, _PROBE, timeout=1, resolve=_resolve, probe=probe
    ) as exits:
        assert exits.alive
        assert set(exits.urls) == {"one", "two"}
        assert len(set(exits.urls.values())) == 2
        assert exits.failed.keys() == {"deaf", "nodns"}
        assert exits.failed["deaf"] == "Timeout"
        config = json.loads((home / "config.json").read_text())
        assert [p["public-key"] for p in config["proxies"]] == [fake_key(n) for n in ("one", "deaf", "two")]
        assert {i["listen"] for i in config["listeners"]} == {"127.0.0.1"}
        assert config["rules"] == ["MATCH,REJECT"]
        assert all(p["remote-dns-resolve"] for p in config["proxies"])
    assert not exits.alive
    assert not (home / "mihomo.pid").exists()


async def test_nothing_starts_when_no_node_has_an_address(home: Path) -> None:
    async with mihomo_exits(Path(sys.executable), home, _nodes("nodns"), _PROBE, resolve=_resolve) as exits:
        assert (exits.alive, exits.urls, set(exits.failed)) == (False, {}, {"nodns"})
    assert not (home / "config.json").exists()


async def test_program_that_quits_is_explained_without_the_key(home: Path) -> None:
    async with mihomo_exits(Path(sys.executable), home, _nodes("broken"), _PROBE, timeout=5, resolve=_resolve) as exits:
        assert exits.urls == {}
        assert "已退出" in exits.failed["broken"]
        assert _PRIVATE_KEY not in exits.failed["broken"]


@pytest.mark.parametrize(
    ("program", "site", "error", "says"),
    [
        pytest.param("/nowhere/mihomo", _PROBE, LineError, "找不到 mihomo", id="程序不在"),
        pytest.param(sys.executable, "http://probe.example/", ValueError, "https", id="探测网址不加密"),
    ],
)
async def test_settings_that_cannot_work(
    home: Path, program: str, site: str, error: type[Exception], says: str
) -> None:
    with pytest.raises(error, match=says):
        async with mihomo_exits(Path(program), home, _nodes("a"), site, resolve=_resolve):
            pass
