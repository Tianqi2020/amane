"""(fork) 出站地址判定的 TCP DNS 查询."""

from __future__ import annotations

import socket
from collections.abc import Iterator

import dns.asyncresolver
import dns.rdatatype
import dns.resolver
import dns.rrset
import pytest

from amane.net import tcp_dns
from amane.net.egress import EgressPolicy, resolve_addresses
from amane.net.errors import EgressRejected
from amane.net.tcp_dns import TCP_DNS_TIMEOUT, _queryable, _state, _TcpDns, resolve_tcp

_HOST = "pics.site.example"

type _Outcome = list[str] | type[Exception] | Exception
"""一种记录类型的查询结果: 地址列表, 或要抛出的异常 (类或实例)."""


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    _state.cache_clear()
    yield
    _state.cache_clear()


class _FakeResolver:
    """按记录类型给出预设结果, 并记下每次查询的参数."""

    def __init__(self, outcomes: dict[str, _Outcome]) -> None:
        self.outcomes = outcomes
        self.calls: list[tuple[str, str, bool, bool]] = []

    async def resolve(
        self, qname: str, rdtype: dns.rdatatype.RdataType, *, tcp: bool, search: bool, raise_on_no_answer: bool
    ) -> dns.rrset.RRset:
        name = dns.rdatatype.to_text(rdtype)
        self.calls.append((qname, name, tcp, search))
        assert raise_on_no_answer is False
        outcome = self.outcomes[name]
        if isinstance(outcome, list):
            return dns.rrset.from_text_list(f"{qname}.", 60, "IN", name, outcome)
        raise outcome


def _install(monkeypatch: pytest.MonkeyPatch, outcomes: dict[str, _Outcome]) -> tuple[_FakeResolver, _TcpDns]:
    fake = _FakeResolver(outcomes)
    resolver = dns.asyncresolver.Resolver(configure=False)
    monkeypatch.setattr(resolver, "resolve", fake.resolve)
    state = _TcpDns(resolver)
    monkeypatch.setattr(tcp_dns, "_state", lambda: state)
    return fake, state


class TestQueryable:
    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("pics.dmm.co.jp", True),
            ("pics.dmm.co.jp.", True),
            # 只在 hosts 文件或本地搜索域里的名字: 交给系统解析器.
            ("localhost", False),
            ("localhost.", False),
            ("nas", False),
            # IP 字面量不需要查.
            ("127.0.0.1", False),
            ("203.0.113.7", False),
            ("2001:db8::1", False),
            ("::1", False),
            ("", False),
        ],
    )
    def test_table(self, host: str, expected: bool):
        assert _queryable(host) is expected


class TestState:
    @pytest.mark.parametrize("nameservers", [["192.0.2.53"], []])
    def test_requires_nameservers(self, monkeypatch: pytest.MonkeyPatch, nameservers: list[str]):
        real = dns.asyncresolver.Resolver

        def _build() -> dns.asyncresolver.Resolver:
            resolver = real(configure=False)
            resolver.nameservers = nameservers
            return resolver

        monkeypatch.setattr(dns.asyncresolver, "Resolver", _build)

        state = _state()

        if not nameservers:
            assert state is None
            return
        assert state is not None
        assert state.resolver.lifetime == TCP_DNS_TIMEOUT
        assert state.paused_until == 0.0

    @pytest.mark.parametrize("error", [dns.resolver.NoResolverConfiguration("no resolv.conf"), OSError("unreadable")])
    def test_unreadable_configuration(self, monkeypatch: pytest.MonkeyPatch, error: Exception):
        def _build() -> dns.asyncresolver.Resolver:
            raise error

        monkeypatch.setattr(dns.asyncresolver, "Resolver", _build)

        assert _state() is None

    @pytest.mark.asyncio
    async def test_no_state_returns_none(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(tcp_dns, "_state", lambda: None)

        assert await resolve_tcp(_HOST) is None


class TestResolveTcp:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("outcomes", "expected"),
        [
            ({"A": ["203.0.113.7"], "AAAA": ["2001:db8::7"]}, {"203.0.113.7", "2001:db8::7"}),
            ({"A": ["203.0.113.7", "203.0.113.8"], "AAAA": dns.resolver.NoAnswer}, {"203.0.113.7", "203.0.113.8"}),
            ({"A": dns.resolver.NXDOMAIN, "AAAA": ["2001:db8::7"]}, {"2001:db8::7"}),
            # 查无结果或服务器不答: 交回系统解析器.
            ({"A": dns.resolver.NXDOMAIN, "AAAA": dns.resolver.NXDOMAIN}, None),
            ({"A": dns.resolver.NoNameservers, "AAAA": dns.resolver.NoNameservers}, None),
            ({"A": OSError("connection refused"), "AAAA": OSError("connection refused")}, None),
        ],
    )
    async def test_answers(
        self, monkeypatch: pytest.MonkeyPatch, outcomes: dict[str, _Outcome], expected: set[str] | None
    ):
        fake, state = _install(monkeypatch, outcomes)

        assert await resolve_tcp(_HOST) == expected
        assert sorted(fake.calls) == [(_HOST, "A", True, False), (_HOST, "AAAA", True, False)]
        assert state.paused_until == 0.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("host", ["localhost", "127.0.0.1", ""])
    async def test_unqueryable_host_sends_nothing(self, monkeypatch: pytest.MonkeyPatch, host: str):
        fake, _ = _install(monkeypatch, {"A": ["203.0.113.7"], "AAAA": ["2001:db8::7"]})

        assert await resolve_tcp(host) is None
        assert fake.calls == []

    @pytest.mark.asyncio
    async def test_timeout_pauses_queries(self, monkeypatch: pytest.MonkeyPatch):
        """TCP 被丢包时每次都要等满时限: 超时一次就暂停, 暂停期内不再发查询."""
        clock = [1000.0]
        monkeypatch.setattr(tcp_dns.time, "monotonic", lambda: clock[0])
        fake, state = _install(
            monkeypatch,
            {"A": dns.resolver.LifetimeTimeout(timeout=TCP_DNS_TIMEOUT, errors=[]), "AAAA": dns.resolver.NoAnswer},
        )

        assert await resolve_tcp(_HOST) is None
        assert state.paused_until == 1000.0 + tcp_dns.TCP_DNS_PAUSE
        sent = len(fake.calls)

        clock[0] += tcp_dns.TCP_DNS_PAUSE - 1
        assert await resolve_tcp(_HOST) is None
        assert len(fake.calls) == sent

        clock[0] += 1
        fake.outcomes["A"] = ["203.0.113.7"]
        assert await resolve_tcp(_HOST) == {"203.0.113.7"}
        assert len(fake.calls) == sent + 2


class TestResolveAddresses:
    _REWRITTEN = "127.214.7.40"
    """UDP 应答被改写成的地址."""

    @pytest.fixture
    def udp_rewritten(self, monkeypatch: pytest.MonkeyPatch) -> list[str]:
        calls: list[str] = []

        def _getaddrinfo(host: str, port: int, *, type: int) -> list[tuple[object, ...]]:
            calls.append(host)
            return [(socket.AF_INET, type, 6, "", (self._REWRITTEN, port))]

        monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
        return calls

    @pytest.mark.asyncio
    async def test_tcp_answer_wins(self, monkeypatch: pytest.MonkeyPatch, udp_rewritten: list[str]):
        _install(monkeypatch, {"A": ["203.0.113.7"], "AAAA": dns.resolver.NoAnswer})

        assert await resolve_addresses(_HOST, 443) == {"203.0.113.7"}
        assert udp_rewritten == []
        await EgressPolicy().ensure_allowed(f"https://{_HOST}/a.jpg")

    @pytest.mark.asyncio
    async def test_falls_back_to_system_resolver(self, monkeypatch: pytest.MonkeyPatch, udp_rewritten: list[str]):
        _install(monkeypatch, {"A": dns.resolver.NoNameservers, "AAAA": dns.resolver.NoNameservers})

        assert await resolve_addresses(_HOST, 443) == {self._REWRITTEN}
        assert udp_rewritten == [_HOST]
        with pytest.raises(EgressRejected, match="地址指向内网"):
            await EgressPolicy().ensure_allowed(f"https://{_HOST}/a.jpg")
