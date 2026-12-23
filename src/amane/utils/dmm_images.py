"""(fork) DMM 图床地址的写法."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

__all__ = ["host_matches", "is_dmm_sample"]

_SAMPLE_RE = re.compile(r"(?<!jp)-\d+\.\w+$", re.IGNORECASE)


def host_matches(host: str, domain: str) -> bool:
    """主机等于该域名或是其子域 (点边界: ``notdmm.com`` 不算 ``dmm.com``)."""
    host = host.lower()
    return host == domain or host.endswith(f".{domain}")


def is_dmm_sample(url: str) -> bool:
    """DMM 的小样图 ``xxx-N.jpg`` (无 ``jp``, 长边约 120 像素); 真剧照是同一批里的 ``jp-N.jpg``."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    return (host_matches(host, "dmm.co.jp") or host_matches(host, "dmm.com")) and _SAMPLE_RE.search(
        parts.path.rsplit("/", 1)[-1]
    ) is not None
