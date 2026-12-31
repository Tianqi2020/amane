"""AV-LEAGUE (av-league.com) 演员资料来源: 生日 / 三围 / 罩杯 / 身高 / 出身 / 别名, 是独立于 minnano 与 wikipedia 系的第二个生日来源.

结构 (2026-12-18 实测, 直连与日本 / 非日本代理出口都是 200, 无需登录、没有年龄确认页、没有质询页, 通用浏览器 UA):

- 搜索 ``/search/search.php?k=<名字>``: 每位演员一个 ``article.l-box`` (``div.l-name > a`` 是名字, href ``/actress/<id>.html``); 没有结果仍是 200
  (没有 ``article.l-box``). 搜索按日文名查 (罗马字查不到), 所以查找名里没有日文字符 (只有拉丁字符) 时不发请求.
- 演员页 ``/actress/<id>.html``: ``h1#j-prof`` 是「名字（よみ）」; 信息表 ``th`` / ``td`` 行: ``3サイズ`` = ``B:88（E） / W:58 / H:86``、``身長`` =
  ``163cm``、``生年月日`` = ``1990年8月14日（36歳）``、``出身`` = ``大阪府``; 未知项写 ``不明`` 或 ``-``. 别名行 (``別名``) 该版面没见到实例,
  保留了旧版面 (metatube-sdk-go 的 av-league 提供者) 的两处写法, 出现时才取.
- 不存在的编号返回 **410** (不是 404), 按「站内没有」处理 (``None``, 不算来源失败).

页面没有作品番号列表 (作品区是无番号的卡片, 只有标题与发售日), 所以不给 ``film_numbers``, 给 ``film_titles`` 与 ``film_dates`` (标题加发售日对库里影片, 页面只列一部分作品, 不当作全部), 身份核对靠它们与影片侧证据; 找法:
(fork) 大批演员排队时先取站内一览的全部名字存在本机 (``av_league_names.py``), 之后按名字对编号, 名单里没有的才搜索.
搜索结果里名字与查找名 (NFKC 折叠、忽略大小写) 相同的卡片恰好一张才取演员页, 同名多人时只取生日与库里相同的那一位 (fork)、不回退首条; 取到的页面名字 / 别名必须仍含查找名.

头像不做 (只声明 ``ACTOR_PROFILE``). 出道日 (``デビュー``) ``ActorMetadata`` 没有对应字段, 不取; 推特 / Instagram 用户名不取 (不是本站自己的编号).
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from parsel import Selector

from amane.concurrency.priority import task_priority
from amane.enums import ActorGender, SiteName
from amane.net.connectivity import ConnectivityOutcome
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.net.original_route import challenged_on_node, original_route, rest_challenged_exit
from amane.parsing.actor_name import split_outside_brackets
from amane.plugins.models import SourceCapability
from amane.utils.dates import normalize_calendar_date

from ....live_setting import live
from ...archive import COOLDOWN_DEFAULT, COOLDOWN_MAX
from ...base import CrawlerProfile
from ...host_gate import cool_host, gate_for, one_visit, paced, site_interval, visits_waiting
from ...parsing import is_same_name, normalize_name
from ..base import ActorCrawler
from ..known_person import current_person
from ..models import ActorMetadata
from .av_league_names import ListedPage, NameList

if TYPE_CHECKING:
    from ....config import SiteConfig
    from ...http import HttpClient

HOST = "www.av-league.com"
MIN_INTERVAL = 3.0
"""同一主机相邻请求的最小间隔 (秒); 一位演员 2 次请求 (搜索 + 演员页)."""

LIST_WORTH_WAITING = 20
"""(fork) 至少有这么多位演员在排队时才取整份名单 (八十几次请求), 少于它时逐个名字搜索更快."""
SEARCHES_WITH_LIST = 1
"""(fork) 有名单时每位演员最多搜索几个名字. 名单里没有的几乎都搜不到 (12-24 实测 44 位只有 1 位搜到, 她在名单上的名字被截短了),
查找名平均又有 7 个, 全部搜索会用完一个 IP 的次数."""
SAME_NAME_MAX = 3
"""(fork) 同名的最多这么多位时逐个取演员页核对生日."""
BATCH_PRIORITY = -2
"""(fork) 优先级不高于它的是成批补抓 (``handlers/actor_retry.py``、``actor_site_backfill.py``): 有名单时不再搜索."""
_searched_names: ContextVar[list[str] | None] = ContextVar("av_league_searched_names", default=None)
"""(fork) 正在查询的这位演员搜索过的名字. 不在 ``visit`` 里时为 ``None``."""

_GONE = 410
_ID = re.compile(r"/actress/(\d+)\.html")
_LIST_PAGE = re.compile(r"/actress-list/all-\d+/all_all_default_(\d+)\.html")
_READING = re.compile(r"\s*[（(].*$")
_NON_LATIN = re.compile(r"[\u3040-\u30ff\u3400-\u9fff]")
_BIRTHDAY = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_BUST = re.compile(r"B\s*:\s*(\d{2,3})(?:\s*[（(]\s*([A-Za-z]{1,2})\s*[）)])?")
_WAIST = re.compile(r"W\s*:\s*(\d{2,3})")
_HIP = re.compile(r"H\s*:\s*(\d{2,3})")
_HEIGHT = re.compile(r"(\d{2,3})\s*cm")
_UNKNOWN = frozenset({"", "不明", "-", "－", "ー"})
_ALIAS_SEP = re.compile("、")
_CHALLENGE = re.compile(r"One moment, please", re.IGNORECASE)
_REAL_PAGE_MARKERS = ('class="l-box"', "l-box", 'id="j-prof"', "j-prof", 'id="contents"')


def _squash(text: str) -> str:
    return " ".join(text.split())


def _is_real_page(text: str) -> bool:
    """有搜索结果页或演员页的标记; 没有结果的搜索页也有."""
    return any(marker in text for marker in _REAL_PAGE_MARKERS)


def is_challenge_page(text: str) -> bool:
    """站点 (或前置防护) 的「One moment, please...」质询页: 200 应答、没有搜索结果 / 演员页的任何标记. 部分出口会被质询 (直连与另一些出口正常),
    它不是「站内没有」, 当成没有会把存量演员永远记成没资料."""
    return bool(_CHALLENGE.search(text)) and not _is_real_page(text)


def search_cards(text: str) -> list[tuple[str, str]]:
    """搜索结果页里的演员卡片: ``(名字, 编号)``."""
    html = Selector(text=text)
    cards: list[tuple[str, str]] = []
    for card in html.xpath('//article[contains(@class,"l-box")]'):
        link = card.xpath('.//div[@class="l-name"]/a')
        if not link:
            continue
        found = _ID.search(link[0].attrib.get("href", ""))
        name = _squash(" ".join(link[0].xpath(".//text()").getall()))
        if found and name:
            cards.append((name, found.group(1)))
    return cards


def listed_page(text: str) -> ListedPage:
    """(fork) 一览的一页: 演员的名字与编号, 翻页链接里最大的页码. 没有搜索结果那种卡片时取全部演员链接的文字. 名字后面括号里的读音去掉.
    同一位演员的票数也是链接, 不要."""
    cards = search_cards(text)
    if not cards:
        for link in Selector(text=text).xpath('//*[@id="contents"]//a[contains(@href,"/actress/")]'):
            found = _ID.search(link.attrib["href"])
            if found and (name := _squash(" ".join(link.xpath(".//text()").getall()))):
                cards.append((name, found.group(1)))
    cards = [(_READING.sub("", name) or name, actress_id) for name, actress_id in cards if not name.isdecimal()]
    return ListedPage(cards=cards, last=max((int(n) for n in _LIST_PAGE.findall(text)), default=0))


def _page_name(html: Selector) -> str:
    """``h1#j-prof`` 的「名字（よみ）」里的名字; 没有 h1 时取面包屑末项."""
    heading = _squash(" ".join(html.xpath('//h1[@id="j-prof"]//text()').getall()))
    if not heading:
        heading = _squash(" ".join(html.xpath('//*[@id="pan"]/span//text()').getall()))
    return re.split(r"\s*[（(]", heading, maxsplit=1)[0].strip()


def _rows(html: Selector) -> dict[str, str]:
    """信息表: 行标题 -> 内容 (只取第一次出现的行标题; 留言等没有标题的行不要)."""
    rows: dict[str, str] = {}
    for tr in html.xpath('//*[@id="contents"]//table//tr'):
        head = _squash(" ".join(tr.xpath("./th//text()").getall()))
        if head and head not in rows:
            rows[head] = _squash(" ".join(tr.xpath("./td//text()").getall()))
    return rows


def _aliases(html: Selector, rows: dict[str, str]) -> list[str]:
    raw = [rows.get("別名", "")]
    for text in html.xpath('//*[@id="j-prof"]/span//text()').getall():  # 旧版面: 「別名: A、B」
        head, _, tail = _squash(text).partition(":")
        if "別名" in head:
            raw.append(tail)
    out: list[str] = []
    for item in raw:
        out.extend(
            part.strip()
            for part in split_outside_brackets(item, _ALIAS_SEP)
            if part.strip() and part.strip() not in _UNKNOWN
        )
    return list(dict.fromkeys(out))


def work_cards(html: Selector) -> dict[str, str]:
    """演员页作品卡片 (``a.detail-work-card``): 标题 -> 发售日. 页面不给番号, 只有标题与发售日 (只列一部分作品)."""
    out: dict[str, str] = {}
    for card in html.xpath('//a[contains(@class,"detail-work-card")]'):
        title = _squash(card.attrib.get("title", ""))
        stamp = card.xpath(".//time/@datetime").get() or ""
        if title and re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
            out.setdefault(title, stamp)
    return out


def parse_actress_page(text: str, url: str, actress_id: str) -> ActorMetadata | None:
    """演员页 → 档案; 没有名字 (不是演员页) 返回 ``None``. 生日只收完整的年月日."""
    html = Selector(text=text)
    name = _page_name(html)
    if not name:
        return None
    rows = _rows(html)
    size = rows.get("3サイズ", "")
    bust, waist, hip = _BUST.search(size), _WAIST.search(size), _HIP.search(size)
    height = _HEIGHT.search(rows.get("身長", ""))
    birthday = _BIRTHDAY.search(rows.get("生年月日", ""))
    place = rows.get("出身", "")
    cards = work_cards(html)
    return ActorMetadata(
        film_titles=list(cards),
        film_dates=cards,
        name=name,
        aliases=[a for a in _aliases(html, rows) if a != name],
        gender=ActorGender.FEMALE,
        birthday=(
            normalize_calendar_date(f"{birthday[1]}-{int(birthday[2]):02d}-{int(birthday[3]):02d}")
            if birthday
            else None
        ),
        birthplace=None if place in _UNKNOWN else place,
        height=int(height.group(1)) if height else None,
        bust=int(bust.group(1)) if bust else None,
        waist=int(waist.group(1)) if waist else None,
        hip=int(hip.group(1)) if hip else None,
        cup=bust.group(2).upper() if bust and bust.group(2) else None,
        provider_ids={"av_league": actress_id},
        source_url=url,
    )


class AvLeagueActorCrawler(ActorCrawler):
    def __init__(self, client: HttpClient, config: SiteConfig | None = None, *, data_dir: Path | None = None) -> None:
        super().__init__(client, config)
        path = data_dir / "av_league" / "names.json" if data_dir is not None else None
        self._names = NameList(path)  # (fork)

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.AV_LEAGUE,
            base_url="https://www.av-league.com",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
        )

    async def check_connectivity(self) -> ConnectivityOutcome:
        """探测搜索页 (演员刮削实际用的路径), 而不是首页."""
        return await self.client.check(
            f"{self.base_url}/search/search.php?k={quote('葵つかさ')}", cookies=self.cookies, headers=self.headers
        )

    @asynccontextmanager
    async def visit(self) -> AsyncGenerator[None]:
        async with one_visit(self.client, HOST):
            token = _searched_names.set([])
            try:
                yield
            finally:
                _searched_names.reset(token)

    async def _get(self, url: str) -> str | None:
        """取页; 404 / 410 是「站内没有」(``None``), 其它失败冒泡. (fork) Surfshark 节点取到的不是正常页面 (质询页或认不出的页面) 时回到原线路重取一次."""
        text = await self._get_once(url)
        if text is not None and not _is_real_page(text) and challenged_on_node(HOST):
            with original_route():
                text = await self._get_once(url)
        if text is not None and is_challenge_page(text):
            # 质询页同样按限速处理: 被质询的出口休息 (只有这一个 IP 时门冷却, 排队的和新来的请求直接失败), 失败带 rate_limited 原因, 由演员站点重排调度
            # 过一阵再试 (到时按出口选择可能换到没被质询的出口); 不当「站内没有」.
            # (fork, Q374) 限速在 IP 层: 还有别的 IP 时只让被质询的那个休息, 没有才冷却整门
            seconds = min(
                live("network.archive_cooldown_seconds", COOLDOWN_DEFAULT),
                live("network.archive_cooldown_max_seconds", COOLDOWN_MAX),
            )
            if not rest_challenged_exit(HOST, seconds):
                gate_for(self.client, HOST).cool_down(seconds)
            raise SourceError(FailureReason.RATE_LIMITED, url=url, detail="challenge_page")
        if text is not None and not _is_real_page(text):
            # (fork) 认不出的 200 页 (维护页 / 改版页) 不当「站内没有」: 按暂时失败, 会再试 (口径同 minnano).
            raise SourceError(FailureReason.EMPTY_RESPONSE, url=url, detail="unrecognized_page")
        return text

    async def _get_once(self, url: str) -> str | None:
        try:
            return await paced(
                self.client,
                HOST,
                site_interval(self.client, HOST, self.config, SiteName.AV_LEAGUE, MIN_INTERVAL),
                lambda: self.client.get_html(url, cookies=self.cookies),
            )
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND or exc.http_status == _GONE:
                return None
            if exc.http_status == 429:
                # 站点自己的「ページを表示できません」封锁页 (不是 Cloudflare, 没有 Retry-After): 按限速处理 —— 门冷却, 冷却期内排队的和新来的
                # 请求直接以 rate_limited 失败, 不当「站内没有」、不马上重试 (出口层已把这个出口记入冷却并换了另一个出口).
                retry_after = exc.failure.retry_after if exc.failure else None
                cool_host(
                    self.client,
                    HOST,
                    min(
                        retry_after
                        if retry_after is not None
                        else live("network.archive_cooldown_seconds", COOLDOWN_DEFAULT),
                        live("network.archive_cooldown_max_seconds", COOLDOWN_MAX),
                    ),
                )
            raise

    async def _fetch(self, name: str) -> ActorMetadata | None:
        target = normalize_name(name)
        if not target or not _NON_LATIN.search(target):
            return None  # 站点按日文名检索, 罗马字查不到: 不发请求
        ids = await self._ids(target)
        if len(ids) == 1:
            return await self._actress(next(iter(ids)), target)
        born = current_person().birthday  # (fork) 同名多人: 只取生日与库里相同的那一位, 不回退首条
        if born is None or len(ids) > SAME_NAME_MAX:
            return None
        pages = [await self._actress(actress_id, target) for actress_id in sorted(ids)]
        same = [meta for meta in pages if meta is not None and meta.birthday == born]
        return same[0] if len(same) == 1 else None

    async def _actress(self, actress_id: str, target: str) -> ActorMetadata | None:
        """编号 ``actress_id`` 的演员页; 页面名字和别名都不是 ``target`` 时为 ``None``."""
        url = f"{self.base_url}/actress/{actress_id}.html"
        page = await self._get(url)
        meta = parse_actress_page(page, url, actress_id) if page is not None else None
        if meta is None:
            return None
        names = [n for n in (meta.name, *meta.aliases) if n]
        return meta if any(is_same_name(n, target) for n in names) else None

    async def _ids(self, target: str) -> set[str]:
        """叫 ``target`` 的演员编号. (fork) 有名单时在名单里找; 名单里没有的才搜索 (名单漏掉极少几位), 每位演员最多搜索
        ``SEARCHES_WITH_LIST`` 个名字, 其余名字不再请求. 成批补抓的不搜索."""
        priority = task_priority.get()
        build = priority < 0 and visits_waiting(self.client, HOST) >= LIST_WORTH_WAITING
        if await self._names.ready(self._listed_page, build=build):
            if ids := self._names.ids(target):
                return ids
            searched = _searched_names.get()
            if priority <= BATCH_PRIORITY or (searched is not None and len(searched) >= SEARCHES_WITH_LIST):
                return set()
            if searched is not None:
                searched.append(target)
        text = await self._get(f"{self.base_url}/search/search.php?k={quote(target)}")
        return {i for n, i in search_cards(text) if is_same_name(n, target)} if text is not None else set()

    async def _listed_page(self, year: int, page: int) -> ListedPage:
        text = await self._get(f"{self.base_url}/actress-list/all-{year}/all_all_default_{page}.html")
        return listed_page(text) if text is not None else ListedPage()

    async def _search(self, name: str) -> str | None:
        raise NotImplementedError("AvLeagueActorCrawler overrides _fetch()")

    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError("AvLeagueActorCrawler overrides _fetch()")
