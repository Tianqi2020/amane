"""(fork) 核对脚本: 一把 Surfshark 密钥能同时连接几个节点, 以及目标网站是否拦截这些节点.

在装有 mihomo 的电脑上手动运行, 不接入程序. 输出只有节点短名、是否接通、国家与用时, 不含密钥、节点地址与公网 IP.

    uv run python scripts/surfshark_exits_check.py ladder --program <mihomo> --key-file <节点.conf> --home <临时文件夹> --skip us-nyc
    uv run python scripts/surfshark_exits_check.py sites  --program <mihomo> --key-file <节点.conf> --home <临时文件夹> --skip us-nyc
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from amane.net.mihomo_exits import ExitNode, mihomo_exits, read_identity
from amane.net.mihomo_line import parse_wireguard
from amane.net.surfshark import (
    WIREGUARD_PORT,
    SurfsharkNode,
    choose_nodes,
    download_server_list,
    parse_server_list,
    read_cache,
    write_cache,
)

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
"""返回访问者的公网 IP 与国家, 用于核对各节点的出口互不相同."""
SITES: dict[str, tuple[float, tuple[str, ...]]] = {
    "av_league": (
        20.0,
        (
            "https://www.av-league.com/actress/309.html",
            "https://www.av-league.com/search/search.php?k=%E8%91%B5%E3%81%A4%E3%81%8B%E3%81%95",
            "https://www.av-league.com/actress/8301.html",
        ),
    ),
    "archive": (
        4.0,
        (
            "https://archive.org/wayback/available?url=example.com",
            "https://web.archive.org/web/20200101000000id_/http://example.com/",
            "https://archive.org/wayback/available?url=example.org",
        ),
    ),
}
"""网站 -> (相邻两次请求的间隔秒数, 每个节点要访问的地址). 间隔取程序现行的单 IP 节奏, 各节点依次进行, 不并发."""


@dataclass(slots=True)
class Seen:
    node: str
    ok: bool
    country: str = ""
    ms: int = 0
    problem: str = ""


def _say(event: str, **fields: object) -> None:
    line = {"at": time.strftime("%H:%M:%S"), "event": event, **fields}
    print(json.dumps(line, ensure_ascii=False), flush=True)  # noqa: T201


def _exit(node: SurfsharkNode) -> ExitNode:
    return ExitNode(node.code, node.host, node.public_key, WIREGUARD_PORT)


async def _nodes(home: Path) -> list[SurfsharkNode]:
    cache = home / "servers.json"
    cached = await asyncio.to_thread(read_cache, cache)
    if cached is not None:
        return cached.nodes
    content = await download_server_list()
    nodes = parse_server_list(content)
    await asyncio.to_thread(write_cache, cache, content)
    return nodes


async def _trace(name: str, url: str) -> tuple[Seen, str]:
    """(结果, 公网 IP); IP 只用于比较是否重复, 不输出."""
    began = time.monotonic()
    try:
        async with AsyncSession(proxy=url) as http:
            reply = await http.get(TRACE_URL, timeout=15)
    except RequestException as exc:
        return Seen(name, False, problem=type(exc).__name__), ""
    fields: dict[str, str] = {}
    for line in reply.text.splitlines():
        key, _, value = line.partition("=")
        fields[key] = value
    ms = round((time.monotonic() - began) * 1000)
    return Seen(name, bool(fields.get("ip")), fields.get("loc", ""), ms), fields.get("ip", "")


async def _round(label: str, urls: dict[str, str]) -> set[str]:
    """每个已接通的节点访问一次; 返回这次没通的节点."""
    results = await asyncio.gather(*(_trace(name, url) for name, url in urls.items()))
    addresses = [ip for _, ip in results if ip]
    _say(
        label,
        ok=sum(seen.ok for seen, _ in results),
        of=len(results),
        distinct_ips=len(set(addresses)),
        nodes=[asdict(seen) for seen, _ in results],
    )
    return {seen.node for seen, _ in results if not seen.ok}


async def _level(args: argparse.Namespace, nodes: Sequence[SurfsharkNode], stagger: float) -> set[str]:
    """同时连接 ``nodes``, 间隔 ``args.hold`` 秒各访问一次; 返回两次里任一次不通的节点."""
    async with mihomo_exits(
        args.program, args.identity, args.home / "run", [_exit(n) for n in nodes], TRACE_URL, stagger=stagger
    ) as exits:
        _say("started", asked=len(nodes), stagger=stagger, ready=len(exits.urls), failed=exits.failed)
        bad = set(exits.failed)
        bad |= await _round("first", exits.urls)
        await asyncio.sleep(args.hold)
        bad |= await _round("after_hold", exits.urls)
        _say("process", alive=exits.alive)
    return bad


async def _alone(args: argparse.Namespace, node: SurfsharkNode) -> bool:
    async with mihomo_exits(args.program, args.identity, args.home / "run", [_exit(node)], TRACE_URL) as exits:
        _say("alone", node=node.code, ok=bool(exits.urls), failed=exits.failed)
        return bool(exits.urls)


async def ladder(args: argparse.Namespace) -> None:
    listed = await _nodes(args.home)
    _say("list", nodes=len(listed), virtual=sum(n.virtual for n in listed))
    broken: set[str] = set()
    for size in args.levels:
        faulty: set[str] = {""}
        while faulty:  # 单独也不通的节点换成别的, 使这一档确实连接了 size 个
            chosen = choose_nodes(listed, size, skip={*args.skip, *broken})
            bad = await _level(args, chosen, 0.0)
            faulty = {n.code for n in chosen if n.code in bad and not await _alone(args, n)}
            broken |= faulty
            if len(broken) > args.max_faulty:
                _say("too_many_faulty", size=size, faulty=sorted(broken))
                return
        if bad:
            _say("retry_staggered", size=size, nodes=sorted(bad))
            again = await _level(args, chosen, 2.0)
            if again:
                _say("limit", size=size, still_bad=sorted(again))
                return
        _say("level_ok", size=size, staggered=bool(bad))
    _say("no_limit_found", up_to=max(args.levels), faulty=sorted(broken))


async def sites(args: argparse.Namespace) -> None:
    chosen = choose_nodes(await _nodes(args.home), args.count, skip=args.skip)
    async with mihomo_exits(
        args.program, args.identity, args.home / "run", [_exit(n) for n in chosen], TRACE_URL
    ) as exits:
        _say("started", ready=sorted(exits.urls), failed=exits.failed)
        for site, (gap, pages) in SITES.items():
            stopped = False
            for name, url in exits.urls.items():
                for page in pages:
                    if stopped:
                        break
                    stopped = await _visit(site, name, url, page)
                    await asyncio.sleep(gap)
            _say("site_done", site=site, stopped_early=stopped)


async def _visit(site: str, node: str, proxy: str, page: str) -> bool:
    """访问一页; 返回是否应停止访问该网站 (429 表示请求过密, 不再用别的节点尝试)."""
    try:
        async with AsyncSession(proxy=proxy, impersonate="chrome") as http:
            reply = await http.get(page, timeout=30)
    except RequestException as exc:
        _say("visit", site=site, node=node, problem=type(exc).__name__)
        return False
    _say(
        "visit",
        site=site,
        node=node,
        status=reply.status_code,
        challenge=reply.headers.get("cf-mitigated") or "",
        retry_after=reply.headers.get("retry-after") or "",
        size=len(reply.content),
    )
    return reply.status_code == 429


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("ladder", "sites"))
    parser.add_argument("--program", type=Path, required=True)
    parser.add_argument(
        "--key-file", required=True, help="任一节点的 WireGuard 配置文件; - 表示从标准输入读取, 密钥不写入磁盘"
    )
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--skip", nargs="*", default=[], help="正被别的程序使用的节点短名")
    parser.add_argument("--levels", nargs="*", type=int, default=[1, 2, 4, 8, 12, 16])
    parser.add_argument(
        "--hold", type=float, default=200.0, help="两次访问的间隔秒数; WireGuard 每 2 分钟换一次会话密钥, 须长于它"
    )
    parser.add_argument("--max-faulty", type=int, default=8, help="单独也不通的节点超过这个数就停止")
    parser.add_argument("--count", type=int, default=4)
    args = parser.parse_args()
    args.identity = parse_wireguard(sys.stdin.read()) if args.key_file == "-" else read_identity(Path(args.key_file))
    asyncio.run(ladder(args) if args.mode == "ladder" else sites(args))


if __name__ == "__main__":
    main()
