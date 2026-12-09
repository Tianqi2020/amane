"""站点 Cookie 导入: 三种文本格式的解析、域名过滤、有效期判断. 全部用自造假值."""

from __future__ import annotations

import json

import pytest

from amane.net.cookie_import import (
    CookieImportError,
    CookieSkipReason,
    CookieStatus,
    cookie_status,
    domain_matches,
    import_cookies,
    live_cookies,
    site_hosts,
)

HOSTS = site_hosts(["https://www.javlibrary.com"])
NOW = 1_700_000_000.0
DAY = 86400


def _by_name(text: str, hosts: frozenset[str] = HOSTS) -> dict[str, tuple[str, float | None]]:
    return {c.name: (c.value, c.expires) for c in import_cookies(text, hosts).cookies}


def test_json_object_with_cookies_array() -> None:
    text = json.dumps(
        {
            "url": "https://www.javlibrary.com",
            "cookies": [
                {
                    "domain": ".javlibrary.com",
                    "expirationDate": 1819696910,
                    "name": "dm",
                    "value": "x",
                    "session": False,
                },
                {"domain": "www.javlibrary.com", "expirationDate": 1798581291.42, "name": "session", "value": "y"},
                {"domain": ".javlibrary.com", "name": "tmp", "value": "z", "session": True, "expirationDate": 5},
            ],
        }
    )
    assert _by_name(text) == {"dm": ("x", 1819696910.0), "session": ("y", 1798581291.42), "tmp": ("z", None)}


@pytest.mark.parametrize("key", ["expires", "expiry", "expirationDate"])
def test_json_top_level_array_and_expiry_aliases(key: str) -> None:
    text = json.dumps([{"domain": "javlibrary.com", "name": "a", "value": "1", key: 1819696910}])
    assert _by_name(text) == {"a": ("1", 1819696910.0)}


def test_json_millisecond_and_nonpositive_expiry() -> None:
    text = json.dumps(
        [
            {"domain": ".javlibrary.com", "name": "ms", "value": "1", "expires": 1819696910000},
            {"domain": ".javlibrary.com", "name": "neg", "value": "1", "expires": -1},
        ]
    )
    assert _by_name(text) == {"ms": ("1", 1819696910.0), "neg": ("1", None)}


def test_netscape_with_httponly_and_comments() -> None:
    text = (
        "# Netscape HTTP Cookie File\n"
        ".javlibrary.com\tTRUE\t/\tFALSE\t1819696910\tdm\tx\n"
        "#HttpOnly_www.javlibrary.com\tFALSE\t/\tTRUE\t0\tsession\ty\n"
        "\n"
    )
    assert _by_name(text) == {"dm": ("x", 1819696910.0), "session": ("y", None)}


@pytest.mark.parametrize("prefix", ["", "Cookie: ", "cookie:"])
def test_header_string(prefix: str) -> None:
    got = import_cookies(f"{prefix}a=1; b=two=2;  c=", HOSTS)
    assert {c.name: c.value for c in got.cookies} == {"a": "1", "b": "two=2", "c": ""}
    assert all(c.domain is None and c.session for c in got.cookies)


def test_domain_filter_reports_skipped_domains() -> None:
    text = json.dumps(
        [
            {"domain": ".javlibrary.com", "name": "keep", "value": "1"},
            {"domain": "www.javlibrary.com", "name": "keep2", "value": "1"},
            {"domain": ".google.com", "name": "NID", "value": "secret"},
            {"domain": "cn.javlibrary.com", "name": "sub", "value": "1"},
        ]
    )
    result = import_cookies(text, HOSTS)
    assert [c.name for c in result.cookies] == ["keep", "keep2"]
    assert {(s.name, s.domain, s.reason) for s in result.skipped} == {
        ("NID", ".google.com", CookieSkipReason.DOMAIN_MISMATCH),
        ("sub", "cn.javlibrary.com", CookieSkipReason.DOMAIN_MISMATCH),
    }
    assert "secret" not in repr(result.skipped)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("", "empty"),
        ("   \n", "empty"),
        ("{not json", "bad_json"),
        ('{"cookies": "nope"}', "unknown_format"),
        ("hello world", "unknown_format"),
        ('[{"domain": ".other.com", "name": "a", "value": "SECRETVALUE"}]', "no_match"),
        ("[]", "no_cookie"),
    ],
)
def test_errors_are_explicit_and_leak_no_value(text: str, code: str) -> None:
    with pytest.raises(CookieImportError) as info:
        import_cookies(text, HOSTS)
    assert info.value.code == code
    assert "SECRETVALUE" not in str(info.value)


def test_no_match_error_names_the_domains() -> None:
    with pytest.raises(CookieImportError, match=r"other.com"):
        import_cookies('[{"domain": ".other.com", "name": "a", "value": "v"}]', HOSTS)


def test_status_and_live_cookies() -> None:
    assert cookie_status(None, NOW) is CookieStatus.SESSION
    assert cookie_status(NOW - 1, NOW) is CookieStatus.EXPIRED
    assert cookie_status(NOW + 3 * DAY, NOW) is CookieStatus.EXPIRING_SOON
    assert cookie_status(NOW + 8 * DAY, NOW) is CookieStatus.VALID
    cookie = {"old": "1", "new": "2", "manual": "3"}
    assert live_cookies(cookie, {"old": NOW - 5, "new": NOW + 99 * DAY}, NOW) == {"new": "2", "manual": "3"}


@pytest.mark.parametrize(
    ("domain", "hosts", "ok"),
    [
        # 公共后缀与比注册域更短的 domain 一律不收 (Cookie 导出里偶见 .com 这类噪声).
        (".com", ["www.javlibrary.com"], False),
        ("com", ["www.javlibrary.com"], False),
        ("jp", ["www.dmm.co.jp"], False),
        (".jp", ["www.dmm.co.jp"], False),
        (".co.jp", ["www.dmm.co.jp"], False),
        ("co.jp", ["www.dmm.co.jp"], False),
        # 注册域本身、其子域、站点主机本身都收.
        (".dmm.co.jp", ["www.dmm.co.jp"], True),
        ("dmm.co.jp", ["www.dmm.co.jp"], True),
        ("www.dmm.co.jp", ["www.dmm.co.jp"], True),
        (".javlibrary.com", ["www.javlibrary.com"], True),
        ("www.javlibrary.com", ["javlibrary.com"], False),  # 子域的 cookie 不属于父域主机
        ("localhost", ["localhost"], True),
        ("", ["www.javlibrary.com"], False),
        (None, ["www.javlibrary.com"], True),
    ],
)
def test_domain_matches_rejects_public_suffixes(domain: str | None, hosts: list[str], ok: bool) -> None:
    assert domain_matches(domain, hosts) is ok


def test_public_suffix_cookie_is_skipped_not_imported() -> None:
    text = json.dumps(
        [
            {"domain": ".com", "name": "noise", "value": "1"},
            {"domain": ".javlibrary.com", "name": "dm", "value": "2"},
        ]
    )
    got = import_cookies(text, HOSTS)
    assert [c.name for c in got.cookies] == ["dm"]
    assert [(s.name, s.domain, s.reason) for s in got.skipped] == [("noise", ".com", CookieSkipReason.DOMAIN_MISMATCH)]
    with pytest.raises(CookieImportError) as exc:
        import_cookies(json.dumps([{"domain": ".com", "name": "noise", "value": "1"}]), HOSTS)
    assert exc.value.code == "no_match"


def test_same_name_in_parent_and_subdomain_reports_overridden_copy() -> None:
    """父域与子域各一份同名 cookie: 更具体的子域那份生效, 被覆盖的那份列入 skipped (与文件里的先后无关)."""
    for order in (("parent", "sub"), ("sub", "parent")):
        items = {
            "parent": {"domain": ".javlibrary.com", "name": "dm", "value": "P"},
            "sub": {"domain": "www.javlibrary.com", "name": "dm", "value": "S"},
        }
        got = import_cookies(json.dumps([items[k] for k in order]), HOSTS)
        assert [(c.name, c.value, c.domain) for c in got.cookies] == [("dm", "S", "www.javlibrary.com")]
        assert [(s.name, s.domain, s.reason) for s in got.skipped] == [
            ("dm", ".javlibrary.com", CookieSkipReason.OVERRIDDEN)
        ]
        assert "P" not in repr(got.skipped)  # 跳过项不带值

    # 同域重名: 后出现的覆盖先出现的.
    same = json.dumps([{"domain": ".javlibrary.com", "name": "a", "value": "1"}] * 2)
    got = import_cookies(same, HOSTS)
    assert len(got.cookies) == 1 and [s.reason for s in got.skipped] == [CookieSkipReason.OVERRIDDEN]
