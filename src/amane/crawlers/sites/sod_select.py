"""SOD select 官网 sod-select.com (ソフトオンデマンド公式配信站).

给「打码还原」提供片商自己写的标题与简介原文 (片商官网级证据, 见 ``aggregate/unmask.py``). 旧的 SOD 商品站 ``ec.sod.co.jp`` 已下线
(2026-12-18 实测: 该域名在公共 DNS 里没有 A / AAAA 记录, 经三个出口都是连接被重置), 企业站 ``www.sod.co.jp`` 的商品页只有指向
FANZA / MGS 的链接、没有简介, 且只能看最新一天的新作列表, 都不能按番号取; SOD select 是 SOD 系 (SODクリエイト与旗下厂牌, 另含 RADIX
等) 的自营配信站, 详情页有品番、片商、系列、出演者、简介, 且不需要登录 / 年龄确认 cookie (年龄确认是页面里的前端弹层, 正文在 HTML 里).

检索: 站内搜索是 ``/show/<关键词>`` (关键词按标题 / 标签 / 品番分词匹配, 排序不保证精确项在前), 返回每页 10 条的商品卡片, 卡片上有片名、
没有品番. 因此取候选的详情页 ``/video/<站内 id>/``, 逐个核对页面自报的品番 (``prefix_digits`` 口径, 同一部才收), 同一部有「【特典版】」
(品番带字母后缀, 如 ``START-511-V``) 与普通版两条时优先普通版, 只有特典版时取特典版 (番号去掉后缀). 找不到对得上的 → 未命中 (不算来源失败).

**先按片名搜**: 按番号搜时站方把番号拆成词分别匹配, 要找的那部常排不进前几条; 用片名搜排第一. 所以本来源在第二段执行
(``NEEDS_PARTIAL``), 拿前面来源的片名当关键词, 只取卡片片名与它足够像的几条详情页. 没有片名、片名太短或按片名没对上时退回按番号搜;
有参照片名时番号搜索的候选也按同一相似度筛.

字段: 标题 ``h1 .ttl_inner_videotitle``, 简介 ``div.slide_comment_omitted p``, 信息表 (メーカー / 収録時間 / 監督 / シリーズ / 出演者 / 品番 / タグ),
封面 ``og:image``. **不写发售日**: 页面上的「出品日」是上架到 SOD select 的日期, 不是这部片的发售日. 不写剧照 (不改主路由的剧照顺序).
标题与简介里的「●」「〇」等打码字原样保留 (这正是还原要比对的原文; 该站简介自己也会写「女の〇」之类的伏字).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, OrderedDict
from urllib.parse import quote

from parsel import Selector

from ...enums import SiteName
from ...plugins.models import SourceTrait
from ..base import Crawler, CrawlerProfile
from ..models import FetchOptions, MediaMetadata, SearchQuery, film_actors
from ..parsing import extract_all_texts, extract_text, prefix_digits

#: SOD 系番号前缀 (大写字母部分). **手工整理, 不是离线导出表**: 来源是 www.sod.co.jp 首页 / 新作页列出的 SOD 系作品 (2026-12-18) 与
#: SOD select 详情页自报的品番; 漏掉的前缀用户经站点设置 ``extra_number_prefixes`` 补. 新增前缀只增不删.
SOD_SELECT_PREFIXES: frozenset[str] = frozenset(
    {
        # SODクリエイト 主要厂牌
        "SDDE", "SDMU", "SDNM", "SDMM", "SDMF", "SDJS", "SDAB", "SDFK", "SDHS", "SDAM", "SDDM", "SDMT", "SDEN", "SDNT",
        "SDTH", "SDGM", "SDRB", "SDMS", "SDAD", "SDDL", "SDFE", "SDCM", "SDHD",
        "START", "STARS", "SODS", "SVDVD", "SVVRT", "DANDY", "DRPT", "HBAD", "IENF", "MIST", "MURIKURI", "NAMH", "NHDTC",
        "OKK", "RCTD", "SGKI", "SW", "KUSU",
        # 旗下其它厂牌
        "GUN",
        # (fork) 片库里片商为 SOD Create 的番号前缀
        "STAR", "MOGI", "MMGH", "SDMUA", "MSFH", "SUWK",
    }
)  # fmt: skip

_NUMBER = re.compile(r"^([A-Za-z]+)[\s_-]*(\d+)$")
#: 站点品番的数字至少 3 位 (``SDNM-534``).
_DIGITS = 3
#: 检索结果里最多核对几条候选 (每条一次详情页请求).
_MAX_CANDIDATES = 5
#: 已取回、等 ``_scrape`` 来取的详情页最多留几份 (超出丢最早的; 搜索到了却没有被取走的页面不会无限累积).
_PAGE_CACHE_SIZE = 32
_VIDEO_ID = re.compile(r"sod-select\.com/video/(\d+)/")
_CLOCK = re.compile(r"^(\d+):(\d{2}):(\d{2})$")
_BONUS = "特典版"
#: (fork) 按片名检索: 关键词最多取多少字; 归一化后少于多少字不用片名; 卡片片名与参照片名至少多像; 最多核对几条.
_TERMS_LENGTH = 30
_MIN_TITLE_LENGTH = 4
_TITLE_SIMILARITY = 0.6
#: (fork) 截短的片名 (带「…」) 是全名的一部分时直接算同一个; 短的那个至少这么多字.
_MIN_CONTAINED_LENGTH = 8
_MAX_TITLE_CANDIDATES = 3
_MASKS = frozenset("●○〇◯")
#: 特典版的品番是普通版加字母后缀 (``START-511`` / ``START-511-V``).
_EDITION_SUFFIX = re.compile(r"^(.*\d)-[A-Z]{1,3}$")


def page_number(number: str) -> str | None:
    """番号 → 站内写法 (大写, 带横杠, 数字补到 3 位); 形态不符返回 None."""
    match = _NUMBER.match(number.strip())
    if match is None:
        return None
    return f"{match.group(1).upper()}-{match.group(2).zfill(_DIGITS)}"


def candidate_ids(html: str) -> list[str]:
    """检索结果页 → 详情页站内 id (去重保序, 最多 ``_MAX_CANDIDATES`` 个)."""
    return list(dict.fromkeys(_VIDEO_ID.findall(html)))[:_MAX_CANDIDATES]


def _words(text: str) -> str:
    """(fork) 打码字、括号、标点、符号换成空格, 连续空白并成一个."""
    kept = (" " if c in _MASKS or unicodedata.category(c)[0] in "PSZC" else c for c in text)
    return " ".join("".join(kept).split())


def _title_key(title: str) -> str:
    """(fork) 比较片名用: NFKC、小写, 去掉标点空白与打码字."""
    return _words(unicodedata.normalize("NFKC", title)).replace(" ", "").casefold()


def _similarity(a: str, b: str) -> float:
    """(fork) 两个归一化片名的相似度: 够长的一方整个出现在另一方里 (别的来源给的片名常是截短的) 记 1, 否则取二字组 Dice."""
    short, long = sorted((a, b), key=len)
    if len(short) >= _MIN_CONTAINED_LENGTH and short in long:
        return 1.0
    x = Counter(a[i : i + 2] for i in range(len(a) - 1))
    y = Counter(b[i : i + 2] for i in range(len(b) - 1))
    total = x.total() + y.total()
    return 2 * (x & y).total() / total if total else 0.0


def title_candidates(html: str, reference: str) -> list[tuple[float, str]]:
    """(fork) 检索结果页里片名与参照片名 (已归一化) 够像的卡片: (相似度, 站内 id), 保持页面顺序, 同一 id 只留一条."""
    found: dict[str, float] = {}
    for heading in Selector(text=html).xpath('//h2[contains(@class, "videotitle")]'):
        link = _VIDEO_ID.search(heading.xpath("./parent::a/@href").get() or "")
        title = heading.xpath("./@title").get() or "".join(heading.xpath(".//text()").getall())
        if link is None:
            continue
        score = _similarity(reference, _title_key(title))
        if score >= _TITLE_SIMILARITY:
            found.setdefault(link.group(1), score)
    return [(score, video_id) for video_id, score in found.items()]


def _row(label: str) -> str:
    """信息表 ``<th>标签</th><td>值</td>`` 的 ``td`` 路径."""
    return f'//div[contains(@class, "video_detail_info")]//th[normalize-space()="{label}"]/following-sibling::td[1]'


def _cell(html: Selector, label: str) -> str:
    """信息表某一行的纯文本 (单元格里的文本节点拼起来再去首尾空白)."""
    return "".join(html.xpath(f"{_row(label)}//text()").getall()).strip()


def _minutes(clock: str) -> int | None:
    match = _CLOCK.match(clock.strip())
    if match is None:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups())
    return hours * 60 + minutes + (1 if seconds >= 30 else 0)


class SodSelectCrawler(Crawler):
    def __init__(self, client, config=None) -> None:
        super().__init__(client, config=config)
        # 检索时已取回的详情页, 交给紧随其后的 ``_scrape`` 用 (省掉重复请求); 取走即删.
        self._pages: OrderedDict[str, str] = OrderedDict()

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.SOD_SELECT,
            studio_official=True,
            base_url="https://sod-select.com",
            number_prefixes=SOD_SELECT_PREFIXES,
            traits=frozenset({SourceTrait.NEEDS_PARTIAL}),  # (fork) 第二段: 要前面来源的片名
        )

    def _keep(self, url: str, text: str) -> None:
        self._pages[url] = text
        while len(self._pages) > _PAGE_CACHE_SIZE:
            self._pages.popitem(last=False)

    def _detail_url(self, video_id: str) -> str:
        return f"{self.base_url}/video/{video_id}/"

    async def _search(self, query: SearchQuery, options: FetchOptions | None = None) -> str | None:
        number = page_number(query.number)
        if number is None:
            return None
        wanted = prefix_digits(number)
        title = (query.partial_result.title if query.partial_result else None) or ""
        reference = _title_key(title)
        if len(reference) < _MIN_TITLE_LENGTH:
            reference = ""
        checked: set[str] = set()
        if reference:
            ranked = sorted(
                title_candidates(await self._listing(_words(title)[:_TERMS_LENGTH].strip()), reference),
                key=lambda item: item[0],
                reverse=True,
            )
            ids = [video_id for _, video_id in ranked[:_MAX_TITLE_CANDIDATES]]
            checked.update(ids)
            if found := await self._match(ids, wanted):
                return found
        listing = await self._listing(number)
        if reference:
            ids = [video_id for _, video_id in title_candidates(listing, reference)][:_MAX_CANDIDATES]
        else:
            ids = candidate_ids(listing)
        return await self._match([video_id for video_id in ids if video_id not in checked], wanted)

    async def _listing(self, keyword: str) -> str:
        return await self.client.get_text(f"{self.base_url}/show/{quote(keyword, safe='')}")

    async def _match(self, video_ids: list[str], wanted: tuple[str, int] | None) -> str | None:
        """逐个取详情页核对品番; 命中返回详情页地址并把页面留给 ``_scrape``."""
        fallback: tuple[str, str] | None = None
        for video_id in video_ids:
            url = self._detail_url(video_id)
            text = await self.client.get_text(url)
            found = _page_number(Selector(text=text))
            if found is None or prefix_digits(_base_number(found)) != wanted:
                continue
            title = extract_text(Selector(text=text), "//h1//span[@class='ttl_inner_videotitle']/text()")
            if _BONUS not in title and _base_number(found) == found:
                self._keep(url, text)
                return url
            if fallback is None:
                fallback = (url, text)
        if fallback is None:
            return None
        self._keep(*fallback)
        return fallback[0]

    async def _scrape(self, url: str, options: FetchOptions | None = None) -> MediaMetadata | None:
        text = self._pages.pop(url, None)
        if text is None:
            text = await self.client.get_text(url)
        html = Selector(text=text)

        title = extract_text(html, "//h1//span[@class='ttl_inner_videotitle']/text()")
        found = _page_number(html)
        if not title or found is None:
            return None
        number = _base_number(found)  # 特典版的字母后缀不进番号 (版次由片名的「【特典版】」体现)
        cover = extract_text(html, '//meta[@property="og:image"]/@content')
        plot = "\n".join(extract_all_texts(html, '//div[@class="slide_comment_omitted"]//p//text()'))
        series = extract_text(html, f"{_row('シリーズ')}//a/text()")

        return MediaMetadata(
            number=number,
            title=title,
            actors=film_actors(extract_all_texts(html, f"{_row('出演者')}//a/text()")),
            studio=extract_text(html, f"{_row('メーカー')}//a/text()") or None,
            runtime=_minutes(_cell(html, "収録時間")),
            series=series or None,
            tags=list(dict.fromkeys(extract_all_texts(html, f"{_row('タグ')}//a/text()"))),
            directors=extract_all_texts(html, f"{_row('監督')}//a/text()"),
            plot=plot or None,
            thumb_urls=[cover] if cover else [],
            source_url=url,
        )


def _base_number(number: str) -> str:
    """去掉特典版的字母后缀 (``START-511-V`` → ``START-511``); 没有后缀原样返回."""
    match = _EDITION_SUFFIX.match(number)
    return match.group(1) if match else number


def _page_number(html: Selector) -> str | None:
    """详情页自报的品番 (大写); 缺失为 None."""
    return _cell(html, "品番").upper() or None
