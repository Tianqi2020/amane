"""(fork) Surfshark 节点的测试替身: 假的服务器列表、不启动程序的 mihomo、可拨动的时钟."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path

from curl_cffi.requests.exceptions import RequestException

from amane.net.mihomo_exits import ExitNode, MihomoExits
from amane.net.mihomo_line import WireGuardNode

KEY_FILE = (
    "[Interface]\nPrivateKey = FAKE-KEY=\nAddress = 10.0.0.2/16\n\n"
    "[Peer]\nPublicKey = OWN\nEndpoint = own.example.com:51820\n"
)
CODES = ("aa-one", "bb-two", "cc-tri", "dd-for", "ee-fiv", "ff-six", "gg-sev", "hh-ate")


def server_list(codes: Sequence[str] = CODES) -> bytes:
    """负载按给出的顺序递增, 自动挑选的结果就是这个顺序."""
    return json.dumps(
        [
            {
                "connectionName": f"{code}.example.com",
                "pubKey": f"KEY-{code}",
                "country": code[:2],
                "countryCode": code[:2].upper(),
                "location": code[3:],
                "load": index,
                "tags": [],
            }
            for index, code in enumerate(codes)
        ]
    ).encode()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeMihomo:
    """代替 ``mihomo_exits``: 记下每次要连接的节点. ``dead``: 连接不上的; ``addresses``: 公网 IP, 默认各不相同."""

    def __init__(self, dead: Sequence[str] = (), addresses: dict[str, str] | None = None) -> None:
        self.dead = set(dead)
        self.addresses = addresses or {}
        self.opened: list[list[str]] = []
        self.programs: list[Path] = []
        self.keys: list[str] = []
        self.running = 0
        self.alive = True

    @staticmethod
    def url(code: str) -> str:
        return f"http://{code}.local.test:1"

    async def address(self, proxy: str, _url: str, _timeout: float) -> str:
        code = proxy.removeprefix("http://").partition(".")[0]
        if code in self.dead:
            raise RequestException("timeout")
        return self.addresses.get(code, code)

    @asynccontextmanager
    async def __call__(
        self,
        program: Path,
        identity: WireGuardNode,
        home: Path,
        nodes: Sequence[ExitNode],
        probe_url: str,
        *,
        stagger: float,
        probe: Callable[[str, str, float], Awaitable[str | None]],
    ) -> AsyncGenerator[MihomoExits]:
        self.opened.append([n.name for n in nodes])
        self.programs.append(program)
        self.keys.append(identity.private_key)
        problems = {n.name: await probe(self.url(n.name), probe_url, 1.0) for n in nodes}
        fake = self

        class Running(MihomoExits):
            @property
            def alive(self) -> bool:
                return fake.alive

        self.running += 1
        try:
            yield Running(
                None,
                {code: self.url(code) for code, problem in problems.items() if problem is None},
                {code: problem for code, problem in problems.items() if problem is not None},
            )
        finally:
            self.running -= 1
