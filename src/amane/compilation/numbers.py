"""番号的归一与拆分. 比对一律用 ``number_key``, 显示用站点给的写法."""

import re

from ..crawlers.editions import parse_cid
from ..crawlers.sites.avbase import work_key

__all__ = ["letter_part_base", "number_key", "number_of_cid", "same_product_part", "split_label"]

_LABEL = re.compile(r"(?P<label>[A-Z0-9]*?[A-Z]+)-?\d")
_LETTER_PART = re.compile(r"(?P<base>.*\d)[A-Z]$")
_STORE_PREFIX = r"(?:\d+|TD\d+|YRNKNKJ)?"
"""配信编号前面多出的店铺编号, 按 avbase 上见过的写法列 (``1nhdtb00285a``, ``td006dvaj0033a``, ``YRNKNKJDVAJ-033``)."""


def number_key(number: str) -> str:
    """比对键: 去掉分隔符、大小写与数字段的前导零 (``SSIS-049`` 与 ``ssis49`` 相同)."""
    return work_key(number)


def split_label(number: str) -> str:
    """品番 (数字之前的字母段), 大写; 拆不出时返回番号本身."""
    text = number.strip().upper()
    if "-" in text:
        head = text.rsplit("-", 1)[0]
        if head:
            return head
    match = _LABEL.match(text)
    return match["label"] if match is not None else text


def same_product_part(number: str, other: str) -> bool:
    """``other`` 是 ``number`` 这件商品的分段编号: 番号之后多出一两位数字、字母, 或前面多出店铺编号."""
    own = re.match(r"(?P<label>[A-Z0-9]*?[A-Z][A-Z0-9]*?)-?(?P<digits>\d+)$", number.strip().upper())
    if own is None:
        return False
    text = re.sub(r"[^A-Z0-9]", "", other.upper())
    label, digits = re.escape(own["label"]), own["digits"]
    padded = f"0*{digits.lstrip('0') or '0'}"
    tail = r"(?:\d{1,2}|[A-Z]\d?)?"
    return re.fullmatch(f"{_STORE_PREFIX}{label}[A-Z]?(?:{padded}|{digits}){tail}", text) is not None


def letter_part_base(number: str) -> str | None:
    """末尾带一个字母的编号去掉字母后的部分 (``J-9900813A`` → ``J-9900813``); 不带字母返回 ``None``."""
    match = _LETTER_PART.fullmatch(number.strip().upper())
    return match["base"] if match is not None else None


def number_of_cid(content_id: str) -> str | None:
    """DMM 商品编号换成番号写法 (``24vdd00126`` → ``VDD-126``); 拆不出返回 ``None``."""
    parts = parse_cid(content_id)
    if parts is None:
        return None
    return f"{parts.prefix.upper()}-{parts.digits.zfill(3)}"
