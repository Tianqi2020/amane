"""みんなのAV (minnano-av.com) 作品页: 兜底来源 (第三段), 补出演者 / 标题 / 发售日 / 片商 / 厂牌 / 时长 / 监督 / 简介.

只在参照里有演员名时请求 (``accepts`` 看前两段的演员): 女优搜索 → 女优页 → 匹配番号的作品页, 每部最多 ``MAX_REQUESTS`` 次请求.
robots 只许 ``search_result.php?search_scope=actress`` 一种搜索 (演员资料来源在用, 这里复用它的搜索地址与命中逻辑), 作品页与女优页允许.
(fork) 库里已有演员的 minnano 演员页 (留存原文或网址) 时先复用, 见 ``crawlers/minnano_reuse.py``; 复用关闭 (``scraping.minnano_film_page_reuse_days`` = 0) 时即上述流程.
走工厂给的标准客户端 (``needs_browser=False``: 普通请求三个出口都 200); 遇 Cloudflare 照客户端已有的机制处理 (站点设置的抓取方式决定,
``auto`` 下升级到浏览器后端), 这里不另写熔断或放弃逻辑. 同主机的请求 (含演员资料来源) 经主机门合计不快于每 ``MIN_INTERVAL`` 秒一次.

**同名不同人**: 女优页只有在它的「おすすめ」作品列表里列出了本次番号 (作品卡片的 FANZA / DMM / MGS 链接里的 cid / 品番) 才算命中;
搜索有多个同名候选时只取列出该番号的那一页, 都没列出就当没查到. 不能只因名字相同就采用任何信息. 作品页的品番还要再核对一次.

出演者的性别: 页面没有性别标记, 指向 ``actress<数字>.html`` 的是女优页, 记 ``unknown`` (交给聚合借别站的性别); 指向 ``actor<数字>.html`` 的
当作男优. 样本里只见到前者, 男优页的地址形态未验证.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, override
from urllib.parse import unquote, urljoin

from parsel import Selector

from ...enums import ActorGender, MetadataField, SiteName
from ...net.errors import FailureReason, RequestError, SourceError
from ...parsing.file_info import ContentType
from ...plugins.models import SourceTrait
from ..actor.sites.minnano import UNRECOGNIZED_PAGE, MinnanoActorCrawler, get_minnano_page
from ..base import Crawler, CrawlerProfile
from ..http import capture_detail, discard_captured, record_source_page
from ..minnano_reuse import REUSED_MISS_DETAIL, KnownActress, MinnanoReuse, is_profile_page, too_new_for_page
from ..models import FetchOptions, FilmActor, MediaMetadata, SearchQuery
from ..parsing import extract_text
from ..work_number import canonical_number

if TYPE_CHECKING:
    from ...config import SiteConfig
    from ..http import HttpClient

MAX_REQUESTS = 3
"""每部最多请求次数 (搜索 + 女优页 + 作品页)."""

_DATE = re.compile(r"(\d{4})\s*[年/.\-]\s*(\d{1,2})\s*[月/.\-]\s*(\d{1,2})")
_RUNTIME = re.compile(r"(\d+)\s*分")
_CID = re.compile(r"cid=([A-Za-z0-9_]+)")
_MGS = re.compile(r"product_detail/([A-Za-z0-9\-]+)")
# 作品页能解析出的字段 (没有封面 / 剧照 / 系列 / 标签).
_FIELDS = frozenset(
    {
        MetadataField.TITLE,
        MetadataField.PLOT,
        MetadataField.RELEASE,
        MetadataField.RUNTIME,
        MetadataField.ACTORS,
        MetadataField.DIRECTORS,
        MetadataField.STUDIO,
        MetadataField.PUBLISHER,
    }
)
_ACTRESS_HREF = re.compile(r"actress\d+\.html", re.IGNORECASE)
_WORK_HREF = re.compile(r"av\d+\.html", re.IGNORECASE)
_TEMPLATE_SENTENCE = re.compile(r"[^。！？]*品番[A-Za-z0-9\-_]+で楽しむ[。]?$")


@dataclass(frozen=True)
class ListedWork:
    """女优页里的一部作品: 作品页链接与列表上的信息; ``numbers`` 是该卡片的外链里出现的品番 / cid (规范番号)."""

    href: str
    numbers: frozenset[str] = frozenset()
    title: str = ""
    release: str | None = None
    cast: tuple[str, ...] = ()
    maker: str | None = None
    label: str | None = None


def _normalize_date(text: str) -> str | None:
    match = _DATE.search(text)
    return f"{match.group(1)}-{int(match.group(2)):02d}-{int(match.group(3)):02d}" if match else None


def _card_numbers(card: Selector) -> frozenset[str]:
    """作品卡片外链 (DMM / FANZA 的 ``cid=``、MGS 的 ``product_detail/``) 里的品番, 转规范番号."""
    found: set[str] = set()
    for href in card.xpath(".//a/@href").getall():
        decoded = unquote(href)
        for pattern in (_CID, _MGS):
            for token in pattern.findall(decoded):
                found.add(canonical_number(token))
    return frozenset(found)


def parse_actress_page(text: str) -> list[ListedWork]:
    """女优页 → 列出的作品. 带外链品番的是「おすすめ」卡片; 同一作品的标题 / 发售日 / 片商 / 出演者取自作品一览表."""
    html = Selector(text=text)
    table: dict[str, ListedWork] = {}
    for row in html.xpath('//table[contains(@class,"tbllist") and contains(@class,"av")]//tr[td]'):
        href = extract_text(row, './/h3[contains(@class,"ttl")]/a/@href', ".//a[contains(@href,'av')]/@href")
        if not href or not _WORK_HREF.search(href):
            continue
        casts = row.xpath('.//p[contains(@class,"cast")]')
        names = tuple(n.strip() for n in casts[0].xpath(".//a/text()").getall() if n.strip()) if casts else ()
        maker_text = " ".join(casts[1].xpath("string(.)").get("").split()) if len(casts) > 1 else ""
        maker, _, label = (part.strip() for part in maker_text.partition("/"))
        date = _normalize_date(" ".join(row.xpath("./td[last()-1]//text()").getall()))
        table[href] = ListedWork(
            href=href,
            title=extract_text(row, './/h3[contains(@class,"ttl")]/a/text()') or "",
            release=date,
            cast=names,
            maker=maker or None,
            label=label or None,
        )
    works: list[ListedWork] = []
    for card in html.xpath('//div[contains(@class,"video-item")]'):
        href = extract_text(card, './/h4[contains(@class,"video-title")]/a/@href', ".//a[contains(@href,'av')]/@href")
        if not href or not _WORK_HREF.search(href):
            continue
        base = table.get(href, ListedWork(href=href))
        works.append(
            ListedWork(
                href=href,
                numbers=_card_numbers(card),
                title=base.title or extract_text(card, './/h4[contains(@class,"video-title")]/a/text()') or "",
                release=base.release,
                cast=base.cast,
                maker=base.maker,
                label=base.label,
            )
        )
    return works


def find_listed(works: list[ListedWork], number: str) -> ListedWork | None:
    """列表里外链品番与本番号 (规范化后) 相等的作品."""
    wanted = canonical_number(number)
    return next((w for w in works if wanted in w.numbers), None)


def _row_value(table: Selector, label: str) -> Selector | None:
    row = table.xpath(f'.//tr[td[1][normalize-space()="{label}"]]/td[2]')
    return row[0] if row else None


def _actors_of(cell: Selector | None) -> list[FilmActor]:
    if cell is None:
        return []
    out: list[FilmActor] = []
    for link in cell.xpath(".//a"):
        name = (link.xpath("string(.)").get() or "").strip()
        if not name:
            continue
        # 只有 actress<数字>.html 的链接是女优 (性别未知, 交给别的来源借); 男优页 (actor<数字>.html) 等其它链接丢掉.
        if _ACTRESS_HREF.search(link.xpath("@href").get("")) is None:
            continue
        out.append(FilmActor(name=name, gender=ActorGender.UNKNOWN))
    return out


def parse_work_page(text: str, url: str) -> MediaMetadata | None:
    """作品页 → 元数据; 没有作品信息表或品番时返回 ``None`` (品番与查询番号是否相符由调用方核对)."""
    html = Selector(text=text)
    table = html.xpath('//table[contains(@class,"prof-table")]')
    if not table:
        return None
    table = table[0]
    number_cell = _row_value(table, "品番")
    number = " ".join((number_cell.xpath("string(.)").get() or "").replace("📋", "").split()) if number_cell else ""
    number = re.sub(r"Copied!?", "", number).strip()
    if not number:
        return None
    title_cell = _row_value(table, "作品名")
    title = " ".join(title_cell.xpath("string(.)").get("").split()) if title_cell else ""
    release_cell = _row_value(table, "発売日")
    release = _normalize_date(release_cell.xpath("string(.)").get("")) if release_cell else None
    makers = _row_value(table, "メーカー/レーベル")
    maker = label = None
    if makers is not None:
        maker = (makers.xpath('.//a[contains(@href,"maker=")]/text()').get() or "").strip() or None
        label = (makers.xpath('.//a[contains(@href,"label=")]/text()').get() or "").strip() or None
    runtime_cell = _row_value(table, "収録時間")
    runtime_match = _RUNTIME.search(runtime_cell.xpath("string(.)").get("")) if runtime_cell else None
    director_cell = _row_value(table, "監督")
    directors = [d.strip() for d in director_cell.xpath(".//a/text()").getall() if d.strip()] if director_cell else []
    plot = " ".join(html.xpath('//p[contains(@class,"wiki")]//text()').getall()).strip()
    # 站点自动生成的结尾句 (「…、品番XXXで楽しむ。」) 不是作品介绍.
    plot = _TEMPLATE_SENTENCE.sub("", plot).strip()
    return MediaMetadata(
        number=number.upper(),
        title=title or None,
        actors=_actors_of(_row_value(table, "出演者")),
        studio=maker,
        publisher=label,
        release=release,
        release_physical=release,
        runtime=int(runtime_match.group(1)) if runtime_match else None,
        directors=directors,
        plot=plot or None,
        source_url=url,
    )


@dataclass
class _Budget:
    total: int
    used: int = field(default=0)
    reused: bool = field(default=False)
    """(fork) 有一个「没找到」的结论靠留存页 / 缓存页得出; 最终只有这部片完全没发请求 (``used == 0``) 才记 ``not_found_reused``."""
    releases: tuple[str | None, ...] = field(default=())
    """(fork) 本片的发售日 (参照里的 release / release_digital / release_physical), 新片不拿旧页判未命中."""

    @property
    def left(self) -> bool:
        return self.used < self.total

    def spend(self) -> None:
        self.used += 1


class MinnanoFilmCrawler(Crawler):
    """兜底来源: 不进字段链, 只在第三段由引擎按需请求, 结果还要过身份核对才补空字段."""

    def __init__(self, client: HttpClient, config: SiteConfig | None = None, *, reuse: MinnanoReuse | None = None):
        super().__init__(client, config)
        self._reuse = reuse  # (fork) 已抓过的演员页复用; ``None`` = 关闭, 走原来的流程

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.MINNANO_FILM,
            base_url="https://www.minnano-av.com",
            # 站点用 JS 注入年龄确认弹层, 仅在缺 cookie 时出现; 预置后页面不再被拦截判定命中 (与演员资料来源一致).
            cookies={"age_verified": "1"},
            traits=frozenset({SourceTrait.RESCUE}),
            rescue_fields=_FIELDS,
            needs_browser=False,
        )

    def _names(self, query: SearchQuery) -> list[str]:
        reference = query.partial_result
        if reference is None:
            return []
        actors = [a for a in reference.actors if a.name]
        # 只拿非男优名字去 search_scope=actress 搜索: 男优名在女优检索里没有意义, 还会撞同名女优.
        return list(dict.fromkeys(a.name for a in actors if a.gender != ActorGender.MALE))

    @override
    def accepts(self, query: SearchQuery) -> bool:
        """只在参照有演员名时请求 (经演员名找作品)."""
        if query.content_type not in (None, ContentType.CENSORED):
            return False
        return bool(self._names(query)) and "-" in canonical_number(query.number)

    @override
    async def fetch(self, query: SearchQuery, options: FetchOptions | None = None) -> MediaMetadata | None:
        # 只截作品详情页 (``_by_actress`` 里取 work_url 那一次); 女优检索页与女优页不存 (D1 = a).
        budget = _Budget(MAX_REQUESTS)
        reference = query.partial_result
        if reference is not None:  # (fork)
            budget.releases = (reference.release, reference.release_digital, reference.release_physical)
        actress = MinnanoActorCrawler(self.client, self.config)
        for name in self._names(query):
            if not budget.left:
                break
            found = await self._by_actress(query.number, name, actress, budget)
            if found is not None:
                return found
        # (fork) 靠留存页 / 缓存页判的未命中, 第一层 fetch_attempts 的 reason 记 ``not_found_reused`` (兜底报告里照旧算 NOT_FOUND)
        raise SourceError(
            FailureReason.NOT_FOUND, detail=REUSED_MISS_DETAIL if budget.reused and budget.used == 0 else query.number
        )

    @override
    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        return None

    @override
    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        return None

    async def _get(self, url: str, budget: _Budget) -> str | None:
        """取一页; 404 返回 ``None``. 每次扣一次请求额度; 遇盾等其它失败照客户端的机制处理后向上抛."""
        budget.spend()
        try:
            return await get_minnano_page(self.client, url, self.cookies)  # (fork)
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise

    async def _by_actress(
        self, number: str, name: str, actress: MinnanoActorCrawler, budget: _Budget
    ) -> MediaMetadata | None:
        reuse = self._reuse
        if reuse is not None and reuse.enabled:  # (fork) 库里已记有这位演员的演员页: 先用留存页 / 已知网址, 不搜索
            known = await reuse.known(name)
            if known:
                handled, found = await self._by_known(number, known, budget, reuse)
                if handled:
                    return found
        if not budget.left:  # (fork) 前面的演员已用完额度
            return None
        search_url = actress._search_url(name)
        text = await self._get(search_url, budget)
        if text is None:
            return None
        html = Selector(text=text)
        if html.css("div.act-profile").get():
            # 精确命中时站点直接给演员页.
            candidates = [extract_text(html, '//link[@rel="canonical"]/@href') or search_url]
            pages: dict[str, str] = {candidates[0]: text}
        else:
            candidates = actress.search_hits(html, name)
            pages = {}
        for url in candidates:
            page_text = pages.get(url)
            if page_text is None:
                if not budget.left:
                    break
                page_text = await self._get(url, budget)
            if page_text is None:
                continue
            listed = find_listed(parse_actress_page(page_text), number)
            if listed is None:
                continue
            found = await self._from_listed(number, url, listed, budget)
            if found is not None:
                return found
        return None

    async def _by_known(
        self, number: str, known: list[KnownActress], budget: _Budget, reuse: MinnanoReuse
    ) -> tuple[bool, MediaMetadata | None]:
        """(fork) 用库里已知 (身份判定通过) 的演员页判断本番号. 返回 ``(是否已得出结论, 结果)``; 没有结论时调用方走原来的搜索流程.

        页面来源依次: 有效期内的留存页 / 缓存页 (不发请求) → 实时取演员页 (跳过搜索). 留存页在有效期内、有 ``div.act-profile``、
        列表里没有这部片 = 直接未命中, 0 次请求 (0 张作品卡片的演员页也是有效页); 有 = 只取作品页. 片的发售日不早于页面观测时刻 − 7 天时
        不拿旧页下结论, 改取实时页. 页面不是演员页 (没有 ``div.act-profile``) / 404 / 额度用完 = 没取到, 不下结论."""
        concluded = False
        for item in known:
            works: list[ListedWork] | None = None
            reused = False
            page = await reuse.stored_page(item)
            if (
                page is not None
                and is_profile_page(page.text)
                and not too_new_for_page(budget.releases, page.observed_at)
            ):
                works = parse_actress_page(page.text)
                reused = True
            if works is None:  # 没有可用的留存页: 只取演员页 (跳过搜索)
                if not budget.left:
                    continue
                text = await self._get(item.url, budget)
                if text is None or not is_profile_page(text):
                    continue
                reuse.remember(item.url, text)
                works = parse_actress_page(text)
            listed = find_listed(works, number)
            if reused:
                reuse.note_page_reuse(url=item.url, number=number, found=listed is not None)
                if listed is None:
                    budget.reused = True
            else:
                reuse.note_url_reuse(url=item.url, number=number)
            concluded = True
            if listed is None:
                continue
            found = await self._from_listed(number, item.url, listed, budget)
            if found is not None:
                if (
                    reused and page is not None
                ):  # 结论依据是留存的演员页, 没有发请求: 把它的原文放进截取 (列表兜底时它是这份快照唯一的依据)
                    with capture_detail():  # 详情页面并入外层 (搜索阶段的截取不算这部片的原文)
                        record_source_page(
                            method="GET",
                            url=item.url,
                            body=page.text.encode("utf-8"),
                            content_type="text/html; charset=utf-8",
                            origin_kind="reuse",
                            origin_detail={"reused": "stored_page"},
                            fetched_at=page.observed_at,
                        )
                return True, found
        return concluded, None

    async def _from_listed(self, number: str, url: str, listed: ListedWork, budget: _Budget) -> MediaMetadata | None:
        """女优页的列表里有这部片: 取作品页并核对品番; 品番对不上返回 ``None`` (试下一个候选), 取不到作品页就用列表上的信息."""
        work_url = urljoin(url, listed.href)
        if budget.left:
            with capture_detail() as capture:
                try:
                    work_text = await self._get(work_url, budget)
                except SourceError as exc:  # (fork) 作品页认不出: 照取不到处理, 用女优页上的列表信息
                    if exc.detail != UNRECOGNIZED_PAGE:
                        raise
                    work_text = None
            parsed = parse_work_page(work_text, work_url) if work_text is not None else None
            if parsed is not None:
                if canonical_number(parsed.number) != canonical_number(number):
                    discard_captured(capture.pages)
                    return None
                return parsed
            discard_captured(capture.pages)
        # 作品页取不到 / 额度用完: 用女优页上的列表信息 (已由外链品番核对过).
        return MediaMetadata(
            number=number.upper(),
            title=listed.title or None,
            actors=[FilmActor(name=n, gender=ActorGender.UNKNOWN) for n in listed.cast],
            studio=listed.maker,
            publisher=listed.label,
            release=listed.release,
            release_physical=listed.release,
            source_url=work_url,
        )
