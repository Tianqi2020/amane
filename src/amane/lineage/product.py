"""商品编号的通用规则: 从来源网址和图片网址里提取 DMM 一系的 cid, 拆成「厂牌前缀数字 + 字母 + 数字 + 后缀」.

``1moon003`` -> ``1:moon3:``, ``moon00003`` -> ``0:moon3:``, ``1sgki00010c`` -> ``1:sgki10:c``; 前缀自带数字时配信 ``t2800595`` 与通販 ``t28595`` 同为 ``0:t28595:``.
数字按整数比 (补零不同算同一个); 厂牌前缀数字或后缀不同算不同商品; 别的站各自的编号体系只在同站内比较, 所以只对 DMM 一系的网址取编号.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..crawlers.work_number import split_cid_number

_CID = re.compile(r"^(\d*)([a-z]+)_?(\d+)([a-z]*)$")
_PATH_CID = re.compile(r"/(?:digital|mono)/(?:video|dvd)/([a-z0-9_]+)/")
_DMM_HOSTS = ("dmm.co.jp", "dmm.com", "dmm.top")


def _normalize(cid: str, number: str | None = None) -> str | None:
    """cid → 商品键. 给了这部片的番号时, cid 以番号前缀 (``t28``) 开头就按它切分, 编号取整数 (``t28005`` 与 ``t2800005`` 同键)."""
    match = _CID.match(cid.lower())
    if match is None:
        return None
    prefix, letters, digits, suffix = match.groups()
    parts = split_cid_number(number) if number else None
    body = letters + digits
    if parts is not None and parts[0] != letters and body.startswith(parts[0]) and body[len(parts[0]) :].isdigit():
        letters, digits = parts[0], body[len(parts[0]) :]
    elif len(digits) > 5:
        # 配信 cid 的编号是 5 位补零: 多出来的数字属于前缀 (t2800595 与 t28 + 00595 是同一件).
        letters, digits = letters + digits[:-5], digits[-5:]
    # 通販 cid 把前缀里的数字写进编号 (t28595), 配信写成 t28 + 00595: 都折成字母段拼去零后的编号.
    return f"{int(prefix or 0)}:{letters}{int(digits)}:{suffix}"


def product_key_of_url(url: str, number: str | None = None) -> str | None:
    """DMM 一系网址里的商品编号 (规范化); 不是 DMM 一系或取不出返回 None. ``number`` 是这部片的番号, 用来切分前缀自带数字的 cid."""
    if not isinstance(url, str):
        return None
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if not any(host == h or host.endswith("." + h) for h in _DMM_HOSTS):
        return None
    query = parse_qs(parsed.query)
    for key in ("id", "cid"):
        if key in query:
            return _normalize(query[key][0], number)
    match = re.search(r"cid=([a-z0-9_]+)", parsed.path.lower()) or _PATH_CID.search(parsed.path.lower())
    return _normalize(match.group(1), number) if match else None


def product_key_of_snapshot(snapshot: Mapping[str, Any]) -> str | None:
    """一份快照的商品编号: 先看来源网址, 再看封面 / 预览图 / 预告片网址 (取到的第一个)."""
    candidates: list[str] = []
    urls = snapshot.get("source_urls")
    if isinstance(urls, Mapping):
        candidates.extend(str(u) for u in urls.values())
    for name in ("poster_urls", "thumb_urls", "trailer_urls"):
        value = snapshot.get(name)
        if isinstance(value, Iterable) and not isinstance(value, str | bytes | Mapping):
            candidates.extend(str(u) for u in value)
    number = snapshot.get("number")
    for url in candidates:
        key = product_key_of_url(url, number if isinstance(number, str) else None)
        if key:
            return key
    return None
