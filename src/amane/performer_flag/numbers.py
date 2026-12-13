"""番号 / 商品编号 -> 比对键 (字母前缀小写 + 去零数字). 全仓库的 cid 拆解复用 ``crawlers.editions.parse_cid``."""

from __future__ import annotations

import re

from ..crawlers.editions import parse_cid

_NUMBER = re.compile(r"^([A-Za-z]{1,10})[-_ ]?0*(\d{1,6})[A-Za-z]?$")
_BRACKETED = re.compile(r"【([A-Za-z0-9][A-Za-z0-9_-]{1,20})】")
_NOT_FILM = frozenset({"getchu", "fc2", "dlsite", "gyutto", "ppv", "mgs"})
"""番号形的文字里不是 DMM 系作品的前缀 (Getchu / FC2 编号等), 不进来."""


def number_key(prefix: str, digits: str) -> str:
    return f"{prefix.lower()}:{digits.lstrip('0') or '0'}"


def label_of(key: str) -> str:
    prefix, digits = key.split(":")
    return f"{prefix.upper()}-{digits.zfill(3)}"


def key_of_cid(cid: str) -> str | None:
    parts = parse_cid(cid)
    if parts is None or parts.prefix in _NOT_FILM:
        return None
    return number_key(parts.prefix, parts.digits)


def key_of_number(number: str) -> str | None:
    """库里的番号 / 来源给的番号 (``PETS-073``、``pets073``); 前缀含数字的 (``1PON-...``) 与非片号认不出, 返回 ``None``."""
    match = _NUMBER.match(number.strip())
    if match is None or match.group(1).lower() in _NOT_FILM:
        return None
    return number_key(match.group(1), match.group(2))


def keys_in_text(text: str) -> list[str]:
    """文本里 ``【番号】`` 形式的片号 (去重保序)."""
    found: dict[str, None] = {}
    for token in _BRACKETED.findall(text):
        key = key_of_number(token)
        if key is not None:
            found[key] = None
    return list(found)
