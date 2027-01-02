"""av-somurie (WordPress): 演员名单与出演作品. 走公开的 WP REST, 不抓网页.

- ``/wp-json/wp/v2/categories``: 父分类为「あ行」…「わ行」的是演员 (名字常带括号别名, 描述里有「別名」「竿／玉」);
  顶层分类「ニューハーフ」「女装・男の娘」给类别 (``categories.SOM_TOP_CATEGORIES``).
- ``/wp-json/wp/v2/posts``: ``categories`` 是出演演员加顶层分类; 正文只在同步时取出 DMM cid 与【番号】, 不存整篇正文.
全量 = 分类约 4 页 + 文章约 48 页 (每页 100); 增量 = ``modified_after``. 间隔与停止规则见 ``fetch``.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from ..crawlers.editions import url_cid
from ..utils.name_key import match_key
from .categories import SOM_TOP_CATEGORIES, words_in
from .fetch import Fetcher, PageMissing
from .kinds import ListSource, PerformerCategory, SourceActor, SourceWork
from .numbers import key_of_cid, keys_in_text

HOST = "main.av-somurie.xyz"
BASE = f"https://{HOST}"
PER_PAGE = 100
_CATEGORY_FIELDS = "id,name,parent,count,link,description"
_POST_FIELDS = "id,date,modified,link,title,categories,content"
_ROW_PARENT = re.compile(r"^[぀-ゟ]行$")
_BRACKET = re.compile(r"[（(]([^（）()]*)[）)]")
_ALIAS_SPLIT = re.compile(r"[、,，／/・]")
_ALIAS_FIELD = re.compile(r"別名[：:]\s*([^）)\n]+)")
_POLE_FIELD = re.compile(r"竿／玉[：:]\s*(\S+)")
_TAG = re.compile(r"<[^>]+>")
_CID_IN_HTML = re.compile(r"(?:cid=|/digital/video/|/mono/movie/adult/)([a-z0-9_]+)")


def _text(markup: str) -> str:
    return html.unescape(_TAG.sub("", markup))


def split_name(raw: str) -> tuple[str, list[str]]:
    """``愛川ななみ（白石ななみ）`` -> (``愛川ななみ``, [``白石ななみ``]); 括号可有多个, 括号内按顿号 / 斜线再切."""
    aliases: list[str] = []
    for inner in _BRACKET.findall(raw):
        aliases.extend(part.strip() for part in _ALIAS_SPLIT.split(inner) if part.strip())
    main = _BRACKET.sub("", raw).strip()
    return main or raw.strip(), aliases


def parse_description(description: str) -> tuple[list[str], dict[str, str]]:
    """演员分类描述里的別名与原文字段 (竿／玉)."""
    # 字段在表格里一格一项: 先按块级标签断行, 再去标签, 否则相邻格子的字会粘在一起 (「ナナ竿」).
    broken = re.sub(r"<\s*(?:br|/td|/tr|/p|/div|/li)[^>]*>", "\n", description, flags=re.IGNORECASE)
    text = "\n".join(re.sub(r"[ \t\r\u3000]+", " ", line).strip() for line in _text(broken).split("\n"))
    aliases: list[str] = []
    for chunk in _ALIAS_FIELD.findall(text):
        aliases.extend(part.strip() for part in _ALIAS_SPLIT.split(chunk) if part.strip())
    profile: dict[str, str] = {}
    pole = _POLE_FIELD.search(text)
    if pole:
        profile["竿／玉"] = pole.group(1)
    return aliases, profile


@dataclass
class SomCategories:
    actors: list[SourceActor] = field(default_factory=list)
    actor_ids: set[int] = field(default_factory=set)
    top: dict[int, PerformerCategory] = field(default_factory=dict)


def parse_categories(rows: Sequence[Mapping[str, Any]]) -> SomCategories:
    row_parents = {
        int(row["id"]) for row in rows if int(row["parent"]) == 0 and _ROW_PARENT.match(str(row["name"]).strip())
    }
    out = SomCategories()
    for row in rows:
        cid = int(row["id"])
        name = html.unescape(str(row["name"])).strip()
        if int(row["parent"]) == 0 and name in SOM_TOP_CATEGORIES:
            out.top[cid] = SOM_TOP_CATEGORIES[name]
        if int(row["parent"]) not in row_parents:
            continue
        main, bracket_aliases = split_name(name)
        aliases, profile = parse_description(str(row.get("description") or ""))
        names: dict[str, str] = {}
        for candidate in (main, *bracket_aliases, *aliases):
            names.setdefault(match_key(candidate), candidate)
        out.actors.append(
            SourceActor(
                source=ListSource.AV_SOMURIE,
                key=str(cid),
                name=main,
                names=tuple(names.values()),
                url=str(row.get("link") or ""),
                profile=profile,
            )
        )
        out.actor_ids.add(cid)
    return out


def post_keys(content: str) -> list[str]:
    """正文里的作品比对键: DMM cid (购买链接、图片地址) 与【番号】, 去重保序."""
    found: dict[str, None] = {}
    for cid in _CID_IN_HTML.findall(content):
        key = key_of_cid(cid)
        if key is not None:
            found[key] = None
    for href in re.findall(r'href="([^"]+)"', content):
        cid = url_cid(html.unescape(href))
        key = key_of_cid(cid) if cid else None
        if key is not None:
            found[key] = None
    for key in keys_in_text(_text(content)):
        found[key] = None
    return list(found)


def parse_post(row: Mapping[str, Any], actor_ids: set[int], top: Mapping[int, PerformerCategory]) -> list[SourceWork]:
    """一篇文章 -> 每个出演演员 x 每个作品一条 (没取出番号的文章按演员各记一条空号, 供类别统计); 没有演员分类的文章不记."""
    category_ids = [int(c) for c in row.get("categories") or []]
    actors = [c for c in category_ids if c in actor_ids]
    if not actors:
        return []
    tops = tuple(dict.fromkeys(top[c] for c in category_ids if c in top))
    title = _text(str((row.get("title") or {}).get("rendered") or ""))
    words = tuple(words_in(title))
    keys = post_keys(str((row.get("content") or {}).get("rendered") or "")) or [""]
    link = str(row.get("link") or "")
    return [
        SourceWork(
            source=ListSource.AV_SOMURIE,
            actor_key=str(actor),
            ref=str(row["id"]),
            number_key=key,
            label=key,
            url=link,
            cats=tops,
            words=words,
            cast_size=len(actors),
        )
        for actor in actors
        for key in keys
    ]


def _parse_posts(batch: Sequence[Mapping[str, Any]], cats: SomCategories) -> list[SourceWork]:
    return [work for row in batch for work in parse_post(row, cats.actor_ids, cats.top)]


@dataclass
class SomSyncResult:
    actors: list[SourceActor] = field(default_factory=list)
    works: list[SourceWork] = field(default_factory=list)
    posts: int = 0
    requests: int = 0
    newest_modified: str | None = None
    complete: bool = True


class CategoriesUnavailable(Exception):
    """分类表没拿全: 不能据此解析文章, 也不能把没解析出来的演员 / 作品当成来源删了."""

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(reason)
        self.url = url


def categories_url(page: int) -> str:
    return f"{BASE}/wp-json/wp/v2/categories?per_page={PER_PAGE}&page={page}&_fields={_CATEGORY_FIELDS}"


async def fetch_all_categories(fetcher: Fetcher) -> list[dict[str, Any]]:
    """取全部分类. 第 1 页回 400 / 404、任一页回的不是列表时抛 ``CategoriesUnavailable`` (后面的页回 400 是页码越界, 当作结束)."""
    rows: list[dict[str, Any]] = []
    page = 1
    while True:
        url = categories_url(page)
        try:
            batch = await fetcher.json(url)
        except PageMissing as exc:
            if page == 1:
                raise CategoriesUnavailable(url, "分类接口回 400 / 404") from exc
            break
        if not isinstance(batch, list):
            raise CategoriesUnavailable(url, "分类接口回的不是列表")
        rows.extend(dict(item) for item in batch)
        if len(batch) < PER_PAGE:
            break
        page += 1
    return rows


async def sync_posts(
    fetcher: Fetcher,
    cats: SomCategories,
    *,
    modified_after: str | None,
    on_page: Callable[[int, list[SourceWork]], Awaitable[None]] | None = None,
    max_pages: int | None = None,
) -> SomSyncResult:
    """翻文章页取作品 (``modified_after`` 非空时只取这之后改过的); 页数超出范围时站点回 400, 当作结束."""
    result = SomSyncResult()
    page = 1
    while max_pages is None or page <= max_pages:
        url = f"{BASE}/wp-json/wp/v2/posts?per_page={PER_PAGE}&page={page}&orderby=modified&order=desc&_fields={_POST_FIELDS}"
        if modified_after:
            url += f"&modified_after={modified_after}"
        try:
            batch = await fetcher.json(url)
        except PageMissing:
            break
        if not isinstance(batch, list) or not batch:
            break
        for row in batch:
            result.posts += 1
            modified = str(row.get("modified") or "")
            if modified and (result.newest_modified is None or modified > result.newest_modified):
                result.newest_modified = modified
        page_works = await asyncio.to_thread(_parse_posts, batch, cats)  # (fork, Q248) 一页正文的正则放线程
        result.works.extend(page_works)
        if on_page is not None:
            await on_page(page, page_works)
        if len(batch) < PER_PAGE:
            break
        page += 1
    else:
        result.complete = False
    return result


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
