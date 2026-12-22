"""stash-box 来源 (影片 / 演员) 共用的站点设置读取."""

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ...net.connectivity import ConnectivityOutcome, SkipReason
from ..http import HttpClient
from .client import StashBoxClient, user_agent

if TYPE_CHECKING:
    from ...config import SiteConfig


_IMAGE_DOMAINS = ("javstash.org", "stashdb.org")


def is_stashbox_image(url: str) -> bool:
    """(fork) 图在 stash-box 站上: 与查询共用每分钟 60 次的额度, 同一位演员已有图时不必再下."""
    host = (urlsplit(url).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in _IMAGE_DOMAINS)


def missing_credential(config: SiteConfig | None) -> str | None:
    """缺的设置项名 (``api_token`` / ``api_user``); 都已填写时为 None. 缺任一项都不发请求."""
    if config is None or not (config.api_token or "").strip():
        return "api_token"
    if not (config.api_user or "").strip():
        return "api_user"
    return None


def build_client(http: HttpClient, config: SiteConfig, *, endpoint: str, site: str) -> StashBoxClient:
    """调用前须已确认 ``missing_credential`` 为 None."""
    return StashBoxClient(
        http,
        endpoint=endpoint,
        api_key=(config.api_token or "").strip(),
        user=(config.api_user or "").strip(),
        site=site,
    )


async def probe(http: HttpClient, config: SiteConfig | None, endpoint: str) -> ConnectivityOutcome:
    """连通性探测: 缺凭据时跳过; 否则只请求站点首页 (不发 GraphQL 查询, 不校验 key)."""
    missing = missing_credential(config)
    if missing is not None or config is None:
        return ConnectivityOutcome.skipped(SkipReason.MISSING_CREDENTIAL, missing or "api_token")
    parts = urlsplit(endpoint)
    return await http.check(
        f"{parts.scheme}://{parts.netloc}/", headers={"User-Agent": user_agent((config.api_user or "").strip())}
    )
