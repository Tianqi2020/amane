"""(fork) marrion-av.com 与 unfinished-av.com 作品页的网址与解析 (纯解析, 不联网).

两站从我们的网络连不上, 页面只能从网页存档取 (``wayback_official``). 网址:

- MARRION: ``https://marrion-av.com/products/<系列目录>/<前缀小写><数字>/`` (存档里另有 ``…/index.html``、``http``、``:80`` 写法),
  目录表见 ``marrion_site_data``. 同目录下的 ``detail.html`` / ``review/`` 不是作品页.
- unfinished: ``https://unfinished-av.com/products/<前缀小写>_<数字>.html``.

页面品番必须与网址里的一致, 否则视为不是这部片. 封面给原站地址, 换成存档地址由调用方做; 剧照不给 (存档里多半没有).
"""

from __future__ import annotations

import html as html_entities
import re
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit, urlunsplit

from parsel import Selector

from ..marrion_site_data import MARRION_DIRECTORIES
from ..models import MediaMetadata, film_actors
from ..work_number import canonical_number

if TYPE_CHECKING:
    from collections.abc import Iterator

MARRION_ORIGIN = "https://marrion-av.com"
UNFINISHED_ORIGIN = "https://unfinished-av.com"
MARRION_MAKER = "MARRION"
UNFINISHED_MAKER = "unfinished"

_NUMBER = re.compile(r"^\d*([A-Za-z]+)[-_]?(\d+)$")
_MARRION_PAGE = re.compile(
    r"^https?://(?:www\.)?marrion-av\.com(?::\d+)?/products/[^/?#]+/([a-z]+)(\d+)(?:/(?:index\.html)?)?$", re.IGNORECASE
)
_UNFINISHED_PAGE = re.compile(
    r"^https?://(?:www\.)?unfinished-av\.com(?::\d+)?/products/([a-z]+)_(\d+)\.html$", re.IGNORECASE
)
#: 页面任意版式里的品番 (判断「页面上确实是这部片」用).
_LISTED = re.compile(r"(?:品番|商品番号)\s*[：:]\s*([A-Za-z]+[-_]?\d+)")
_BR = re.compile(r"<br\b[^>]*>", re.IGNORECASE)
_TAG = re.compile(r"<[^>]*>")
_MARRION_TITLE_NUMBER = re.compile(r"\s*[(（]\s*[A-Za-z]+[-_]?\d+\s*[)）]\s*$")
_UNFINISHED_TITLE_NUMBER = re.compile(r"\s*[\[［]\s*[A-Za-z]+[-_]?\d+\s*[\]］]\s*$")
#: 人名后面的罗马字括号 (``(Kasai Kijin)``): 括号里没有假名与汉字才去掉.
_ROMAJI = re.compile(r"\s*[(（][^()（）ぁ-ヿ一-鿿]*[)）]")
_NAME_SEPARATORS = re.compile(r"[・/／、，,]")
_MINUTES = re.compile(r"(\d+)\s*(?:min|分)", re.IGNORECASE)
_DATE = re.compile(r"(\d{4})\s*[年/]\s*(\d{1,2})\s*[月/]\s*(\d{1,2})")
#: 作品コメント里的章节行 (``1.…``) 与单独的「特典映像」.
_CHAPTER_LINE = re.compile(r"^(?:\d{1,2}[.．](?!\d).{0,40}|特典映像)$")
#: 出现这样的行即说明简介结束 (演员资料).
_PROFILE = re.compile(r"プロフィール|身長[：:]")
#: 信息段的标志: 整段 (監督 / 出演 / 収録時間 … 几行在它前面) 都不是简介.
_INFO = re.compile(r"品番[：:]")


def _split(number: str) -> tuple[str, str] | None:
    """番号 → (大写前缀, 补足 3 位的数字); 拆法同 ``wayback_official.kmp_url``."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return match.group(1).upper(), match.group(2).lstrip("0").rjust(3, "0")


def marrion_urls(number: str) -> list[str]:
    """番号 → MARRION 作品页网址, 一个系列目录一个 (按目录表的次序); 前缀不在表里为空."""
    parts = _split(number)
    if parts is None:
        return []
    prefix, digits = parts
    return [
        f"{MARRION_ORIGIN}/products/{directory}/{prefix.lower()}{digits}/"
        for directory in MARRION_DIRECTORIES.get(prefix, ())
    ]


def unfinished_url(number: str) -> str | None:
    """番号 → unfinished 作品页网址; 拆不出返回 ``None`` (前缀是否归它由调用方按前缀表判断)."""
    parts = _split(number)
    if parts is None:
        return None
    return f"{UNFINISHED_ORIGIN}/products/{parts[0].lower()}_{parts[1]}.html"


def is_marrion_page(url: str) -> bool:
    return _MARRION_PAGE.match(url) is not None


def is_unfinished_page(url: str) -> bool:
    return _UNFINISHED_PAGE.match(url) is not None


def page_number(url: str) -> str | None:
    """两站作品页的原网址 → 页面应有的番号 (规范写法); 不是作品页返回 ``None``."""
    match = _MARRION_PAGE.match(url) or _UNFINISHED_PAGE.match(url)
    if match is None:
        return None
    return canonical_number(f"{match.group(1)}-{match.group(2)}")


def lists_number(text: str, url: str) -> bool:
    """页面的「品番 / 商品番号」处有网址这个番号 (不看版式, 解析不出时用)."""
    wanted = page_number(url)
    if wanted is None:
        return False
    body = "".join(Selector(text=text).xpath("//body//text()").getall())
    return any(canonical_number(found) == wanted for found in _LISTED.findall(body))


def _lines(node: Selector) -> list[str]:
    """元素内文按 ``<br>`` 分行 (源码里的换行不算), 去掉空行."""
    markup = _BR.sub("\x00", node.get()).replace("\r", "").replace("\n", " ")
    text = html_entities.unescape(_TAG.sub("", markup))
    return [line.strip() for line in text.split("\x00") if line.strip()]


def _fields(lines: list[str]) -> dict[str, str]:
    """``标签：值`` 行 → 字典; 同一标签取第一条."""
    out: dict[str, str] = {}
    for line in lines:
        parts = re.split(r"[：:]", line, maxsplit=1)
        if len(parts) == 2:
            out.setdefault(parts[0].strip(), parts[1].strip())
    return out


def _names(value: str) -> list[str]:
    return [name.strip() for name in _NAME_SEPARATORS.split(_ROMAJI.sub("", value)) if name.strip()]


def _date(value: str) -> str | None:
    match = _DATE.search(value)
    if match is None:
        return None
    year, month, day = (int(part) for part in match.groups())
    return f"{year:04d}-{month:02d}-{day:02d}"


def _minutes(value: str) -> int | None:
    match = _MINUTES.search(value)
    return int(match.group(1)) if match else None


def _absolute(url: str, link: str) -> str:
    """按原网址把页内相对链接补成绝对地址; 不带斜杠的目录写法先补上斜杠."""
    parts = urlsplit(url)
    path = parts.path if parts.path.endswith(("/", ".html")) else parts.path + "/"
    return urljoin(urlunsplit(parts._replace(path=path)), link.strip())


def _plot_lines(spec: Selector) -> Iterator[str]:
    """「作品コメント」标题之后、下一个 ``h3`` 之前的段落; 遇到信息段 (整段不要) 或演员资料 (到那一行为止) 就停."""
    heading = spec.xpath('(.//h3[contains(@class, "comment") or contains(., "作品コメント")])[1]')
    for node in heading.xpath("following-sibling::*"):
        if node.root.tag == "h3":
            return
        if node.root.tag != "p":
            continue
        lines = _lines(node)
        if any(_INFO.search(line) for line in lines):
            return
        for line in lines:
            if _PROFILE.search(line):
                return
            if not _CHAPTER_LINE.match(line):
                yield line


def parse_marrion_page(text: str, url: str) -> MediaMetadata | None:
    """MARRION 作品页 → 元数据; 缺标题或品番、品番与网址不符返回 ``None``."""
    html = Selector(text=text)
    spec = html.xpath('//div[@id="spec"]')
    if not spec:
        return None
    info: dict[str, str] = {}
    for paragraph in spec[0].xpath('.//p[contains(., "品番")]'):
        info = _fields(_lines(paragraph))
        if "品番" in info:
            break
    number = info.get("品番", "").upper()
    heading = " ".join("".join(html.xpath('//div[@id="naviBlock"]//h1//text()').getall()).split())
    title = _MARRION_TITLE_NUMBER.sub("", heading)  # ``<title>`` 里的番号可能写错, 不读它
    if not title or not number or canonical_number(number) != page_number(url):
        return None

    physical = _date(info.get("DVD発売日", ""))
    digital = _date(info.get("配信開始日", ""))
    cover = (html.xpath('//div[@id="package"]//a/@href').get() or "").strip()
    label = (html.xpath('//p[@class="label"]/img/@alt').get() or "").strip()
    return MediaMetadata(
        number=number,
        title=title,
        actors=film_actors(_names(info.get("出演", ""))),
        directors=_names(info.get("監督", "")),
        studio=MARRION_MAKER,
        publisher=label or None,
        release=physical or digital,
        release_physical=physical,
        release_digital=digital,
        runtime=_minutes(info.get("収録時間", "")),
        plot="\n".join(_plot_lines(spec[0])) or None,
        thumb_urls=[_absolute(url, cover)] if cover else [],
        source_url=url,
    )


def parse_unfinished_page(text: str, url: str) -> MediaMetadata | None:
    """unfinished 作品页 → 元数据; 缺标题或商品番号、番号与网址不符返回 ``None``. 页面没有出演栏, 演员留空."""
    html = Selector(text=text)
    product = html.xpath('//div[@id="productsInfo"]')
    if not product:
        return None
    info: dict[str, str] = {}
    for item in product[0].xpath('.//ul[contains(@class, "dataBlock")]/li'):
        for key, value in _fields(_lines(item)).items():
            info.setdefault(key, value)
    number = info.get("商品番号", "").upper()
    heading = " ".join("".join(product[0].xpath(".//h1//text()").getall()).split())
    title = _UNFINISHED_TITLE_NUMBER.sub("", heading)
    if not title or not number or canonical_number(number) != page_number(url):
        return None

    physical = _date(info.get("発売日", ""))
    digital = _date(info.get("配信開始日", ""))
    intro = product[0].xpath('.//div[contains(@class, "infoBlock")]/dl/dd')
    plot = "\n".join(_lines(intro[0])) if intro else ""
    cover = (product[0].xpath('.//a[contains(@class, "highslide")]/@href').get() or "").strip()
    return MediaMetadata(
        number=number,
        title=title,
        studio=UNFINISHED_MAKER,
        release=physical or digital,
        release_physical=physical,
        release_digital=digital,
        runtime=_minutes(info.get("収録時間", "")),
        plot=plot or None,
        thumb_urls=[_absolute(url, cover)] if cover else [],
        source_url=url,
    )
