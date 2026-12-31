"""(fork, Q501) 访问地址的主机名白名单, 防别的网页把自己的域名解析到本机后调接口 (DNS 重绑定).

重绑定靠域名, 所以 IP 地址一律放行 (能不能访问另由 ``api/client_access.py`` 按来源网段决定); 另外放行
``localhost``、本机电脑名、设置 ``access.allowed_hosts``、环境变量 ``AMANE_ALLOWED_HOSTS``、
``AMANE_TRUSTED_ORIGINS`` / ``AMANE_CORS_ORIGINS`` 里的主机名. 没带 ``Host`` 的不是浏览器, 放行.
"""

import socket
from functools import lru_cache
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..config.access import client_address

if TYPE_CHECKING:
    from ..config import ConfigManager


@lru_cache(maxsize=1)
def _machine_names() -> frozenset[str]:
    name = socket.gethostname().strip().lower()
    short = name.split(".", 1)[0]
    return frozenset(n for n in (name, short, f"{short}.local", f"{short}.lan", f"{short}.home.arpa") if n)


def host_name(header: str) -> str | None:
    """``Host`` 请求头里的主机名 (小写, 去端口与方括号); 读不出返回 None."""
    try:
        return urlsplit(f"//{header.strip()}").hostname
    except ValueError:
        return None


def host_allowed(header: str | None, config: ConfigManager) -> bool:
    if header is None:
        return True
    host = host_name(header)
    if host is None:
        return False
    host = host.rstrip(".")
    if host == "localhost" or host.endswith(".localhost") or client_address(host) is not None:
        return True
    if host in _machine_names() or host in config.hot.access.allowed_hosts or host in config.cold.allowed_hosts:
        return True
    origins = (*config.cold.trusted_origins, *config.cold.cors_origins)
    return any(urlsplit(origin).hostname == host for origin in origins)
