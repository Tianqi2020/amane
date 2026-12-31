"""AV女優パーフェクトWiki (seesaawiki.jp/av_video/) 演员页: 资料来源 (生日 / 身高 / 三围 / 罩杯 / 作品番号), 与影片兜底来源 ``avwiki_perfect`` 同一 ``SiteName``.

页面是 EUC-JP (地址里的页名同编码, 编码处理与 sougouwiki 共用, 见 ``crawlers/seesaawiki.py``), 页名就是艺名: ``/av_video/d/<艺名>``,
不存在返回 404. 目前只取 ``/d/`` 页, 没有实现站内检索.

演员页结构 (2026-12-15 实测): 「<名>」プロフィール 小节是两列表格 (``名前`` / ``ふりがな`` / ``おっぱい`` (「Fカップ」) / ``スリーサイズ`` (「89-57-85」) /
``身長`` (「161cm」) / ``生年月日`` (「2002-10-29」) / 社交帐号等), 未知项写「―」, 有的页没有生年月日; 之后是若干作品小节 (FANZA 动画 / FANZA 素人动画 / MGS 动画 / ...),
每节是 ``IMG/ID | TITLE/ACTRESS/DATE`` 表格: 第一格是品番 (MGS 的全码如 ``843KOJA-072``, FANZA 的 cid 如 ``mdbk00444`` / ``h_1711nmdz00004``),
第二格是标题、「AV女優名：…」「メーカー：…」「配信日：YYYY/MM/DD」等行.

影片兜底来源 (``crawlers/sites/avwiki_perfect``) 也用这里的作品行解析 (``parse_works``), 演员名的「确定 / 不确定」规则见 ``parse_works``.
(fork) 演员页按名字字面聚合 (别名短的页多数行写的是别人, 如「このは」页大多是「成美このは」), 所以只认写着页面主人的行 (确定的名字).
作品列表是否列全无法从页面判断 (站点没有分页标记, 条目由编辑者录入), 一律记 ``films_complete = False``.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from parsel import Selector

from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.plugins.models import SourceCapability
from amane.utils.dates import normalize_calendar_date

from ....parsing.actor_name import split_actor_aliases  # (fork)
from ....utils.film_page_date import entry_head  # (fork)
from ...base import CrawlerProfile
from ...parsing import is_same_name
from ...seesaawiki import encode_page_name, get_wiki_html, is_wiki_page
from ...work_number import canonical_number
from ..base import ActorCrawler
from ..models import ActorMetadata

WIKI_PATH = "/av_video/d/"
_MAX_NUMBERS = 1000
"""(fork) 作品表最多记几部: 整页本来就全取回来了, 这里只防异常大的页."""
_DATE = re.compile(r"配信日：\s*(\d{4})/(\d{2})/(\d{2})")
_CAST_FRAGMENT = re.compile(r"AV女優名：(.*?)<br\s*/?>", re.DOTALL)
_ONLY_QUESTION = re.compile(r"^[?？\s]+$")
_SIZE = re.compile(r"(\d{2,3})\D+(\d{2,3})\D+(\d{2,3})")
_CID = re.compile(r"^(?:[a-z]_\d+)?\d*[a-z]+\d+$")
_PROFILE_LABELS = ("名前", "ふりがな", "おっぱい", "スリーサイズ", "身長", "生年月日")


@dataclass(frozen=True)
class WikiWork:
    """作品表里的一行."""

    number: str
    """品番 (大写): MGS 全码 (``261ARA-587``) 或 FANZA cid (``MDBK00444``)."""
    title: str = ""
    date: str | None = None
    """配信日 ``YYYY-MM-DD``."""
    cast: tuple[str, ...] = ()
    """确定的演员名 (页面顺序); 不确定与不明的名字不在其中."""
    uncertain: int = 0
    """这一行被标记为不确定 / 不明的名字数 (只用于诊断)."""


def _is_unsure_text(name: str) -> bool:
    """「？？？」「？」(全是问号) 或名字末尾带问号 = 编辑者标的不确定; 名字中间的 ``?`` 是站点对编不出的异体字的替换, 不算."""
    return bool(_ONLY_QUESTION.match(name)) or name.endswith(("?", "？"))


def _cast_of(fragment: str) -> tuple[list[str], int]:
    """「AV女優名：」后到第一个 ``<br>`` 为止的片段 → (确定的名字, 不确定的名字数).

    站点的写法 (跨 11000 多行实测): 每个演员是一个指向她页面的链接 ``<a>``; 编辑者没有把握的名字套 ``<span style="…background-color:yellow">`` (灰字黄底),
    后面带站点的「页面不存在」标记 ``<small><a …/e/add?…>?</a></small>``; 完全不明写成黄底的链接「？？？」(指向页名「？？？」). 因此:
    链接且不在黄底里、名字不以问号收尾才是确定的; 黄底里的一律不确定; 没有链接的裸文字 (多是编辑者写坏的 ``[[…`` 标记) 不当名字.
    """
    root = Selector(text=f"<div>{fragment}</div>").xpath("//div")[0]
    names: list[str] = []
    unsure = 0

    def walk(node: Selector) -> None:
        nonlocal unsure
        for child in node.xpath("./*"):
            tag = child.root.tag
            if tag == "a":
                name = " ".join(child.xpath("string(.)").get("").split())
                if not name:
                    continue
                if _is_unsure_text(name):
                    unsure += 1
                elif name not in names:
                    names.append(name)
            elif tag == "span":
                style = (child.attrib.get("style") or "").replace(" ", "").lower()
                if "background" in style:
                    unsure += 1
                else:
                    walk(child)

    walk(root)
    return names, unsure


def parse_works(html: Selector) -> list[WikiWork]:
    """页面里所有作品行 (第一格有品番、第二格有标题行的表格行); 解析不出品番的行跳过."""
    works: list[WikiWork] = []
    for row in html.xpath('//table[contains(@id,"table_edit")]//tr'):
        cells = row.xpath("./td")
        if len(cells) < 2:
            continue
        number = "".join(cells[0].xpath("string(.)").get("").split()).upper()
        if not number or "AV女優名：" not in cells[1].xpath("string(.)").get(""):
            continue
        body = cells[1].get()
        fragment = _CAST_FRAGMENT.search(body)
        names, unsure = _cast_of(fragment.group(1)) if fragment else ([], 0)
        text = " ".join(cells[1].xpath("string(.)").get("").split())
        date_match = _DATE.search(text)
        works.append(
            WikiWork(
                number=number,
                title=text.partition("AV女優名：")[0].strip(),
                date=f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}" if date_match else None,
                cast=tuple(names),
                uncertain=unsure,
            )
        )
    return works


def _profile(html: Selector) -> dict[str, str]:
    """プロフィール表 (名前 / ふりがな / ...) → ``{标签: 值}``; 没有「名前」行 (不是演员页) 返回空."""
    for table in html.xpath("//table"):
        rows: dict[str, str] = {}
        for tr in table.xpath("./tbody/tr | ./tr"):
            cells = tr.xpath("./td")
            if len(cells) == 2:
                label = " ".join(cells[0].xpath("string(.)").get("").split())
                if label in _PROFILE_LABELS:
                    rows[label] = " ".join(cells[1].xpath("string(.)").get("").split())
        if "名前" in rows:
            return rows
    return {}


def _known(value: str | None) -> str | None:
    """「―」「-」「?」类的占位 (站点对未知项的写法) 当没有."""
    text = (value or "").strip()
    return None if not text or all(ch in "―-－ー?？ " for ch in text) else text


def film_number(raw: str) -> str:
    """作品表第一格 → 库里的番号写法: MGS 全码原样, FANZA cid (``ofje00681`` / ``h_1711nmdz00004``) 转 ``OFJE-681``."""
    text = raw.strip()
    if "-" not in text and _CID.match(text.lower()):
        return canonical_number(text)
    return text.upper()


def _kept_works(works: list[WikiWork]) -> list[tuple[str, WikiWork]]:
    """(fork) ``(番号, 那一行)``: 新的在前, 按规范番号去重 (同番号多行留最新的一行), 最多 ``_MAX_NUMBERS`` 个."""
    seen: set[str] = set()
    kept: list[tuple[str, WikiWork]] = []
    for work in sorted(works, key=lambda w: w.date or "", reverse=True):
        number = film_number(work.number)
        key = canonical_number(number)
        if key in seen:
            continue
        seen.add(key)
        kept.append((number, work))
        if len(kept) >= _MAX_NUMBERS:
            break
    return kept


def film_numbers_of(works: list[WikiWork]) -> tuple[list[str], str | None]:
    """作品番号 (见 ``_kept_works``) 与留下的作品里最早的配信日."""
    kept = _kept_works(works)
    dates = [w.date for _, w in kept if w.date]
    return [n for n, _ in kept], (min(dates) if dates else None)


def _spellings(name: str) -> list[str]:
    """(fork) 名字与它括号里的别名."""
    head, aliases = split_actor_aliases(name)
    return [name, head, *aliases]


def _same_as(name: str, owners: list[str]) -> bool:
    return any(is_same_name(piece, owner) for piece in _spellings(name) for owner in owners)


def parse_actor_page(text: str, url: str) -> ActorMetadata | None:
    """演员页 → 档案; 没有プロフィール表 (不是演员页: 厂牌页 / 系列页 / 404 页) 返回 ``None``."""
    html = Selector(text=text)
    profile = _profile(html)
    name = _known(profile.get("名前"))
    if name is None:
        return None
    size = _SIZE.search(_known(profile.get("スリーサイズ")) or "")
    height = re.search(r"(\d{2,3})\s*cm", _known(profile.get("身長")) or "")
    cup = re.match(r"([A-Za-z]{1,2})\s*カップ", _known(profile.get("おっぱい")) or "")
    birthday = _known(profile.get("生年月日"))
    # (fork) 只认写着页面主人的行: 没写演员、或她的名字被标不确定的行不算.
    owners = [n for n in _spellings(name) if n]
    own = [w for w in parse_works(html) if any(_same_as(n, owners) for n in w.cast)]
    numbers, oldest = film_numbers_of(own)
    entries: dict[str, str] = {}
    costars: dict[str, list[str]] = {}
    for number, work in _kept_works(own):
        entries[number] = f"{work.date or ''} {entry_head(work.title)}"
        if others := [n for n in work.cast if not _same_as(n, owners)]:
            costars[number] = others
    return ActorMetadata(
        name=name,
        gender=ActorGender.FEMALE,
        birthday=normalize_calendar_date(birthday) if birthday else None,
        height=int(height.group(1)) if height else None,
        bust=int(size.group(1)) if size else None,
        waist=int(size.group(2)) if size else None,
        hip=int(size.group(3)) if size else None,
        cup=cup.group(1).upper() if cup else None,
        source_url=url,
        film_numbers=numbers,
        film_costars=costars,  # (fork)
        film_costars_read=True,  # (fork)
        film_entries=entries,  # (fork)
        films_complete=False,
        films_oldest=oldest,
        fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def actor_page_works(text: str) -> tuple[str | None, list[WikiWork]]:
    """演员页 → (页面「名前」, 作品行); 没有プロフィール表 (不是演员页) 时名字为 ``None`` 且不给作品行."""
    html = Selector(text=text)
    name = _known(_profile(html).get("名前"))
    return (name, parse_works(html)) if name is not None else (None, [])


def page_url(base_url: str, name: str) -> str | None:
    """艺名 → 演员页地址 (页名按 EUC-JP 编码); 空名或编不出返回 ``None``."""
    encoded = encode_page_name(name)
    return None if encoded is None else f"{base_url}{WIKI_PATH}{encoded}"


class AvWikiPerfectActorCrawler(ActorCrawler):
    fill_only = True  # (fork) 用户定: 排在现有来源之后, 只填空

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.AVWIKI_PERFECT,
            base_url="https://seesaawiki.jp",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
        )

    def request_key(self, name: str) -> str:
        """请求地址 (编不了的名字没有请求, 用名字本身)."""
        return page_url(self.base_url, name) or name.strip()

    async def fetch(self, name: str) -> ActorMetadata | None:
        """页面 ``名前`` 与查找名相同才算命中 (站点页名也可能是厂牌 / 系列, 没有プロフィール表的一律不要)."""
        url = page_url(self.base_url, name)
        if url is None:
            return None
        try:
            # 与 sougouwiki 两个来源同一主机 (seesaawiki.jp): 经主机门合计限速.
            text = await get_wiki_html(self.client, url, cookies=self.cookies)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        meta = await asyncio.to_thread(parse_actor_page, text, url)  # (fork) 大页解析要几秒, 不占事件循环
        if meta is None and not is_wiki_page(text):
            # (fork) 认不出的 200 页 (维护页 / 改版页) 不当「站内没有」: 按暂时失败, 会再试.
            raise SourceError(FailureReason.EMPTY_RESPONSE, url=url, detail="unrecognized_page")
        if meta is None or not is_same_name(meta.name or "", name):
            return None
        return meta
