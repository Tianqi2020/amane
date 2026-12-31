"""(fork) 设置里写到的局域网服务主机名 (不是 IP 的那种, 如 ``nasbox`` / ``nas.local``), 供助理遮蔽用.

``ConfigManager`` 换入配置时登记, 与 ``secret_scrub.register_secrets`` 同一做法: 只读收集.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

__all__ = ["lan_hosts", "register_lan_hosts"]

_LAN_SUFFIXES = (".local", ".lan", ".home.arpa", ".internal")
_hosts: frozenset[str] = frozenset()


def _collect(value: Any, found: set[str]) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _collect(item, found)
    elif isinstance(value, list):
        for item in value:
            _collect(item, found)
    elif isinstance(value, str) and "://" in value:
        try:
            host = urlsplit(value).hostname or ""
        except ValueError:
            return
        if host and host != "localhost" and ("." not in host or host.endswith(_LAN_SUFFIXES)):
            found.add(host)


def register_lan_hosts(dump: dict[str, Any]) -> None:
    global _hosts
    found: set[str] = set()
    _collect(dump, found)
    _hosts = frozenset(found)


def lan_hosts() -> frozenset[str]:
    return _hosts
