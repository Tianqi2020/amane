"""seesaawiki.jp 上各 wiki 共用的页名编码与取页 (``sougouwiki`` 与 ``avwiki_perfect`` 各自的来源都走这里).

站点页面与地址里的页名是 EUC-JP (实际是 eucJP-ms, 带 NEC 选定扩展, Python 里按 ``euc_jis_2004`` 才能严格解码).
取页一律经 ``host_gate`` 的 seesaawiki.jp 主机门, 所有 seesaawiki.jp 来源合计, 每个 IP 相邻两次发出至少隔 5 秒.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import quote

from ..utils.jp_variants import to_standard
from .host_gate import SEESAAWIKI_HOST, SEESAAWIKI_INTERVAL, paced

if TYPE_CHECKING:
    from .http import HttpClient

ENCODING = "euc_jis_2004"


def _encodable(ch: str) -> bool:
    try:
        ch.encode(ENCODING)
    except UnicodeEncodeError:
        return False
    return True


def encode_page_name(name: str) -> str | None:
    """页名按 EUC-JP 编码后做百分号转义; 空名或无法编码 (站点不可能有这个名字) 返回 ``None``.

    编不出的异体字只替换那几个字为常用字再试 (整串转换会把编得了的字也换掉, 地址就不是站点上的那一页).
    """
    target = name.strip()
    if not target:
        return None
    try:
        encoded = target.encode(ENCODING)
    except UnicodeEncodeError:
        fixed = "".join(ch if _encodable(ch) else to_standard(ch) for ch in target)
        try:
            encoded = fixed.encode(ENCODING)
        except UnicodeEncodeError:
            return None
    return quote(encoded, safe="")


def is_wiki_page(text: str) -> bool:
    """(fork) 是站点的 wiki 页面 (正文区 ``div.user-area``, 页名不存在的页面也有). 认不出的 200 页不能当「站内没有」."""
    return "user-area" in text


async def get_wiki_html(client: HttpClient, url: str, *, cookies: dict[str, str] | None = None) -> str:
    """取一页 (按 EUC-JP 解码), 经 seesaawiki.jp 主机门限速; 失败冒泡 ``RequestError``."""
    return await paced(
        client,
        SEESAAWIKI_HOST,
        SEESAAWIKI_INTERVAL,
        lambda: client.get_html(url, cookies=cookies, encoding=ENCODING),
    )
