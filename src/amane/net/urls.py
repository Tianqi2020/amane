"""网址工具 (中立模块, 来源库与聚合引擎共用)."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_PREFIXES = ("i3_", "utm_")
_TRACKING_NAMES = frozenset({"dmmref", "fbclid", "gclid"})


def _is_tracking_param(name: str) -> bool:
    lowered = name.lower()
    return lowered in _TRACKING_NAMES or lowered.startswith(_TRACKING_PREFIXES)


def normalize_detail_url(url: str | None) -> str:
    """详情页网址的规范形式, 用作快照逻辑键里的 ``detail_url``: 去掉跟踪参数 (``i3_*`` / ``utm_*`` / ``dmmref`` / ``fbclid`` /
    ``gclid``) 与 ``#fragment``, 保留 ``id=`` 这类标识参数并按名称、值排序, 协议与主机名转小写. 空值为空串.

    同一部片从搜索结果的不同位置进来 (``i3_ord`` 不同) 网址不同, 规范化后是同一个键. 实时写入与回填共用这一个函数.
    """
    if not url:
        return ""
    text = url.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    pairs = sorted((k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _is_tracking_param(k))
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, urlencode(pairs), ""))
