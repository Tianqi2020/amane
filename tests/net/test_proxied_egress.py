"""(fork) 经代理的站点域名判定: 哪些代理由代理解析主机名、站点域怎么登记、主机是否属于站点域."""

import pytest

from amane.net.proxied_egress import in_site_domains, resolves_remotely, site_domains


@pytest.mark.parametrize(
    ("proxy", "expected"),
    [
        ("http://127.0.0.1:8080", True),
        ("https://proxy.example:443", True),
        ("HTTP://127.0.0.1:8080", True),
        ("socks5h://127.0.0.1:1080", True),
        ("socks4a://127.0.0.1:1080", True),
        # curl 在本机解析后把地址交给代理: 本机应答就是连接目标
        ("socks5://127.0.0.1:1080", False),
        ("socks4://127.0.0.1:1080", False),
        (None, False),
        ("", False),
        ("127.0.0.1:8080", False),
        ("http://[::1", False),
    ],
)
def test_resolves_remotely(proxy: str | None, expected: bool) -> None:
    assert resolves_remotely(proxy) is expected


def test_site_domains_normalized() -> None:
    domains = site_domains(
        {
            "dmm": ["https://www.dmm.co.jp/digital/", "https://video.dmm.co.jp"],
            "javdb": ["https://javdb.com"],
            # IP 字面量、单段主机名、解析不了的地址不登记
            "local": ["http://127.0.0.1:8000", "http://localhost:5000", "http://[::1]/x", "http://[::1"],
        },
        {"javdb": ["jdbstatic.com", ".CDN.Example."], "bad": ["10.0.0.5", "intranet"]},
    )
    assert domains == frozenset({"dmm.co.jp", "video.dmm.co.jp", "javdb.com", "jdbstatic.com", "cdn.example"})


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("dmm.co.jp", True),
        ("pics.dmm.co.jp", True),
        ("AWSIMGSRC.DMM.CO.JP.", True),
        ("c0.jdbstatic.com", True),
        # 后缀相似的冒名域、把站点域放在前面的别家域名、公共后缀本身
        ("evildmm.co.jp", False),
        ("dmm.co.jp.evil.example", False),
        ("co.jp", False),
        ("127.0.0.1", False),
        ("::1", False),
        ("", False),
        (None, False),
    ],
)
def test_in_site_domains(host: str | None, expected: bool) -> None:
    assert in_site_domains(host, frozenset({"dmm.co.jp", "jdbstatic.com"})) is expected


def test_no_domains_matches_nothing() -> None:
    assert in_site_domains("pics.dmm.co.jp", frozenset()) is False
