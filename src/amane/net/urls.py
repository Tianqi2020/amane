"""网址工具 (中立模块, 来源库与聚合引擎共用)."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit, urlunsplit

from ..secret_scrub import PLACEHOLDER, is_secret_key

_TRACKING_PREFIXES = ("i3_", "utm_")
_TRACKING_NAMES = frozenset({"dmmref", "fbclid", "gclid"})


def _is_tracking_param(name: str) -> bool:
    lowered = unquote(name).lower()
    return lowered in _TRACKING_NAMES or lowered.startswith(_TRACKING_PREFIXES)


def normalize_detail_url(url: str | None) -> str:
    """详情页网址的规范形式, 用作快照逻辑键里的 ``detail_url``: 去掉跟踪参数 (``i3_*`` / ``utm_*`` / ``dmmref`` / ``fbclid`` /
    ``gclid``) 与 ``#fragment``, 协议与主机名转小写 (userinfo 原样). 空值为空串.

    **只删不改**: 查询串按 ``&`` 切原串, 只丢跟踪参数那几段, 其余字节原样保留 (不重新编码、不排序、不补 ``=``): 非 UTF-8 的
    百分号编码、只有键没有值的参数、重复参数、参数顺序都不变, 不会因为改写影响别的站. 同一部片从搜索结果的不同位置进来
    (``i3_ord`` 不同) 网址不同, 规范化后是同一个键. 实时写入与回填共用这一个函数.
    """
    if not url:
        return ""
    text = url.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    kept = [piece for piece in parts.query.split("&") if not (piece and _is_tracking_param(piece.split("=", 1)[0]))]
    userinfo, at, host = parts.netloc.rpartition("@")
    netloc = f"{userinfo}@{host.lower()}" if at else host.lower()  # 只把主机名转小写, userinfo (区分大小写) 原样
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, "&".join(kept), ""))


_EXTRA_SECRET_NAME = re.compile(r"(?:^|_)(?:sig|signature|session|sess)(?:_|$)")
"""``is_secret_key`` 没覆盖、但网址参数里常带凭据的名字 (签名 / 会话), 同样按词边界判."""


def _is_secret_param(name: str) -> bool:
    normalized = unquote(name).lower().replace("-", "_")
    return is_secret_key(normalized) or bool(_EXTRA_SECRET_NAME.search(normalized))


def _mask_pairs(text: str) -> str:
    """按 ``&`` 切原串, 只把密钥类参数的值换成 ``***``, 其余字节原样 (不重新编码)."""
    pieces = []
    for piece in text.split("&"):
        name, eq, _value = piece.partition("=")
        pieces.append(f"{name}=***" if eq and _is_secret_param(name) else piece)
    return "&".join(pieces)


def redact_stored_url(url: str) -> str:
    """网址入库 (``page_fetches.url`` 等) 前打码: userinfo 换成 ``***@``; 查询串与 ``#fragment`` 里名字像密钥的参数值换成 ``***``
    (名字按 ``secret_scrub.is_secret_key`` 的词边界判, 不误伤 author / keyword / side / design; 另加 sig / signature / session).
    **按字节原样切分**, 不解析再拼回: 其余部分一个字节都不变. 没有可打码的内容时原串返回.
    """
    head, hash_sep, fragment = url.partition("#")
    scheme, scheme_sep, rest = head.partition("://")
    if scheme_sep:
        end = next((i for i, ch in enumerate(rest) if ch in "/?"), len(rest))
        authority, tail = rest[:end], rest[end:]
        userinfo, at, host = authority.rpartition("@")
        if at and userinfo:
            authority = f"{PLACEHOLDER}@{host}"
        head = f"{scheme}://{authority}{tail}"
    base, question, query = head.partition("?")
    if question:
        head = f"{base}?{_mask_pairs(query)}"
    if hash_sep:
        return f"{head}#{_mask_pairs(fragment)}"
    return head
