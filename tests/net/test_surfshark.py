"""(fork) Surfshark 服务器列表: 解析、缓存、挑选节点."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from amane.net.proxy_pool import ExitHealth
from amane.net.surfshark import (
    NodeCatalog,
    ServerListError,
    SurfsharkNode,
    choose_nodes,
    node_catalog,
    parse_server_list,
    read_cache,
    write_cache,
)


def _row(code: str, country_code: str, load: float = 10, **extra: object) -> dict[str, object]:
    return {
        "connectionName": f"{code}.prod.example.com",
        "pubKey": f"KEY-{code}",
        "country": country_code,
        "countryCode": country_code,
        "location": code,
        "load": load,
        "tags": [],
        **extra,
    }


_ROWS = [
    _row("us-bos", "US", 30),
    _row("us-nyc", "US", 10),
    _row("ca-tor", "CA", 20),
    _row("jp-tok", "JP", 1),
    _row("xx-vir", "XX", 2, tags=["virtual", "p2p"]),
    _row("de-fra", "DE", 40),
]


def _nodes() -> list[SurfsharkNode]:
    return parse_server_list(json.dumps(_ROWS))


def test_fields_of_a_node() -> None:
    node = _nodes()[4]
    assert (node.code, node.host, node.public_key, node.virtual) == (
        "xx-vir",
        "xx-vir.prod.example.com",
        "KEY-xx-vir",
        True,
    )


@pytest.mark.parametrize(
    ("content", "says"),
    [
        pytest.param("[]", "是空的", id="空列表"),
        pytest.param("<html>blocked</html>", "格式变了", id="不是 JSON"),
        pytest.param('{"data": []}', "格式变了", id="外层换成对象"),
        pytest.param(json.dumps([{**_ROWS[0], "pubKey": None}]), "pubKey", id="没有公钥"),
        pytest.param(json.dumps([{**_ROWS[0], "connectionName": "a b;c"}]), "connectionName", id="域名里有别的字符"),
    ],
)
def test_unexpected_list_is_named(content: str, says: str) -> None:
    with pytest.raises(ServerListError, match=says):
        parse_server_list(content)


@pytest.mark.parametrize(
    ("count", "options", "expected"),
    [
        pytest.param(3, {}, ["us-nyc", "ca-tor", "de-fra"], id="每个国家先取一个, 负载低的在前"),
        pytest.param(4, {}, ["us-nyc", "ca-tor", "de-fra", "us-bos"], id="国家取完再取同国家的城市"),
        pytest.param(9, {}, ["us-nyc", "ca-tor", "de-fra", "us-bos"], id="不够时有多少给多少"),
        pytest.param(2, {"skip": {"us-nyc"}}, ["ca-tor", "us-bos"], id="排除别处在用的节点"),
        pytest.param(2, {"prefer": ["de-fra", "gone"]}, ["de-fra", "us-nyc"], id="上次用的仍在就先用"),
        pytest.param(1, {"prefer": ["xx-vir"]}, ["xx-vir"], id="用户指定的虚拟位置可用"),
        pytest.param(2, {"prefer": ["us-bos"], "skip": {"us-bos"}}, ["us-nyc", "ca-tor"], id="指定的正被占用时不用"),
        pytest.param(0, {}, [], id="一个都不要"),
    ],
)
def test_choose_nodes(count: int, options: dict[str, list[str]], expected: list[str]) -> None:
    assert [n.code for n in choose_nodes(_nodes(), count, **options)] == expected


@pytest.mark.parametrize(
    ("faults", "prefer", "expected"),
    [
        pytest.param({"us-nyc": 1}, [], ["ca-tor", "us-bos", "de-fra", "us-nyc"], id="不好用过的排到后面"),
        pytest.param(
            {"us-nyc": 1, "ca-tor": 3, "de-fra": 2}, [], ["us-bos", "us-nyc", "de-fra", "ca-tor"], id="次数少的先选"
        ),
        pytest.param({"gone": 5}, [], ["us-nyc", "ca-tor", "de-fra", "us-bos"], id="已不在列表里的记录不影响"),
        pytest.param({"de-fra": 2}, ["de-fra"], ["de-fra", "us-nyc", "ca-tor", "us-bos"], id="用户指定的仍然先用"),
    ],
)
def test_nodes_with_fewer_recent_faults_come_first(
    faults: dict[str, int], prefer: list[str], expected: list[str]
) -> None:
    assert [n.code for n in choose_nodes(_nodes(), 4, prefer=prefer, faults=faults)] == expected


def test_cache_round_trip_and_damage(tmp_path: Path) -> None:
    path = tmp_path / "net" / "servers.json"
    assert read_cache(path) is None
    write_cache(path, json.dumps(_ROWS).encode())
    cached = read_cache(path)
    assert cached is not None
    assert len(cached.nodes) == len(_ROWS)
    assert abs((datetime.now(UTC) - cached.fetched_at).total_seconds()) < 60
    path.write_text("[{", encoding="utf-8")
    assert read_cache(path) is None


class _Replies:
    """依次给出的下载结果; 用完再下载就报错."""

    def __init__(self, *items: bytes | ServerListError) -> None:
        self.items = list(items)

    async def __call__(self) -> bytes:
        item = self.items.pop(0)
        if isinstance(item, ServerListError):
            raise item
        return item


def _list_of(code: str) -> bytes:
    return json.dumps([_row(code, "US")]).encode()


def _make_old(path: Path) -> None:
    old = path.stat().st_mtime - 2 * 86400
    os.utime(path, (old, old))


@pytest.mark.asyncio
class TestCatalog:
    async def test_cache_is_used_for_a_day_then_refreshed(self, tmp_path: Path) -> None:
        path = tmp_path / "nested" / "servers.json"
        catalog = NodeCatalog(path, _Replies(_list_of("us-bos"), _list_of("us-nyc")))
        both = await asyncio.gather(catalog.nodes(), catalog.nodes())  # 同时调用只下载一次
        assert [[n.code for n in nodes] for nodes in both] == [["us-bos"], ["us-bos"]]
        _make_old(path)
        assert [n.code for n in await catalog.nodes()] == ["us-nyc"]

    @pytest.mark.parametrize("reply", [b"<html>", b"[]", ServerListError("取不到")], ids=["格式变了", "空", "取不到"])
    async def test_old_list_is_kept_when_refresh_fails(self, tmp_path: Path, reply: bytes | ServerListError) -> None:
        path = tmp_path / "servers.json"
        catalog = NodeCatalog(path, _Replies(_list_of("us-bos"), reply, _list_of("us-nyc")))
        await catalog.nodes()
        _make_old(path)
        assert [n.code for n in await catalog.nodes()] == ["us-bos"]
        assert catalog.problem
        assert [n.code for n in await catalog.nodes()] == ["us-nyc"]
        assert catalog.problem is None

    async def test_nothing_to_fall_back_on(self, tmp_path: Path) -> None:
        catalog = NodeCatalog(tmp_path / "servers.json", _Replies(ServerListError("取不到列表")))
        with pytest.raises(ServerListError, match="取不到列表"):
            await catalog.nodes()

    @pytest.mark.parametrize("code", ["us-bos", " US-BOS "])
    async def test_find(self, tmp_path: Path, code: str) -> None:
        catalog = NodeCatalog(tmp_path / "servers.json", _Replies(_list_of("us-bos")))
        assert (await catalog.find(code)).host == "us-bos.prod.example.com"

    @pytest.mark.parametrize("code", ["us-nyc", "", "us"])
    async def test_find_unknown_node(self, tmp_path: Path, code: str) -> None:
        catalog = NodeCatalog(tmp_path / "servers.json", _Replies(_list_of("us-bos")))
        with pytest.raises(ServerListError, match="没有节点"):
            await catalog.find(code)

    async def test_one_catalog_per_process(self, tmp_path: Path) -> None:
        health = ExitHealth()
        assert node_catalog(health, tmp_path) is node_catalog(health, tmp_path)
