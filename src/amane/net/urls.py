"""网址工具 (中立模块, 来源库与聚合引擎共用)."""

from __future__ import annotations

from urllib.parse import unquote, urlsplit, urlunsplit

_TRACKING_PREFIXES = ("i3_", "utm_")
_TRACKING_NAMES = frozenset({"dmmref", "fbclid", "gclid"})


def _is_tracking_param(name: str) -> bool:
    lowered = unquote(name).lower()
    return lowered in _TRACKING_NAMES or lowered.startswith(_TRACKING_PREFIXES)


def normalize_detail_url(url: str | None) -> str:
    """详情页网址的规范形式, 用作快照逻辑键里的 ``detail_url``: 去掉跟踪参数 (``i3_*`` / ``utm_*`` / ``dmmref`` / ``fbclid`` /
    ``gclid``) 与 ``#fragment``, 协议与主机名转小写. 空值为空串.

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
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "&".join(kept), ""))
