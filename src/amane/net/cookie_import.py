"""站点 Cookie 的导入解析与有效期判断.

纯函数, 不读配置也不发请求. 值属于凭据: 本模块的错误信息、跳过项与状态都不含 cookie 值.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

#: 到期前多少天起提示「即将过期」.
EXPIRING_SOON_DAYS = 7

#: 超过它的过期时间按毫秒处理 (1e11 秒是公元 5138 年).
_MILLISECOND_THRESHOLD = 1e11

_HTTP_ONLY_PREFIX = "#HttpOnly_"
_HEADER_PREFIX = re.compile(r"^\s*cookie\s*:\s*", re.IGNORECASE)


class CookieImportError(ValueError):
    """文本无法导入; ``code`` 供前端分支, ``str(exc)`` 是给用户看的原因 (不含 cookie 值)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class CookieSkipReason(StrEnum):
    DOMAIN_MISMATCH = "domain_mismatch"
    INVALID = "invalid"


class CookieStatus(StrEnum):
    VALID = "valid"
    EXPIRING_SOON = "expiring_soon"
    EXPIRED = "expired"
    SESSION = "session"


@dataclass(frozen=True, slots=True)
class ParsedCookie:
    name: str
    value: str
    domain: str | None
    expires: float | None
    """unix 秒; ``None`` 表示会话 cookie."""

    @property
    def session(self) -> bool:
        return self.expires is None


@dataclass(frozen=True, slots=True)
class SkippedCookie:
    name: str
    domain: str | None
    reason: CookieSkipReason


@dataclass(frozen=True, slots=True)
class ImportResult:
    cookies: list[ParsedCookie]
    skipped: list[SkippedCookie]


def site_hosts(urls: Iterable[str | None]) -> frozenset[str]:
    """站点入口地址 (profile 与 ``base_url``) 的主机名."""
    hosts: set[str] = set()
    for url in urls:
        host = urlparse(url).hostname if url else None
        if host:
            hosts.add(host.lower())
    return frozenset(hosts)


def domain_matches(domain: str | None, hosts: Iterable[str]) -> bool:
    """cookie 的 domain 与站点主机相同或是其父域; 无 domain 视为本站."""
    if domain is None:
        return True
    bare = domain.lower().lstrip(".")
    if not bare:
        return False
    return any(host == bare or host.endswith("." + bare) for host in hosts)


def import_cookies(text: str, hosts: Iterable[str]) -> ImportResult:
    """解析三种文本之一 (JSON / Netscape cookies.txt / ``name=value; ...``), 只留与站点相符的项.

    格式认不出或一项都没留下时抛 ``CookieImportError``.
    """
    hosts = tuple(hosts)
    stripped = text.strip().lstrip("﻿")
    if not stripped:
        raise CookieImportError("empty", "没有内容可导入")
    if stripped[0] in "{[":
        parsed = _parse_json(stripped)
    elif _looks_like_netscape(stripped):
        parsed = _parse_netscape(stripped)
    else:
        parsed = _parse_header(stripped)

    kept: dict[str, ParsedCookie] = {}
    skipped: list[SkippedCookie] = []
    for item in parsed:
        if isinstance(item, SkippedCookie):
            skipped.append(item)
        elif domain_matches(item.domain, hosts):
            kept[item.name] = item
        else:
            skipped.append(SkippedCookie(item.name, item.domain, CookieSkipReason.DOMAIN_MISMATCH))
    if not kept:
        domains = sorted({s.domain for s in skipped if s.reason is CookieSkipReason.DOMAIN_MISMATCH and s.domain})
        if domains:
            raise CookieImportError("no_match", "没有与本站域名相符的 Cookie, 文本里的域名: " + ", ".join(domains))
        raise CookieImportError("no_cookie", "没有认出任何 Cookie")
    return ImportResult(list(kept.values()), skipped)


def _normalize_expires(raw: object) -> float | None:
    """各种扩展的过期时间写法统一为 unix 秒; 会话 cookie 与无法理解的值为 ``None``."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = float(raw.strip())
        except ValueError:
            return None
    if not isinstance(raw, int | float):
        return None
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        return None
    return value / 1000 if value > _MILLISECOND_THRESHOLD else value


def _parse_json(text: str) -> list[ParsedCookie | SkippedCookie]:
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CookieImportError("bad_json", "JSON 格式不正确") from exc
    items: Any = data.get("cookies") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise CookieImportError("unknown_format", "JSON 里没有 Cookie 列表 (需要 cookies 数组或顶层数组)")
    out: list[ParsedCookie | SkippedCookie] = []
    for item in items:
        if not isinstance(item, dict):
            out.append(SkippedCookie("", None, CookieSkipReason.INVALID))
            continue
        name, value, domain = item.get("name"), item.get("value"), item.get("domain")
        domain_text = domain if isinstance(domain, str) and domain else None
        if not isinstance(name, str) or not name or not isinstance(value, str):
            out.append(SkippedCookie(name if isinstance(name, str) else "", domain_text, CookieSkipReason.INVALID))
            continue
        expires: float | None = None
        if item.get("session") is not True:
            for key in ("expirationDate", "expires", "expiry", "expiration"):
                if key in item:
                    expires = _normalize_expires(item[key])
                    break
        out.append(ParsedCookie(name, value, domain_text, expires))
    return out


def _looks_like_netscape(text: str) -> bool:
    return any(len(line.split("\t")) >= 6 for line in text.splitlines() if line.strip())


def _parse_netscape(text: str) -> list[ParsedCookie | SkippedCookie]:
    out: list[ParsedCookie | SkippedCookie] = []
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        if line.startswith(_HTTP_ONLY_PREFIX):
            line = line[len(_HTTP_ONLY_PREFIX) :]
        elif not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) < 6:
            out.append(SkippedCookie("", None, CookieSkipReason.INVALID))
            continue
        domain, name = fields[0].strip(), fields[5]
        value = fields[6] if len(fields) > 6 else ""
        if not name or not domain:
            out.append(SkippedCookie(name, domain or None, CookieSkipReason.INVALID))
            continue
        out.append(ParsedCookie(name, value, domain, _normalize_expires(fields[4])))
    return out


def _parse_header(text: str) -> list[ParsedCookie | SkippedCookie]:
    body = _HEADER_PREFIX.sub("", text.strip(), count=1)
    out: list[ParsedCookie | SkippedCookie] = []
    for part in re.split(r";|\r?\n", body):
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        name = name.strip()
        if not sep or not name or any(ch.isspace() for ch in name):
            out.append(SkippedCookie(name if sep else "", None, CookieSkipReason.INVALID))
            continue
        out.append(ParsedCookie(name, value.strip(), None, None))
    if not any(isinstance(item, ParsedCookie) for item in out):
        raise CookieImportError("unknown_format", "无法识别格式 (支持 JSON、cookies.txt、name=value; name2=value2)")
    return out


def is_expired(expires: float | None, now: float) -> bool:
    return expires is not None and expires <= now


def cookie_status(expires: float | None, now: float) -> CookieStatus:
    if expires is None:
        return CookieStatus.SESSION
    if expires <= now:
        return CookieStatus.EXPIRED
    if expires - now <= EXPIRING_SOON_DAYS * 86400:
        return CookieStatus.EXPIRING_SOON
    return CookieStatus.VALID


def expired_names(expires: Mapping[str, float], now: float) -> frozenset[str]:
    return frozenset(name for name, ts in expires.items() if ts <= now)


def live_cookies(cookie: Mapping[str, str], expires: Mapping[str, float], now: float) -> dict[str, str]:
    """去掉已过期的 cookie; 没有过期记录的 (会话 cookie、手工填写) 一律保留."""
    gone = expired_names(expires, now)
    return {name: value for name, value in cookie.items() if name not in gone}
