"""(fork) 片商官网旧版式详情页 (网页存档里 2020 年前后的快照): 现行版式的「品番」栏认不出时按标签文字找值.

各集团站 (Madonna / Moodyz / S1 / Premium / OPPAI / 無垢 / kawaii* 等) 的旧版式类名各不相同, 但作品信息都是
``<dt>标签</dt><dd>值</dd>``. 只认一页恰好有一个「品番」栏、且其中有本网址那个番号的页面: 系列页、列表页 (没有品番栏, 或有好几个)
与别的作品页都不当详情页. 字段口径与现行版式 (``official.OfficialCrawler.parse_detail_page``) 一致.
"""

from __future__ import annotations

import re
import unicodedata
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

from parsel import Selector

from ..models import MediaMetadata, film_actors
from ..work_number import canonical_number

if TYPE_CHECKING:
    from parsel import SelectorList

_NUMBER_LABELS = ("品番", "品番・分数", "DVD品番", "動画品番")
_NUMBER_LINE = re.compile(r"^品番\s*[：:]\s*(.+)$")
_BUY_INFO = '//div[contains(@class,"buy-button-info")]/p/text()'
_WORKS_PATH = re.compile(r"/works/detail/([^/?#]+)/?$")
_NUMBER_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*-?\d+")
_PLACEHOLDER = re.compile(r"[-－―ー—]+")
_MINUTES = re.compile(r"(\d+)\s*分")
_RUNTIME_TEXT = re.compile(r"収録時間\s*[：:]\s*(\d+)\s*分")

#: 标题: 依次取第一个有字的 (``og:title`` 是全名; 没有它的两种版式用页内大标题).
_TITLE_PATHS = (
    '//meta[@property="og:title"]/@content',
    '//h1[contains(@class,"hd-ttl")]//text()',
    '//h2[contains(@class,"capt-ttl")]//text()',
)
#: 简介: 各版式的正文元素, 依次取第一个有正文的. 同一路径匹配到多处时只取与第一处同一父元素的 (分段写的简介),
#: 别处同名的块是口号、价格、收录时间.
_PLOT_PATHS = (
    '//dt[normalize-space()="作品の内容"]/following-sibling::dd[1]',
    '//*[contains(@class,"works-detail-desc-tx")]',
    '//*[contains(@class,"works-info-comment")]',
    '//p[@class="txt-comment"]',
    '//div[@class="bx-comment"]/p[@class="comment"]',
    '//p[contains(@class,"tx-works-comment")]',
    '//p[contains(@class,"works-detail-tx")]',
    '//div[contains(@class,"wrap-detail-description")]/p',
    '//div[@class="bx-detail"]/p[@class="tx-detail"]',
    '//div[@class="bx-information"]/p',
    '//div[@class="box-detail"]/p',
)
_BODY_TEXT = (
    ".//text()[not(ancestor::h1 or ancestor::h2 or ancestor::h3 or ancestor::h4 or ancestor::h5 or ancestor::h6)]"
)
"""正文文字: 不含容器里的小标题 (「作品コメント」)."""
#: 不是简介的行: 规格 (收录时间 / 发售日 / 品番)、价格、「※」开头的站方告示 (延期道歉等).
_NOT_PLOT_LINE = re.compile(r"^(?:※|(?:収録時間|発売日|品番)\s*[：:]|[\d,]+円\s*(?:[（(]税込[）)]|[+＋]税))")
_UI_TEXT = './/text()[not(ancestor::button or ancestor::*[contains(@class,"btn-more") or contains(@class,"toggle")])]'
"""栏里的值文字: 不含展开 / 收起按钮 (「すべての出演女優を見る」); 有的版式值本身是按钮样式 (``btn-p``), 那种照取."""


def _clean(text: str) -> str:
    return " ".join(text.split())


def _label(dt: Selector) -> str:
    return unicodedata.normalize("NFKC", "".join(dt.xpath(".//text()").getall())).strip().rstrip(":").strip()


def _rows(html: Selector) -> dict[str, list[SelectorList[Selector]]]:
    rows: dict[str, list[SelectorList[Selector]]] = {}
    for dt in html.xpath("//dt"):
        if (label := _label(dt)) and (dd := dt.xpath("following-sibling::dd[1]")):
            rows.setdefault(unicodedata.normalize("NFKC", label), []).append(dd)
    return rows


def _first(rows: dict[str, list[SelectorList[Selector]]], *labels: str) -> SelectorList[Selector] | None:
    return next((rows[label][0] for label in labels if label in rows), None)


def _text(cell: SelectorList[Selector] | None) -> str:
    if cell is None:
        return ""
    text = _clean(" ".join(cell.xpath(_UI_TEXT).getall()))
    return "" if _PLACEHOLDER.fullmatch(text) else text


def _links_or_text(cell: SelectorList[Selector] | None, href: str | None = None) -> list[str]:
    """栏里的链接文字 (给了 ``href`` 只认指向那类页面的); 一个链接都没有时取整栏文字 (站内没有条目页的值只写纯文字)."""
    if cell is None:
        return []
    links = cell.xpath(f'.//a[contains(@href,"{href}")]' if href else ".//a")
    values = [_clean("".join(a.xpath(".//text()").getall())) for a in links] or [_text(cell)]
    return list(dict.fromkeys(v for v in values if v and not _PLACEHOLDER.fullmatch(v)))


def _images(html: Selector, url: str, slug: str) -> tuple[str | None, str | None, list[str]]:
    """(横版封面, 竖版海报, 剧照): 页面里本作图片目录下的大图; 别的作品 (推荐区) 目录不同, 不会混进来."""
    found = list(dict.fromkeys(html.xpath("//a/@href | //img/@src | //img/@data-src").getall()))
    own = [urljoin(url, src) for src in found if f"/contents/works/{slug}/" in src]

    def pick(suffix: str) -> list[str]:
        pattern = re.compile(rf"/{re.escape(slug)}{suffix}\.jpg$")
        return list(dict.fromkeys(src for src in own if pattern.search(urlsplit(src).path)))

    cover = next(iter(pick("-?pl")), None)
    poster = next(iter(pick("-?ps")), None)
    return cover, poster, pick(r"(?:-|jp-)\d+")


def _plot(html: Selector) -> str:
    for path in _PLOT_PATHS:
        nodes = html.xpath(path)
        if not nodes:
            continue
        parent = nodes[0].root.getparent()
        lines = [
            line
            for node in nodes
            if node.root.getparent() == parent
            for part in node.xpath(_BODY_TEXT).getall()
            if (line := part.strip()) and not _NOT_PLOT_LINE.match(line)
        ]
        if lines:
            return "\n".join(lines)
    return ""


def listed_numbers(html: Selector) -> list[str]:
    """页面「品番」处写着的番号 (原样): 作品信息栏 (新旧版式), 或购买按钮旁的「品番：X」行."""
    rows = _rows(html)
    cells = [_text(cell) for label in _NUMBER_LABELS for cell in rows.get(unicodedata.normalize("NFKC", label), [])]
    cells += [
        " ".join(cell.xpath(".//text()").getall())
        for cell in html.xpath('//div[@class="th"][contains(text(),"品番")]/following-sibling::div[@class="td"]')
    ]
    cells += [m.group(1) for p in html.xpath("//p/text()").getall() if (m := _NUMBER_LINE.match(p.strip()))]
    return [token.upper() for cell in cells for token in _NUMBER_TOKEN.findall(cell)]


def legacy_page_number(html: Selector, url: str) -> str:
    """页面「品番」处与网址相同的番号; 不是这部片的详情页 (没有品番, 或还写着别的番号) 返回空串."""
    path = _WORKS_PATH.search(urlsplit(url).path)
    if path is None:
        return ""
    listed = listed_numbers(html)
    if not listed or {canonical_number(token) for token in listed} != {canonical_number(path.group(1))}:
        return ""
    return listed[0]


def parse_legacy_page(text: str, url: str, studio_from_title: str | None = None) -> MediaMetadata | None:
    """旧版式详情页 -> 元数据; 不是这部片的详情页返回 ``None``."""
    html = Selector(text=text)
    number = legacy_page_number(html, url)
    if not number:
        return None
    rows = _rows(html)

    title = ""
    for path in _TITLE_PATHS:
        if title := _clean("".join(html.xpath(path).getall())).lstrip("■ 　"):
            break
    plot = _plot(html)

    runtime_row = _MINUTES.search(_text(_first(rows, "収録時間", "品番・分数")))
    runtime = int(runtime_row.group(1)) if runtime_row else None
    if runtime is None:  # 没有时长栏的版式: 正文里的「収録時間：N分」或购买按钮旁的「N分」, 写法不一致就不取
        stated = set(_RUNTIME_TEXT.findall(" ".join(html.xpath("//span/text() | //p/text()").getall())))
        stated |= {m.group(1) for p in html.xpath(_BUY_INFO).getall() if (m := _MINUTES.fullmatch(p.strip()))}
        runtime = int(stated.pop()) if len(stated) == 1 else None

    release = _text(_first(rows, "発売日")) or None
    makers = _links_or_text(_first(rows, "メーカー"))
    publishers = _links_or_text(_first(rows, "レーベル"))
    series = _links_or_text(_first(rows, "シリーズ"))
    genres = _first(rows, "ジャンル")
    tags = (
        []
        if genres is None
        else [
            name
            for a in genres.xpath('.//a[contains(@href,"/works/list/genre/")]')
            if (name := _clean("".join(a.xpath(".//text()").getall())))
        ]
    )

    actors = _links_or_text(_first(rows, "出演女優", "出演者", "女優"), "/actress/detail/")
    if not actors:  # MOODYZ 旧版式: 出演者在标题旁 (``ul.lnk-actress``), 不在作品信息栏; 推荐区用别的类名
        actors = [
            _clean(t)
            for t in html.xpath('//ul[@class="lnk-actress"]//a[contains(@href,"/actress/detail/")]/text()').getall()
        ]

    slug = _WORKS_PATH.search(urlsplit(url).path)
    assert slug is not None  # ``legacy_page_number`` 认过网址
    cover, poster, stills = _images(html, url, slug.group(1).lower())

    return MediaMetadata(
        number=number,
        title=title or None,
        actors=film_actors(list(dict.fromkeys(actors))),
        studio=(makers[0] if makers else studio_from_title) or None,
        publisher=publishers[0] if publishers else None,
        release=release,
        release_physical=release,
        runtime=runtime,
        tags=tags,
        series=series[0] if series else None,
        plot=plot or None,
        directors=_links_or_text(_first(rows, "監督")),
        poster_urls=[poster] if poster else [],
        thumb_urls=[cover] if cover else [],
        extrafanart=stills,
        source_url=url,
    )
