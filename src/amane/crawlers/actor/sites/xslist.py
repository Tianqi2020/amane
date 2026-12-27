"""(fork) XsList (https://xslist.org) 演员资料来源: 生日 / 身高 / 三围 / 罩杯 / 简介 / 头像 / 作品番号.

站点在质询页后面, ``profile()`` 声明 ``needs_browser`` 与 ``solver_only``: 取页一律走 ``client.get_html``, 只用盾服务 (solver) 后端,
不用本机浏览器引擎, 不进角落小窗, 不退回普通直连. solver 过盾拿到 clearance 后按该后端原有机制经同一出口直连复用 (失效回 solver,
与 JavLibrary 相同). 头像图片同在质询后面: 下载带同一份过盾记录、与取页面走同一路 (``clearance_downloads``); 只在她本地没有够大的
头像时才取 (``aggregate/actor_avatar.py``).

搜索 ``/search?query=<名字>&lg=en`` 是子串匹配, 结果 ``ul.r`` 里每条标题是「罗马字 - 日文名」; 只认整名相同的条目, 同名多条不猜.
无结果页的正文是 ``No results found.``.

取到的搜索页与演员页原文都存进第一层 (``capture_detail``); 没找到 / 认不出时页面随尝试记录存 (``keeps_miss_pages``).

演员页 ``/en/model/<编号>.html``: ``h1`` 是「罗马字 (日文名/Age NN)」, ``Also known as`` 一行别名, ``Profile`` 小节两段 (字段、``Biography``),
``table#movices`` 是作品表 (番号 / 英文标题 / ``MM/DD/YYYY``). 别名里混着误译的中文名, 不写进 ``aliases``.
缺 ``Profile:`` 小节或页脚 (``div#footer``) 的演员页按半截页算失败; 没有作品表按零作品.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from urllib.parse import quote, urljoin

from parsel import Selector

from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureReason, SourceError, classify_block
from amane.plugins.models import SourceCapability

from ...base import CrawlerProfile
from ...http import capture_detail
from ...parsing import is_same_name
from ..base import ActorCrawler
from ..models import ActorMetadata

_NO_RESULT = "No results found."
_NO_BIOGRAPHY = "No biography"
_PLACEHOLDER_IMAGE = "/assets/images/anonymous"
"""没有照片时的占位图."""
_MODEL_ID = re.compile(r"/model/(\d+)\.html")
_AGE = re.compile(r"(?:^|/)\s*Age\s*\d+\s*$")
_BORN = re.compile(r"Born:\s*([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})")
_MEASUREMENTS = re.compile(r"Measurements:\s*B(n/a|[^/\s]+)\s*/\s*W(n/a|[^/\s]+)\s*/\s*H(n/a|[^/\s]+)")
_CUP = re.compile(r"Cup Size:\s*([A-Za-z]{1,2})\s+Cup\b")
_SIZE = re.compile(r"\d{2,3}")
_HEIGHT = re.compile(r"\s*(\d{2,3})(?!\d)")
_RELEASE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")
_MONTHS = {
    month: index
    for index, month in enumerate(
        (
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ),
        start=1,
    )
}


def _squash(text: str) -> str:
    return " ".join(text.split())


def _iso_date(year: str, month: int, day: str) -> str | None:
    try:
        return date(int(year), month, int(day)).isoformat()
    except ValueError:
        return None


def _heading_names(html: Selector) -> tuple[str, str]:
    """``h1`` → (罗马字名, 括号里的日文名); 不是演员页时罗马字名为空."""
    romaji = _squash("".join(html.xpath('//h1/span[@itemprop="name"]//text()').getall()))
    if not romaji:
        return "", ""
    rest = _squash("".join(html.xpath('//h1[span[@itemprop="name"]]/text()').getall()))
    match = re.search(r"\((.*)\)", rest)
    japanese = _AGE.sub("", match.group(1)).strip() if match else ""
    return romaji, "" if japanese.lower() == "n/a" else japanese


def page_names(text: str) -> list[str]:
    """演员页上写的全部名字 (日文名、罗马字名、``Also known as``); 不是演员页返回空列表. 抓取流程不用它."""
    html = Selector(text=text)
    romaji, japanese = _heading_names(html)
    if not romaji:
        return []
    others = [_squash("".join(node.xpath(".//text()").getall())) for node in html.css('[itemprop="additionalName"]')]
    return list(dict.fromkeys(name for name in (japanese, romaji, *others) if name))


def _profile_paragraph(html: Selector) -> str:
    return _squash(" ".join(html.xpath('//h2[contains(., "Profile:")]/following-sibling::p[1]//text()').getall()))


def _biography(html: Selector) -> str | None:
    parts = html.xpath(
        '//h2[contains(., "Profile:")]/following-sibling::p[starts-with(normalize-space(.), "Biography:")][1]//text()'
    ).getall()
    text = "\n".join(line for part in parts if (line := _squash(part)))
    text = text.removeprefix("Biography:").strip()
    return None if not text or text.startswith(_NO_BIOGRAPHY) else text


def _works(html: Selector) -> tuple[list[str], str | None]:
    """作品表 → (番号, 最早发售日). 标题是英译, 与库里日文标题对不上, 不收 (只给标题的页面会被当反证)."""
    numbers: list[str] = []
    dates: list[str] = []
    for row in html.xpath('//table[@id="movices"]//tr[td]'):
        cells = [_squash("".join(cell.xpath(".//text()").getall())) for cell in row.xpath("./td")]
        if len(cells) != 3:
            continue
        number, _title, released = cells
        if number and number.lower() != "n/a":
            numbers.append(number.upper())
        if (match := _RELEASE.fullmatch(released)) and (day := _iso_date(match[3], int(match[1]), match[2])):
            dates.append(day)
    return list(dict.fromkeys(numbers)), min(dates, default=None)


def parse_model(text: str, url: str) -> ActorMetadata | None:
    """演员页 → 档案; 认不出是演员页或是半截页 (缺 ``Profile:`` 小节或页脚) 返回 ``None``."""
    html = Selector(text=text)
    romaji, japanese = _heading_names(html)
    if not romaji or not html.xpath('//h2[contains(., "Profile:")]') or not html.xpath('//div[@id="footer"]'):
        return None
    profile = _profile_paragraph(html)
    born = _BORN.search(profile)
    month = _MONTHS.get(born[1].lower()) if born else None
    sizes: list[int | None] = [None, None, None]
    if found := _MEASUREMENTS.search(profile):
        sizes = [int(value) if _SIZE.fullmatch(value) else None for value in found.groups()]
    cup = _CUP.search(profile)
    height = _HEIGHT.match(html.xpath('//span[@itemprop="height"]/text()').get() or "")
    image = html.xpath('//img[@itemprop="image"]/@src').get()
    model_id = _MODEL_ID.search(url)
    numbers, oldest = _works(html)
    return ActorMetadata(
        name=japanese or romaji,
        gender=ActorGender.FEMALE,
        birthday=_iso_date(born[3], month, born[2]) if born and month else None,
        height=int(height[1]) if height else None,
        bust=sizes[0],
        waist=sizes[1],
        hip=sizes[2],
        cup=cup[1].upper() if cup else None,
        overview=_biography(html),
        image_urls=[urljoin(url, image)] if image and _PLACEHOLDER_IMAGE not in image else [],
        provider_ids={"xslist": model_id[1]} if model_id else {},
        source_url=url,
        film_numbers=numbers,
        films_oldest=oldest,
        films_complete=False,  # 第三方收录, 不当完整作品表
        fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


class XsListActorCrawler(ActorCrawler):
    accepts_known_url = True
    keeps_miss_pages = True

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.XSLIST,
            base_url="https://xslist.org",
            needs_browser=True,
            solver_only=True,
            persist_clearance=True,
            clearance_downloads=True,
            solver_fresh_session=True,
            solver_warmup_url="https://xslist.org/zh",
            max_running_actor_tasks=2,
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
        )

    async def _search(self, name: str) -> str | None:
        url = f"{self.base_url}/search?query={quote(name, safe='')}&lg=en"
        with capture_detail():  # 原文存进第一层 (搜索页与演员页都存)
            text = await self.client.get_html(url)
        links = Selector(text=text).xpath('//ul[@class="r"]/li//h3/a[@href]')
        if not links:
            if _NO_RESULT in text:
                return None
            raise _broken_page(text, url, "搜索页不完整或是出错页")
        matched: list[str] = []
        for link in links:
            title = _squash(link.attrib.get("title", "") or "".join(link.xpath(".//text()").getall()))
            if any(is_same_name(part, name) for part in (title, *title.split(" - "))):
                matched.append(urljoin(url, link.attrib["href"]))
        matched = list(dict.fromkeys(matched))
        if len(matched) > 1:
            self.logger.info("xslist: several pages share the name, not guessing", actor=name, count=len(matched))
            return None
        return matched[0] if matched else None

    async def _scrape(self, url: str) -> ActorMetadata | None:
        with capture_detail():
            text = await self.client.get_html(url)
        meta = parse_model(text, url)
        if meta is None:
            raise _broken_page(text, url, "演员页不完整或是出错页")
        return meta


def _broken_page(text: str, url: str, detail: str) -> SourceError:
    """认不出的页面 (半截页 / 拦截页) 按失败算, 不当「站内没有」."""
    return SourceError(classify_block(text) or FailureReason.EMPTY_RESPONSE, detail=detail, url=url)
