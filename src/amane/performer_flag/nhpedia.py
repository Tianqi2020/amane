"""NHpedia (seesaawiki.jp/nhpedia, EUC-JP): ニューハーフ / 男の娘 / 女装子 女优 wiki. 演员页与首页的演员索引.

robots 禁 ``/l/`` (页面一览) 等路径, 允许 ``/d/<EUC-JP 编码名>``: 演员名单取自首页 (50 音索引里的 ``/d/`` 链接, 页面名里的 ``／`` 分隔别名),
再逐页取演员页. 演员页给: 名前栏 (艺名与别名)、竿・玉 栏、首段定义句 (类别依据)、作品区的 FANZA cid / MGS 品番.
"""

from __future__ import annotations

import asyncio
import html
import re
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

import structlog

from ..crawlers.editions import url_cid
from ..utils.name_key import match_key
from .categories import nhpedia_categories
from .fetch import Fetcher
from .kinds import CategoryBasis, ListSource, SourceActor, SourceWork
from .numbers import key_of_cid, key_of_number

logger = structlog.get_logger()

HOST = "seesaawiki.jp"
BASE = f"https://{HOST}"
INDEX_URL = f"{BASE}/nhpedia/"
ENCODING = "euc_jis_2004"
_PAGE_LINK = re.compile(r'<a [^>]*href="https://seesaawiki\.jp/nhpedia/d/([^"#?]+)"[^>]*>(.*?)</a>', re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_NOT_ACTOR_PAGES = frozenset({"トップページ", "メニュー", "MenuBar", "ページ一覧"})
_PAGE_NAME_SPLIT = re.compile(r"[／/]")
_HREF = re.compile(r'href="([^"]+)"')
_MGS = re.compile(r"product_detail/([A-Za-z0-9-]+)/")
_REDIRECT = re.compile(r"リダイレクト[：:]")
_SUP = re.compile(r"\s*\[\s*\d+\s*\]")


def page_url(name: str) -> str:
    return f"{BASE}/nhpedia/d/{quote(name.encode(ENCODING, errors='replace'), safe='')}"


@dataclass(frozen=True)
class IndexEntry:
    page: str
    """页面名 (``/d/`` 后面那段, 可含 ``／`` 分隔的别名)."""
    display: str


def parse_index(text: str) -> list[IndexEntry]:
    """首页里的演员页链接 (页面名去重保序)."""
    seen: dict[str, IndexEntry] = {}
    for href, label in _PAGE_LINK.findall(text):
        page = unquote(href, encoding=ENCODING)
        if page in _NOT_ACTOR_PAGES or page in seen:
            continue
        display = html.unescape(_TAG.sub("", label)).strip()
        seen[page] = IndexEntry(page, display)
    return list(seen.values())


@dataclass
class NhPage:
    actor: SourceActor | None = None
    works: list[SourceWork] = field(default_factory=list)
    redirect: str | None = None


def _clean(markup: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(_TAG.sub("", markup))).strip()


def _profile(body: str) -> dict[str, str]:
    table = re.search(r'<table class="profile".*?</table>', body, re.DOTALL)
    rows: dict[str, str] = {}
    if table is None:
        return rows
    for head, cell in re.findall(r"<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", table.group(0), re.DOTALL):
        label = _clean(head)
        rows[label] = cell
    return rows


def _name_cell(cell: str) -> list[str]:
    cell = re.sub(r'<span class="fsize"[^>]*>.*?</span>', "", cell, flags=re.DOTALL)
    return [name for part in re.split(r"<br\s*/?>", cell) if (name := _clean(part))]


def _definition(body: str) -> str:
    after = body.split("</table>", 1)[1] if "</table>" in body else body
    head = after.split('<div class="toc">', 1)[0]
    return _SUP.sub("", _clean(head))


def parse_actor_page(text: str, page_name: str, url: str) -> NhPage:
    """演员页 -> 条目与作品; 跳转页只带 ``redirect``; 不是演员页 (没有竿・玉栏也没有类别词的定义句) ``actor`` 为空."""
    area = text.split('<div class="user-area">', 1)
    if len(area) < 2:
        return NhPage()
    body = area[1]
    plain_head = _clean(body[:600])
    if _REDIRECT.search(plain_head):
        target = re.search(r"リダイレクト[：:]\s*(?:<[^>]+>\s*)*<a [^>]*>(.*?)</a>", body[:1500], re.DOTALL)
        return NhPage(redirect=_clean(target.group(1)) if target else None)
    profile = _profile(body)
    definition = _definition(body)
    bases = nhpedia_categories(definition)
    pole = _clean(profile["竿・玉"]) if "竿・玉" in profile else None
    if pole is None and not bases:
        return NhPage()
    names: dict[str, str] = {}
    for candidate in (*(_name_cell(profile.get("名前", ""))), *_PAGE_NAME_SPLIT.split(page_name)):
        candidate = candidate.strip()
        if candidate:
            names.setdefault(match_key(candidate), candidate)
    name_list = list(names.values())
    main = name_list[0] if name_list else page_name
    stats: dict[str, str] = {"定义句": definition} if definition else {}
    if pole:
        stats["竿・玉"] = _SUP.sub("", pole)
    actor = SourceActor(
        source=ListSource.NHPEDIA,
        key=page_name,
        name=main,
        names=tuple(name_list),
        url=url,
        categories=tuple(dict.fromkeys(b.category for b in bases)),
        bases=tuple(bases),
        profile=stats,
    )
    return NhPage(actor=actor, works=_works(body, page_name, url))


_WORKS_HEAD = re.compile(
    r"<h3\b[^>]*>\s*(?:<[^>]+>\s*)*(?:出演|主な|主要)?作品(?:一覧|リスト|集)?\s*(?:</|<|[（(]|$)", re.MULTILINE
)
"""「作品」「出演作品」「作品一覧」等标题的 h3 (「関連作品」「作品について」之类不算)."""
_H3 = re.compile(r"<h3\b")


def _works_section(body: str) -> str:
    """「作品」小节 (下一个 h3 之前): 只算她自己的作品; 脚注、相关作品、侧栏与广告里的链接不是她的作品."""
    head = _WORKS_HEAD.search(body)
    if head is None:
        logger.debug("nhpedia page has no works section")
        return ""
    rest = body[head.end() :]
    end = _H3.search(rest)
    return rest if end is None else rest[: end.start()]


def _works(body: str, page_name: str, url: str) -> list[SourceWork]:
    found: dict[str, None] = {}
    for href in _HREF.findall(_works_section(body)):
        href = unquote(html.unescape(href))
        cid = url_cid(href)
        key = key_of_cid(cid) if cid else None
        if key is None:
            mgs = _MGS.search(href)
            key = key_of_number(mgs.group(1)) if mgs else None
        if key is not None:
            found[key] = None
    return [
        SourceWork(
            source=ListSource.NHPEDIA,
            actor_key=page_name,
            ref=key,
            number_key=key,
            label=key,
            url=url,
            cast_size=None,
        )
        for key in found
    ]


async def fetch_index(fetcher: Fetcher) -> list[IndexEntry]:
    text = await fetcher.text(INDEX_URL, encoding=ENCODING)
    return await asyncio.to_thread(parse_index, text)  # (fork, Q248) 整页解析放线程


async def fetch_actor(fetcher: Fetcher, page_name: str) -> NhPage:
    """取一个演员页; 跳转页只跟一次."""
    url = page_url(page_name)
    text = await fetcher.text(url, encoding=ENCODING)
    page = await asyncio.to_thread(parse_actor_page, text, page_name, url)  # (fork, Q248)
    if page.redirect and page.redirect != page_name:
        target = page.redirect
        url = page_url(target)
        text = await fetcher.text(url, encoding=ENCODING)
        page = await asyncio.to_thread(parse_actor_page, text, target, url)
    return page


__all__ = [
    "BASE",
    "HOST",
    "CategoryBasis",
    "IndexEntry",
    "NhPage",
    "fetch_actor",
    "fetch_index",
    "page_url",
    "parse_actor_page",
    "parse_index",
]
