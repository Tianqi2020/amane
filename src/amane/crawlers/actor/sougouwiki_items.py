"""sougouwiki 演员页的第二种版式 (fork): 作品条目不写日期与番号, 番号只在商品链接或封面图片的地址里 (素人 / 企划演员的页面多用).

一个条目从带商品链接的标题行开始, 到空行或下一个番号为止, 中间可有封面行与「出演者：」行. 商品链接指向认不出番号的店时退到封面图片地址.
只处理演员页解析 (``sites/sougouwiki.py``) 按「日期 番号」一条都没认出来的页面, 返回的作品没有日期.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from urllib.parse import unquote

from parsel import Selector

from ..editions import url_cid
from ..series_numbers import cid_number

_MGS = re.compile(r"mgstage\.com/(?:product/product_detail|monthly/\w+/video)/([A-Za-z0-9]+-\d+)", re.IGNORECASE)
_DMM = re.compile(r"\bdmm\.(?:co\.jp|com)/", re.IGNORECASE)
_DMM_COVER = re.compile(r"\bpics\.dmm\.co\.jp/.*/([a-z0-9_]+)/\1p[ls]\.jpg", re.IGNORECASE)


@dataclass
class _Line:
    text: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)
    """(地址, 链接文字)."""


@dataclass
class LinkedItem:
    """一个条目: 番号、标题 (商品链接的文字) 与其余各行 (出演者行由调用方解析)."""

    number: str
    title: str = ""
    lines: list[str] = field(default_factory=list)


def _lines(body: Selector) -> Iterator[_Line]:
    line = _Line()
    for node in body.xpath("./text() | ./br | ./a | ./span[following-sibling::*[1][self::small]]"):
        if node.xpath("self::br"):
            yield line
            line = _Line()
        elif node.xpath("self::a"):
            text = node.xpath("string(.)").get("").strip()
            line.links.append((unquote(node.xpath("@href").get("")), text))
            line.text += text
        elif node.xpath("self::span"):
            line.text += node.xpath("string(.)").get("")
        else:
            line.text += node.get()
    yield line


def _shop_number(url: str) -> str | None:
    if (found := _MGS.search(url)) is not None:
        return found.group(1).upper()
    return cid_number(url_cid(url)) if _DMM.search(url) and "/article=" not in url else None


def _cover_number(url: str) -> str | None:
    found = _DMM_COVER.search(url)
    return cid_number(found.group(1)) if found is not None else None


def linked_items(html: Selector) -> list[LinkedItem]:
    """页面上按商品链接 / 封面地址认出番号的条目, 按页面顺序; 同一番号只留第一条."""
    items: dict[str, LinkedItem] = {}
    for body in html.xpath('//div[contains(@class,"wiki-section-body")]'):
        current: LinkedItem | None = None
        title = ""
        for line in _lines(body):
            if not line.text.strip() and not line.links:
                current, title = None, ""
                continue
            shop = next(((n, text) for url, text in line.links if (n := _shop_number(url)) is not None), None)
            cover = next((n for url, _ in line.links if (n := _cover_number(url)) is not None), None)
            if shop is not None and (current is None or current.number != shop[0]):
                current = LinkedItem(shop[0], shop[1])
            elif current is None and cover is not None:
                current = LinkedItem(cover, title)
            elif current is None:
                title = line.links[0][1] if line.links else line.text.strip()
                continue
            else:
                current.lines.append(line.text.strip())
                continue
            items.setdefault(current.number, current)
    return list(items.values())
