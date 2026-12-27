"""素人系総合 wiki (seesaawiki.jp 上的 sougouwiki) 按作品查: 兜底来源 (第三段), 补出演者 / 标题 / 发售日.

和演员资料来源 (``crawlers/actor/sites/sougouwiki``, ``SiteName.SOUGOUWIKI``) 是两个来源, 只复用它的 EUC-JP 页名编码与演员页 / 跳转页解析.
取 ``/d/`` 页, 不知道演员时再加一次站内搜索 (见路径 C); 演员页 / 厂牌页 / 系列页 / 站内搜索每段有自己的请求上限, 同主机的请求
(含演员资料来源) 经主机门合计不快于每 ``MIN_INTERVAL`` 秒一次.

演员页没有本片、或条目没写出演者时, 接着走路径 B, 再查系列页 (页名 = 参照的系列名).

- 路径 A (参照里有非男优的演员名时优先): 取演员页 ``/d/<演员名>`` (改名的跳转页跟一次). **演员页的作品条目里列出了本次番号才算命中**
  (同名不同人的页面不会列出它), 页面标题里的艺名之一也必须与演员名相同. 作品条目是「日期 番号」一行、下一行标题, 可能有「出演者：A ／ B」; 没有这一行时
  出演者留空 (页面主人不算整份名单).
- 路径 B: 厂牌页 ``/d/<厂牌名>`` (取参照的 レーベル, 其次片商) 列出号段子页 (「S1 NO.1 STYLE 21」= SSIS 001〜200);
  选覆盖本番号的子页取一次, 表格行是「品番 / 标题 / 出演者 / 发售日」. 厂牌页本身若就是作品表则直接找; 解析不出号段子页时放弃, 不猜页名.
  出演栏写「?」= 没有演员信息 (不当作名字); 品番格里带「出演順」时演员顺序即出演顺序.
  wiki 上还没有页面的演员: 名字是普通文字 (常是灰字黄底), 后面跟一个「?」新建链接 (``/e/add?pagename=<名字>``);
  名字从该链接的 pagename 参数里取 (EUC-JP), 链接文字「?」本身不是名字.
- (fork) 路径 C (参照里没有演员名, 路径 B 也没给出演员时; 用户 2026-12-24 定): 站内全文搜索番号 (``/search?keywords=``), 依次打开结果页,
  取第一个写了出演者的. 搜索是按文字匹配的 (搜 ``JAN-005`` 会带出 ``bejan005``), 所以页面里的作品条目 (表格行 / 演员页条目) 番号相同才算命中;
  演员页的条目没写「出演者」时不拿页面主人充数. 系列页的作品表没有标题列, 只有 ``SUBTITLE``: 标题 = 页名 + 副标题首行.
  厂牌作品表里出演栏写「<別ページ>」、名单在系列页的片, 演员取系列页, 标题与发售日取作品表那一行 (系列页的发售日有抄错成前一部的, SDMS-723);
  页名要包含在那一行的标题里才这样合并.

名字或厂牌名不能按 EUC-JP 编码时不发请求 (跳过, 不算失败). 进程内缓存厂牌页与号段子页 (1 小时).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from parsel import Selector

from ...enums import ActorGender, MetadataField, SiteName
from ...net.errors import FailureReason, RequestError, SourceError
from ...parsing.actor_name import split_outside_brackets
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..actor.sites.sougouwiki import _ENCODING, SougouWork, page_url, parse_page
from ..base import Crawler, CrawlerProfile
from ..cast_names import clean_cast_names, split_role_labels  # (fork)
from ..host_gate import SEESAAWIKI_HOST, SEESAAWIKI_INTERVAL, paced
from ..http import capture_detail, discard_captured, replay_captured
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import is_same_name
from ..same_number import norm_text
from ..work_number import canonical_number

if TYPE_CHECKING:
    from ..http import CapturedPage

HOST = SEESAAWIKI_HOST
MIN_INTERVAL = SEESAAWIKI_INTERVAL
MAX_REQUESTS = 3
"""演员页一段、厂牌页一段各自最多请求次数."""
SERIES_REQUESTS = 2
"""系列页一段最多请求次数."""
SEARCH_REQUESTS = 6
"""(fork) 路径 C 每部最多请求次数: 搜索一次, 结果页最多 5 页."""
CACHE_TTL = 3600.0

_DATE = re.compile(r"(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})")
_RANGE = re.compile(r"^(\d+)\s*[〜~～\-－]\s*(\d+)$")
_NUMBER = re.compile(r"[A-Za-z0-9]+[-_]?\d+")
_PREFIX_CELL = re.compile(r"^[A-Za-z0-9]+$")
_NUMBER_HEADS = ("NO", "品番", "番号")
_TITLE_HEADS = ("TITLE", "タイトル")
_SUBTITLE_HEADS = ("SUBTITLE", "サブタイトル")
"""(fork) 系列页的作品表: 系列名是页名, 表里只写每一部的副标题."""
_SITE_SUFFIX = re.compile(r"\s*[-－]\s*素人系総合\s*wiki\s*$")
_MIN_SERIES_CHARS = 4
"""(fork) 系列名短于这么多字时, 不凭「标题里包含它」认定是同一部."""
_CAST_HEADS = ("ACTRESS", "出演", "女優")
_DATE_HEADS = ("RELEASE", "発売", "配信")
_NO_CAST = frozenset({"?", "？", ""})
_NOT_NAME = re.compile(r"[-－ー―—‐=＝*＊.…・\s]+|[<＜].*[>＞]")
"""(fork) 出演栏里整段是占位的写法: 「----」与「<別ページ>」之类的指引, 不是名字."""
_CAST_SEP = re.compile(r"[／/、,]")
_ORDERED_MARK = "出演順"
_DIR = "/w/sougouwiki/d/"
_ADD_PAGE = "/e/add?"
"""「?」新建页面链接: 演员在 wiki 上还没有页面."""
_MIN_RANGE_CELLS = 3


@dataclass(frozen=True)
class WikiRow:
    """作品表里的一行 (``NO / TITLE / ACTRESS / RELEASE``)."""

    number: str
    title: str = ""
    cast: tuple[str, ...] = ()
    release: str | None = None
    ordered: bool = False
    """品番格里带「出演順」: 出演者的顺序即出演顺序."""
    series: str = ""
    """(fork) 系列页的页名 (表头是 ``SUBTITLE`` 时)."""


@dataclass(frozen=True)
class RangeLink:
    """厂牌页里的号段子页: 前缀、起止序号、页面网址."""

    prefix: str
    low: int
    high: int
    url: str


@dataclass(frozen=True)
class TablePage:
    rows: tuple[WikiRow, ...] = ()
    ranges: tuple[RangeLink, ...] = ()
    index_url: str | None = None
    """页内「作品一覧」链接 (厂牌的总览页)."""


_CACHE: dict[str, tuple[float, TablePage, list[CapturedPage]]] = {}
"""网址 -> (写入时刻, 解析结果, 当初截到的页面): 命中时没有请求, 靠留着的页面把原文放回当前截取 (``replay_captured``)."""


PAGE_CACHE_MAX = 128
"""页面缓存 (每条带当初截到的页面原文) 最多这么多条; 写入时先清过期项, 还超就丢最早写入的."""


def _cache_put(url: str, page: TablePage, pages: list[CapturedPage]) -> None:
    """写页面缓存并限制条数."""
    now = time.monotonic()
    for key in [k for k, (at, _t, _p) in _CACHE.items() if now - at >= CACHE_TTL]:
        del _CACHE[key]
    _CACHE.pop(url, None)
    _CACHE[url] = (now, page, pages)
    while len(_CACHE) > PAGE_CACHE_MAX:
        del _CACHE[next(iter(_CACHE))]


def clear_cache() -> None:
    _CACHE.clear()


def _cells(row: Selector) -> list[Selector]:
    return list(row.xpath("./td|./th"))


def _text(node: Selector) -> str:
    return " ".join(node.xpath("string(.)").get("").split())


def _column(heads: list[str], wanted: tuple[str, ...]) -> int | None:
    for index, head in enumerate(heads):
        if any(head.upper().startswith(prefix) for prefix in wanted):
            return index
    return None


def _normalize_date(text: str) -> str | None:
    match = _DATE.search(text)
    return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}" if match else None


def _anchor_name(anchor: Selector) -> str:
    """出演栏里的一个链接 → 名字. 演员还没有页面时链接是「?」新建链接 (``<span>名字</span><small><a …/e/add?pagename=…>?</a></small>``):

    名字取它前面灰底 span 里显示的写法 (与普通链接取显示文字同一口径; wiki 的 ``[[显示名>页名]]`` 会让 pagename 是另一个名字),
    没有 span 才退回 pagename 参数; pagename 解码不了 (不是 EUC-JP) 就不要这一项.
    """
    href = anchor.xpath("@href").get("")
    if _ADD_PAGE not in href:
        return _text(anchor)
    shown = anchor.xpath("string(parent::small/preceding-sibling::*[1][self::span])").get("").strip()
    if shown:
        return shown
    try:
        query = parse_qs(urlsplit(href).query, encoding=_ENCODING, errors="strict")
    except UnicodeDecodeError:
        return ""
    return query.get("pagename", [""])[0].strip()


def _cast_of(cell: Selector) -> tuple[str, ...]:
    """出演栏: 链接里的名字 (含没有页面的演员, 见 ``_anchor_name``; 没有链接时按「／」切); 「?」= 没有演员信息."""
    plain = _text(cell)
    if plain in _NO_CAST:
        return ()
    names = [name for anchor in cell.xpath(".//a") if (name := _anchor_name(anchor))]
    if not names:
        names = [plain]
    # (fork) 角色标签去掉, 标签两边的人拆开
    names = [
        n.strip() for name in names for n in split_outside_brackets(split_role_labels(name), _CAST_SEP) if n.strip()
    ]
    names = [re.sub(r"^[^：:]{1,6}[：:]", "", n) for n in names]
    names = [clean for n in names for clean in clean_cast_names(n, known=names)]  # (fork) 备注与连写的清洗 (台账 Q213)
    # 「?(杏さん)」「? 計3名」: 以「?」开头 = 真名不明 (括号里是片中化名或人数), 不是名字.
    return tuple(
        dict.fromkeys(
            n for n in names if n and n not in _NO_CAST and not n.startswith(("?", "？")) and not _NOT_NAME.fullmatch(n)
        )
    )


def _strip_cast_suffix(title: str, cast: tuple[str, ...]) -> str:
    """标题格末尾常附着演员名 (「标题 A B」): 去掉."""
    text = title.strip()
    changed = True
    while changed and text:
        changed = False
        for name in sorted(cast, key=len, reverse=True):
            if text.endswith(name) and len(text) > len(name):
                text = text[: -len(name)].rstrip(" 　／/、")
                changed = True
    return text


def _first_line(cell: Selector) -> str:
    """(fork) 格子里第一个 ``<br>`` 之前的文字."""
    text = ""
    for node in cell.xpath(".//text() | .//br"):
        if isinstance(node.root, str):
            text += node.root
        elif text.strip():
            break
    return " ".join(text.split())


def _series_title(series: str, subtitle: str) -> str:
    """(fork) 系列页的一部: 页名 + 副标题首行 (首行里已经写了系列名时不重复)."""
    if not series or norm_text(series) in norm_text(subtitle):
        return subtitle
    return f"{series} {subtitle}".strip()


def _parse_rows(table: Selector, page_name: str = "") -> list[WikiRow]:
    rows = table.xpath(".//tr")
    heads: list[str] = []
    for tr in rows:
        cells = _cells(tr)
        if cells and tr.xpath("./th"):
            heads = [_text(c) for c in cells]
            break
    number_col, title_col = _column(heads, _NUMBER_HEADS), _column(heads, _TITLE_HEADS)
    cast_col, date_col = _column(heads, _CAST_HEADS), _column(heads, _DATE_HEADS)
    if number_col is None or (title_col is None and cast_col is None):
        return []
    subtitle_col = _column(heads, _SUBTITLE_HEADS) if title_col is None else None  # (fork) 系列页
    series = page_name if subtitle_col is not None else ""
    out: list[WikiRow] = []
    for tr in rows:
        cells = _cells(tr)
        if len(cells) <= number_col or tr.xpath("./th"):
            continue
        match = _NUMBER.search(_text(cells[number_col]))
        if match is None:
            continue
        cast = _cast_of(cells[cast_col]) if cast_col is not None and cast_col < len(cells) else ()
        title = _text(cells[title_col]) if title_col is not None and title_col < len(cells) else ""
        if subtitle_col is not None and subtitle_col < len(cells):
            title = _series_title(series, _first_line(cells[subtitle_col]))
        date = _normalize_date(_text(cells[date_col])) if date_col is not None and date_col < len(cells) else None
        out.append(
            WikiRow(
                number=match.group(0).upper(),
                title=_strip_cast_suffix(title, cast),
                cast=cast,
                release=date,
                ordered=_ORDERED_MARK in _text(cells[number_col]),
                series=series,
            )
        )
    return out


def _parse_ranges(html: Selector) -> list[RangeLink]:
    """厂牌页的号段表: 「前缀 | 001〜200 | 子页链接 | 期间」, 前缀格常用 rowspan 只写在第一行."""
    out: list[RangeLink] = []
    for table in html.xpath("//table"):
        prefix = ""
        for tr in table.xpath(".//tr"):
            cells = _cells(tr)
            texts = [_text(c) for c in cells]
            if len(cells) > _MIN_RANGE_CELLS and _PREFIX_CELL.match(texts[0]) and _RANGE.match(texts[1]):
                prefix = texts[0].upper()
                body = list(zip(cells[1:], texts[1:], strict=True))
            elif prefix and len(cells) >= _MIN_RANGE_CELLS and _RANGE.match(texts[0]):
                body = list(zip(cells, texts, strict=True))
            else:
                continue
            span = _RANGE.match(body[0][1])
            href = next((h for cell, _ in body for h in cell.xpath(".//a/@href").getall() if _DIR in h), None)
            if span is None or href is None:
                continue
            out.append(RangeLink(prefix, int(span.group(1)), int(span.group(2)), href.split("#", 1)[0]))
    return out


def parse_table_page(text: str) -> TablePage:
    """一页 → 作品表各行 / 号段子页链接 / 总览页链接."""
    html = Selector(text=text)
    rows: list[WikiRow] = []
    page_name = _SITE_SUFFIX.sub("", " ".join(html.xpath("string(//title)").get("").split()))
    for table in html.xpath("//table"):
        rows.extend(_parse_rows(table, page_name))
    index = next(
        (
            href.split("#", 1)[0]
            for a in html.xpath("//a[contains(string(.), '作品一覧')]")
            if _DIR in (href := a.xpath("@href").get(""))
        ),
        None,
    )
    return TablePage(rows=tuple(rows), ranges=tuple(_parse_ranges(html)), index_url=index)


def _number_parts(number: str) -> tuple[str, int] | None:
    canonical = canonical_number(number)
    head, sep, digits = canonical.partition("-")
    return (head, int(digits)) if sep and digits.isdigit() else None


def pick_range(ranges: tuple[RangeLink, ...], number: str) -> RangeLink | None:
    """覆盖本番号 (前缀相同、序号落在起止之间) 的号段子页."""
    parts = _number_parts(number)
    if parts is None:
        return None
    prefix, serial = parts
    return next((r for r in ranges if r.prefix == prefix and r.low <= serial <= r.high), None)


def _find_row(rows: tuple[WikiRow, ...], number: str) -> WikiRow | None:
    wanted = canonical_number(number)
    return next((row for row in rows if canonical_number(row.number) == wanted), None)


def _search_hits(html: str, number: str) -> list[str]:
    """(fork) 站内搜索结果页里的页面地址 (去重): 摘要里直接写着本番号的排前面, 其余保持站点的顺序."""
    prefix, _, digits = number.lower().partition("-")
    exact = re.compile(rf"(?<![a-z]){re.escape(prefix)}-?0*{re.escape(digits.lstrip('0') or '0')}(?!\d)")
    near: list[str] = []
    rest: list[str] = []
    for box in Selector(text=html).css("div.result-box div.body"):
        url = (box.xpath("./h3//a/@href").get() or "").split("#")[0]
        if "/d/" not in url or url in near or url in rest:
            continue
        summary = box.xpath("string(./p[@class='text'])").get("").lower()
        (near if exact.search(summary) else rest).append(url)
    return near + rest


def _metadata(number: str, url: str, *, title: str, release: str | None, cast: tuple[str, ...]) -> MediaMetadata:
    return MediaMetadata(
        number=number.upper(),
        title=title or None,
        actors=[FilmActor(name=name, gender=ActorGender.UNKNOWN) for name in cast],
        release=release,
        release_physical=release,
        source_url=url,
    )


def _actor_page_metadata(number: str, url: str, work: SougouWork) -> MediaMetadata:
    """(fork) 演员页条目: 出演者只认条目里明写的「出演者」. 没写的只说明这位演员的页面列了本片, 名单留空 (当没取到), 不拿页面主人顶上."""
    return _metadata(number, url, title=work.title, release=_normalize_date(work.date), cast=tuple(work.cast))


def _with_listed_row(found: MediaMetadata, series: str, listed: MediaMetadata | None) -> MediaMetadata | None:
    """(fork) 系列页上的一部 ``found`` 与厂牌作品表里同番号的那一行 ``listed`` 是同一部 (系列名包含在它的标题里) 时, 标题与发售日取作品表的;
    不是或没有作品表的行时返回 ``None``."""
    key = norm_text(series)
    if listed is None or listed.source_url == found.source_url or len(key) < _MIN_SERIES_CHARS:
        return None
    if key not in norm_text(listed.title or ""):
        return None
    release = listed.release or found.release
    return found.model_copy(update={"title": listed.title, "release": release, "release_physical": release})


@dataclass
class _Budget:
    total: int
    used: int = 0
    pages_by_url: dict[str, list[CapturedPage]] = field(default_factory=dict)
    """这次查询里每个网址截到的页面 (本次调用的局部状态, 实例不留); 命中后只保留命中的那一页 (与 ``basis``), 其余撤掉."""
    basis: list[str] = field(default_factory=list)
    """(fork) 命中的那一页之外, 结果里还用到了哪些页 (系列页的片, 标题与发售日取自作品表)."""

    @property
    def left(self) -> bool:
        return self.used < self.total

    def spend(self) -> None:
        self.used += 1

    def fresh(self, total: int) -> _Budget:
        """下一段的额度 (演员页 / 厂牌页 / 系列页各算各的), 截到的页面仍记在一起."""
        return _Budget(total, pages_by_url=self.pages_by_url)


class SougouWikiFilmCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.SOUGOUWIKI_FILM,
            base_url="https://seesaawiki.jp",
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=frozenset({MetadataField.TITLE, MetadataField.RELEASE, MetadataField.ACTORS}),
        )

    @override
    def accepts(self, query: SearchQuery) -> bool:
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return _number_parts(query.number) is not None

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 详情阶段截取 (见 ``crawlers.http.capture_detail``).
        with capture_detail():
            return await self._fetch_detail(query, options)

    async def _fetch_detail(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        budget = _Budget(MAX_REQUESTS)
        basis: list[str] = []
        reference = query.partial_result
        names = [a.name for a in (reference.actors if reference else ()) if a.name and a.gender != ActorGender.MALE]
        found = await self._by_actor(query.number, names, budget) if names else None
        # (fork) 演员页没有这部片、或条目没写出演者: 接着查厂牌页 (号段子页), 再查系列页; 都没有时保留演员页的命中
        if found is None or not found.actors:
            labels = [x for x in ((reference.publisher, reference.studio) if reference else ()) if x]
            hit = await self._by_label(query.number, list(dict.fromkeys(labels)), budget.fresh(MAX_REQUESTS))
            table, listed_url = (hit[0] if hit else None), None
            if (table is None or not table.actors) and reference and reference.series:
                series = await self._by_label(query.number, [reference.series], budget.fresh(SERIES_REQUESTS))
                if series is not None:
                    # (fork) 系列页的片同样套作品表那一行 (标题与发售日取作品表的)
                    merged = _with_listed_row(series[0], series[1], table)
                    if merged is not None and table is not None:
                        listed_url = table.source_url
                    table = merged or series[0]
            if table is not None and (table.actors or found is None):
                found = table
                basis = [listed_url] if listed_url else []
        if not names and (found is None or not found.actors):  # (fork) 不知道演员: 站内搜索
            search = budget.fresh(SEARCH_REQUESTS)
            searched = await self._by_search(query.number, search, found)
            if searched is not None:
                found, basis = searched, search.basis
        # 只留最后命中的那一页 (演员页 / 号段子页): 走过的跳转页、对不上的演员页、厂牌总览页不算这部片的原文, 没命中则一页都不留
        used = [found.source_url or "", *basis] if found is not None else []
        kept = {id(page) for url in used for page in budget.pages_by_url.get(url, [])}
        discard_captured([p for pages in budget.pages_by_url.values() for p in pages if id(p) not in kept])
        if found is None:
            raise SourceError(FailureReason.NOT_FOUND, detail=query.number)
        return found

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return None

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return None

    async def _get(self, url: str, budget: _Budget) -> str | None:
        """取一页 (EUC-JP); 404 返回 ``None``. 每次扣一次请求额度."""
        budget.spend()
        try:
            with capture_detail() as capture:  # 内层: 记下这一页, 并入外层; 命中与否由 ``_fetch_detail`` 最后裁定
                try:
                    return await paced(
                        self.client,
                        HOST,
                        MIN_INTERVAL,
                        lambda: self.client.get_html(url, cookies=self.cookies, encoding=_ENCODING),
                    )
                finally:
                    budget.pages_by_url.setdefault(url, []).extend(capture.pages)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise

    async def _by_actor(self, number: str, names: list[str], budget: _Budget) -> MediaMetadata | None:
        """路径 A: 演员页 (跳转页跟一次); 页面标题里的艺名要含该演员名, 作品条目要列出本番号."""
        wanted = canonical_number(number)
        for name in names:
            url = page_url(self.base_url, name)
            if url is None or not budget.left:
                continue
            text = await self._get(url, budget)
            page = parse_page(text) if text is not None else None
            if page is not None and page.redirect is not None:
                target = page_url(self.base_url, page.redirect)
                if target is None or not budget.left:
                    continue
                url = target
                text = await self._get(url, budget)
                page = parse_page(text) if text is not None else None
            if page is None or page.redirect is not None or not any(is_same_name(n, name) for n in page.names):
                continue
            work = next((w for w in page.works if canonical_number(w.number) == wanted), None)
            if work is not None:
                return _actor_page_metadata(number, url, work)
        return None

    async def _by_label(self, number: str, labels: list[str], budget: _Budget) -> tuple[MediaMetadata, str] | None:
        """路径 B: 厂牌页 → 号段子页 (或总览页再找号段); 页面解析不出号段子页就放弃. 返回命中的那一行与它的系列名 (不是系列页时为空)."""
        for label in labels:
            first = page_url(self.base_url, label)
            if first is None or not budget.left:
                continue
            todo = [first]
            seen: set[str] = set()
            while todo and budget.left:
                url = todo.pop(0)
                if url in seen:
                    continue
                seen.add(url)
                page = await self._table_page(url, budget)
                if page is None:
                    break
                if (row := _find_row(page.rows, number)) is not None:
                    return _metadata(number, url, title=row.title, release=row.release, cast=row.cast), row.series
                if (sub := pick_range(page.ranges, number)) is not None:
                    todo.append(sub.url)
                elif page.index_url is not None:
                    todo.append(page.index_url)
        return None

    async def _by_search(self, number: str, budget: _Budget, known: MediaMetadata | None) -> MediaMetadata | None:
        """(fork) 路径 C: 站内搜索番号, 逐页找列出本番号且写了出演者的条目; ``known`` 是路径 B 找到的没写出演者的那一行.
        都没写出演者时退回第一个对上的表格行 (路径 B 已有一行时返回 ``None``)."""
        listing = await self._get(f"{self.base_url}/w/sougouwiki/search?keywords={quote(number)}", budget)
        if listing is None:
            return None
        wanted = canonical_number(number)
        listed = known
        for hit in _search_hits(listing, number):
            if not budget.left:
                break
            url = urljoin(self.base_url, hit)
            text = await self._get(url, budget)
            if text is None:
                continue
            if (row := _find_row(parse_table_page(text).rows, number)) is not None:
                found = _metadata(number, url, title=row.title, release=row.release, cast=row.cast)
                if not row.cast:
                    listed = listed or found
                    continue
                merged = _with_listed_row(found, row.series, listed)
                if merged is not None and listed is not None:
                    budget.basis.append(listed.source_url or "")
                return merged or found
            page = parse_page(text)
            work = next((w for w in page.works if canonical_number(w.number) == wanted), None) if page else None
            if work is not None and work.cast:
                return _metadata(
                    number, url, title=work.title, release=_normalize_date(work.date), cast=tuple(work.cast)
                )
        return listed if known is None else None

    async def _table_page(self, url: str, budget: _Budget) -> TablePage | None:
        cached = _CACHE.get(url)
        if cached is not None and time.monotonic() - cached[0] < CACHE_TTL:
            budget.pages_by_url.setdefault(url, []).extend(replay_captured(cached[2], reused="process_cache"))
            return cached[1]
        text = await self._get(url, budget)
        if text is None:
            return None
        page = parse_table_page(text)
        _cache_put(url, page, list(budget.pages_by_url.get(url, [])))
        return page
