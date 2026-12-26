"""XsList (``xslist``): 按编号读网页存档里的演员页, 取生日、身高、三围、罩杯与作品番号.

``xslist.org`` 本站对一切请求回人机验证, 本来源**一律不请求本站**, 也不用浏览器; 只读网页存档 (``archive.org`` 查快照、``web.archive.org`` 取页),
限速、排队、429 都走 ``crawlers/archive.py`` 的门.

网址里只有编号没有名字, 编号来自 JAVStash / StashDB 档案里的链接 (``known_site_ids['xslist']``); 没有编号时不发请求、返回 ``None``.
取回后核对页面的主名、罗马字名或 ``Also known as`` 里有没有查找名, 都对不上就当没查到.

``Also known as`` 与罗马字名只用来核对, 不写进别名: 里面混着误译的中文名. 国籍不当出身地. 头像在本站上, 不取.
作品表虽然不分页, 但只是第三方收录的一部分, ``films_complete`` 恒为假.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

from parsel import Selector

from amane.enums import ActorGender, SiteName
from amane.plugins.models import SourceCapability

from ...archive import fetch_snapshot_html, find_snapshots_cdx
from ...base import CrawlerProfile
from ...parsing import is_same_name
from ..base import ActorCrawler, known_site_ids, lookup_names
from ..models import ActorMetadata

MODEL_URL = "https://xslist.org/en/model/{}.html"
"""只当存档里的原网址用, 从不直接请求."""
MIN_LENGTH = 2000
"""CDX 记录长度下限: 演员页压缩后 4 KB 以上 (没有作品表的也是)."""
MAX_SNAPSHOT_TRIES = 3

_MONTHS: list[str] = [
    *("january", "february", "march", "april", "may", "june"),
    *("july", "august", "september", "october", "november", "december"),
]
_AGE = re.compile(r"\s*/\s*Age\s*\d+", re.IGNORECASE)
_HEADING = re.compile(r"^(.*?)\s*[(（](.*)[)）]$")
_BORN = re.compile(r"Born:\s*([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})")
_MEASUREMENTS = re.compile(r"Measurements:\s*B(\S+)\s*/\s*W(\S+)\s*/\s*H(\S+)")
_CUP = re.compile(r"Cup Size:\s*([A-Za-z]{1,2})\s+Cup")
_HEIGHT = re.compile(r"Height:\s*(\d{2,3})\s*cm")
_RELEASE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")
_CM = re.compile(r"\d{2,3}")
_MODEL_ID = re.compile(r"model/(\d+)\.html")


def _text(node: Selector) -> str:
    return " ".join("".join(node.xpath(".//text()").getall()).split())


def _cm(value: str) -> int | None:
    return int(value) if _CM.fullmatch(value) else None


def _iso(year: str, month: int, day: str) -> str | None:
    try:
        return date(int(year), month, int(day)).isoformat()
    except ValueError:
        return None


def page_names(text: str) -> list[str]:
    """页面上她的全部写法 (主名在前, 然后罗马字名与 ``Also known as``), 只用来核对查找名; 不是演员页为空."""
    page = Selector(text=text)
    headings = page.xpath('//h1[span[@itemprop="name"]]')
    if not headings:
        return []
    romaji = _text(headings[0].xpath('span[@itemprop="name"]')[0])
    heading = _AGE.sub("", _text(headings[0]))
    found = _HEADING.match(heading)
    name = (found.group(2).strip() if found else heading) or romaji
    if not name:
        return []
    return [name, romaji, *(_text(a) for a in page.xpath('//span[@itemprop="additionalName"]'))]


def parse_model(text: str, url: str) -> ActorMetadata | None:
    """演员页 HTML 与它的网址 -> 档案 (纯函数, 不管页面从哪取来); 网址里没有编号或认不出名字返回 ``None``."""
    names = page_names(text)
    model_id = _MODEL_ID.search(url)
    if not names or model_id is None:
        return None
    page = Selector(text=text)
    blocks = page.xpath('//h2[contains(., "Profile:")]/following-sibling::p')
    profile = _text(blocks[0]) if blocks else ""
    born = _BORN.search(profile)
    birthday = None
    if born and born.group(1).lower() in _MONTHS:
        birthday = _iso(born.group(3), _MONTHS.index(born.group(1).lower()) + 1, born.group(2))
    sizes = _MEASUREMENTS.search(profile)
    bust, waist, hip = (_cm(v) for v in sizes.groups()) if sizes else (None, None, None)
    cup = _CUP.search(profile)
    height = _HEIGHT.search(profile)
    overview = None
    for block in blocks[1:]:
        value = _text(block)
        if value.startswith("Biography:"):
            value = value.removeprefix("Biography:").strip()
            overview = None if value.startswith("No biography") else value or None

    numbers: list[str] = []
    dates: list[str] = []
    for row in page.xpath('//table[@id="movices"]/tbody/tr'):
        cells = [_text(cell) for cell in row.xpath("td")]
        if len(cells) < 3:
            continue
        if cells[0] and cells[0].lower() != "n/a":
            numbers.append(cells[0].upper())
        released = _RELEASE.fullmatch(cells[2])
        if released and (day := _iso(released.group(3), int(released.group(1)), released.group(2))):
            dates.append(day)

    return ActorMetadata(
        name=names[0],
        gender=ActorGender.FEMALE,
        birthday=birthday,
        height=int(height.group(1)) if height else None,
        bust=bust,
        waist=waist,
        hip=hip,
        cup=cup.group(1).upper() if cup else None,
        overview=overview,
        provider_ids={"xslist": model_id.group(1)},
        source_url=url,
        film_numbers=list(dict.fromkeys(numbers)),
        films_oldest=min(dates) if dates else None,
        fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


class XsListActorCrawler(ActorCrawler):
    fill_only = True

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.XSLIST,
            base_url="https://web.archive.org",
            urls=["https://archive.org"],
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
        )

    def request_key(self, name: str) -> str:
        """请求只由编号决定, 与查找名无关: 同一位演员的几个查找名只试一次."""
        return "xslist-by-id"

    async def _fetch(self, name: str) -> ActorMetadata | None:
        model_id = ((known_site_ids.get() or {}).get("xslist") or "").strip()
        if not model_id.isdigit():
            return None
        snapshots = await find_snapshots_cdx(self.client, MODEL_URL.format(model_id), min_length=MIN_LENGTH)
        for snapshot in snapshots[:MAX_SNAPSHOT_TRIES]:
            text = await fetch_snapshot_html(self.client, snapshot)
            meta = parse_model(text, snapshot.page_url)
            if meta is None:
                continue
            wanted = [name, *lookup_names.get()]
            if not any(is_same_name(found, known) for found in page_names(text) for known in wanted):
                self.logger.info("page is for another name, skipped", model_id=model_id, page_name=meta.name)
                return None
            return meta
        return None

    async def _search(self, name: str) -> str | None:
        raise NotImplementedError("XsListActorCrawler overrides _fetch()")

    async def _scrape(self, url: str) -> ActorMetadata | None:
        raise NotImplementedError("XsListActorCrawler overrides _fetch()")
