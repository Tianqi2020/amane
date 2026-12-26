"""(fork) 番号带数字前缀就被推成素人的普通商品改回有码.

类型按番号形态推断 (``24ID-017`` / ``116SHN-040`` 形似素人番号), 但 DMM 把它们当普通商品卖. 判据: 本片身份通过的 DMM / r18dev
快照里有普通商品 (通販 DVD、videoa 配信; r18dev 只收这一类). 素人番号本身 (SIRO、``SUREN_LABELS`` 里那些厂牌) 不变.
"""

from collections.abc import Mapping
from typing import Any

from ..enums import SiteName
from ..parsing.file_info import SUREN_LABELS, ContentType
from .stale import IDENTITY_MARK

_NORMAL_PAGES = ("/mono/dvd/", "video.dmm.co.jp/av/", "/digital/videoa/")


def is_amateur_label(number: str) -> bool:
    """番号是素人番号 (SIRO 与 ``SUREN_LABELS`` 里的厂牌)."""
    upper = number.upper().lstrip("0123456789")
    return upper.startswith("SIRO") or any(upper.startswith(label) for label in SUREN_LABELS)


def has_normal_product(raw: Mapping[str, Any] | None) -> bool:
    """``raw`` 里有身份通过 (没被排除、没搁置) 的 DMM 普通商品页或 r18dev 快照."""
    for key, snapshot in (raw or {}).items():
        if not isinstance(snapshot, Mapping):
            continue
        mark = snapshot.get(IDENTITY_MARK)
        if isinstance(mark, Mapping) and mark.get("state") in ("excluded", "held"):
            continue
        site = key.split(":", 1)[0]
        if site == SiteName.R18DEV:
            return True
        if site == SiteName.DMM and any(part in str(snapshot.get("source_url") or "") for part in _NORMAL_PAGES):
            return True
    return False


def retyped(content_type: ContentType, number: str, raw: Mapping[str, Any] | None) -> ContentType:
    """按快照纠正后的类型; 只把素人改成有码, 其余原样返回."""
    if content_type is ContentType.AMATEUR and not is_amateur_label(number) and has_normal_product(raw):
        return ContentType.CENSORED
    return content_type
