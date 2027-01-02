"""(fork, Q46) 片商官网图床的写法."""

from __future__ import annotations

from urllib.parse import urlsplit

from .dmm_images import host_matches

__all__ = ["MAKER_DOMAINS", "is_maker_image"]

#: 片商官网的域名, 与 ``crawlers/sites/official.MANUFACTURER_DOMAINS`` 同一批 (由测试对拍; 这里不能导入 crawlers).
MAKER_DOMAINS = (
    *("attackers.net", "befreebe.com", "bi-av.com", "bibian-av.com", "dasdas.jp", "av-e-body.com", "fitch-av.com"),
    *("hajimekikaku.com", "honnaka.jp", "hhh-av.com", "ideapocket.com", "kawaiikawaii.jp", "kirakira-av.com"),
    *("madonna-av.com", "miman.jp", "mko-labo.net", "moodyz.com", "muku.tv", "mvg.jp", "nanpa-japan.jp"),
    *("oppai-av.com", "av-opera.jp", "premium-beauty.com", "rookie-av.jp", "s1s1s1.com", "tameikegoro.jp"),
    *("to-satsu.com", "v-av.com", "wanz-factory.com"),
)
_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")


def is_maker_image(url: str) -> bool:
    """片商官网上的图片地址 (主机是官网域名或其子域, 路径是图片文件)."""
    if not url.startswith(("https://", "http://")):
        return False
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.path.lower().endswith(_IMAGE_SUFFIXES) and any(host_matches(host, domain) for domain in MAKER_DOMAINS)
