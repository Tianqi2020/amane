"""演员名字行: 名字后面跟一到多个括号组, 最右边一组是读音, 其余是注记.

读音写作「假名 / 罗马字」并作为别名; 注记多为名字来源站点 (如 ``相川美羽(tenshigao)``)
或年龄 (``ななせ 23歳``), 不进别名, 角括号组 (``【DTI系】``) 同样按注记处理. 站点名也会被
填进读音的位置, 用同页标签行 (演员所属站点与系列) 比对后丢弃.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from parsel import Selector

from amane.enums import ActorGender, SiteName
from amane.net.connectivity import ConnectivityOutcome
from amane.net.errors import FailureReason, SourceError
from amane.net.original_route import challenged_on_node, original_route
from amane.parsing import split_actor_aliases
from amane.parsing.actor_name import normalize_actor_name
from amane.parsing.alias_clean import clean_actor_alias, is_common_word
from amane.plugins.models import SourceCapability
from amane.utils.dates import normalize_calendar_date

from ...archive import COOLDOWN_DEFAULT, COOLDOWN_MAX
from ...base import CrawlerProfile
from ...host_gate import MINNANO_HOST, MINNANO_INTERVAL, gate_for, one_visit, paced
from ...http import HttpClient, capture_detail, captured_mark, discard_captured, drop_captured_since
from ...parsing import extract_text, is_same_name, normalize_name
from ..base import ActorCrawler
from ..minnano_overview import parse_minnano_overview  # (fork)
from ..models import ActorMetadata

# 名字后面可能有多个括号组; 从右往左剥, 圆括号组里只有最右边一组是读音, 其余与角括号组都是注记.
_TRAILING_GROUP_RE = re.compile(
    r"^(?P<head>.*?)\s*(?:[（(]\s*(?P<parenthesis>[^（）()【】]*?)\s*[）)]|【\s*(?P<angle>[^【】]*?)\s*】)\s*$"
)
# 年龄直接写在名字后 (``ななせ 23歳(ソープ嬢)``), 不是名字的一部分.
_TRAILING_AGE_RE = re.compile(r"\s*\d{1,2}\s*[歳才]\s*$")
# 读音只由假名或拉丁字母构成; 站点名、系列名常带汉字或数字.
_READING_RE = re.compile(r"^(?:[ぁ-んァ-ヶー・\s]+|[A-Za-z0-9][A-Za-z0-9 .'\-]*)$")
_READING_SEPARATOR_RE = re.compile(r"[/／]")
# (fork) 「別名」行混着作品名与素人片的出演称呼: 日文写法中间有空格的 (「設楽りさ 東京恋人」「美人妻 昼下がりの… なみさん」) 不是艺名.
# 空格在入库归一 (``normalize_actor_name``) 时会被收掉, 之后就分不出来, 只能在解析时认; 标点、编号、长度那几类由
# ``parsing/alias_clean.py`` 统一挡. 拉丁字母写法 (``Nanako Asahina`` ``Miu Aikawa 2世``)、「姓 名」空格分开的写法
# (``山村 れい``; 姓三字以内, 四字的只认全汉字 ``勅使河原 ゆう``, 否则「設楽りさ 東京恋人」就分不开) 与片假名「名 姓」
# (``ジェシカ キザキ``) 不算.
_LATIN_NAME_RE = re.compile(r"^[A-Za-zÀ-ɏ][A-Za-zÀ-ɏ .'\-]*(?:\s*\d+世)?$")
# 空格分开的纯假名 (``あいかわ ゆら`` 这类读音) 不受 3 字限制: 姓或名各最多 6 个假名.
_SPACED_NAME_RE = re.compile(
    r"^(?:[^\s\d]{1,3}|[\u4e00-\u9fff々]{4})\s+[^\s\d]{1,4}$|^[\u3040-\u30ffー]{1,6}\s+[\u3040-\u30ffー]{1,6}$"
)
_KATAKANA_WORDS_RE = re.compile(r"^[ァ-ヶー・]+(?:\s+[ァ-ヶー・]+)+$")
# T/B/W/H 缺值时标号仍留在行内, 逐项取值: 整行匹配会让一个空位带走其余各项.
_FIGURE_RE = re.compile(r"(?<![A-Za-z])(?P<key>[TBWH])\s*(?P<value>\d+)", re.IGNORECASE)
_CUP_RE = re.compile(r"([A-Z]+)カップ", re.IGNORECASE)
_ACTRESS_HREF_RE = re.compile(r"actress\d+\.html", re.IGNORECASE)
_WORK_DATE_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})$")
_MAX_TITLES = 100
_THUMBNAIL_PATH = "/p_actress_125_125/"


# (fork) 正常页面的标记: 站名在页头、标题与页脚的固定模板里, 搜索无结果页也有; 其余是演员页 / 列表 / 作品页的结构.
_REAL_PAGE_MARKERS = ("みんなのAV", "act-profile", "tbllist", "prof-table")


UNRECOGNIZED_PAGE = "challenge_page"
"""(fork) 认不出页面时 ``SourceError.detail``."""


def is_minnano_page(text: str) -> bool:
    """(fork) 是站点的正常页面; 认不出的 200 页 (质询页等) 不能当「站内没有」."""
    return any(marker in text for marker in _REAL_PAGE_MARKERS)


async def get_minnano_page(client: HttpClient, url: str, cookies: dict[str, str] | None) -> str:
    """(fork) 按主机门取一页. Surfshark 节点取到认不出的页面时停用该节点, 回原线路重取; 仍认不出就抛错, 不当「站内没有」.

    接连两个不同网址在原线路上都认不出 (中间没有正常页面) 才按被拦冷却主机门. 抛 ``EMPTY_RESPONSE``: 重试受次数上限约束,
    个别固定认不出的页面不会被一直重试 (``rate_limited`` 不受上限)."""

    async def once() -> str:
        return await paced(client, MINNANO_HOST, MINNANO_INTERVAL, lambda: client.get_html(url, cookies=cookies))

    mark = captured_mark()
    text = await once()
    if not is_minnano_page(text) and challenged_on_node(MINNANO_HOST):
        drop_captured_since(mark)
        with original_route():
            text = await once()
    gate = gate_for(client, MINNANO_HOST)
    if is_minnano_page(text):
        gate.odd_url = None
        return text
    drop_captured_since(mark)
    if gate.odd_url is not None and gate.odd_url != url:
        gate.odd_url = None
        gate.cool_down(
            min(
                COOLDOWN_DEFAULT,
                COOLDOWN_MAX,
            )
        )
    else:
        gate.odd_url = url
    raise SourceError(FailureReason.EMPTY_RESPONSE, url=url, detail=UNRECOGNIZED_PAGE)


def is_minnano_thumbnail(url: str) -> bool:
    """(fork) 是 minnano 主机上的 125px 缩略图 (``/p_actress_125_125/…``): 站点只给这一档, 同一位演员别的来源有图时不必先下载它."""
    parts = urlsplit(url)
    return (parts.hostname or "").lower() == MINNANO_HOST and _THUMBNAIL_PATH in parts.path


class MinnanoActorCrawler(ActorCrawler):
    accepts_known_url = True  # (fork) 库里已记有演员页网址时跳过搜索 (``handlers/actor_scrape.py``)

    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.MINNANO,
            base_url="https://www.minnano-av.com",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
            # 站点用 JS 注入年龄确认弹层, 仅在缺 cookie 时出现; 预置后页面不再被拦截判定命中.
            cookies={"age_verified": "1"},
        )

    @asynccontextmanager
    async def visit(self) -> AsyncGenerator[None]:
        """(fork) 一位演员要取一到几页 (演员页加作品表翻页): 一位取完再取下一位. 轮着取时几十位都停在半路, 程序一重启已取的页全部白取."""
        async with one_visit(self.client, MINNANO_HOST):
            yield

    async def _search(self, name: str) -> str | None:
        # (fork)
        return (await self._search_page(name))[0]

    async def _search_page(self, name: str) -> tuple[str | None, str | None]:
        """搜索 → ``(演员页网址, 演员页原文)``. 精确命中时站点直接给演员页 (搜索请求的应答就是演员页), 原文随网址一并返回, 调用方不必
        再取一次; 否则原文为 ``None``."""
        search_url = self._search_url(name)
        # 与按作品查的 minnano_film 来源同一主机: 经主机门合计限速.
        # (fork)
        text = await get_minnano_page(self.client, search_url, self.cookies)
        html = Selector(text=text)

        # 精确命中时常 302 到详情页; 跟随重定向后 HTML 已是详情.
        if html.css("div.act-profile").get():
            detail = extract_text(html, '//link[@rel="canonical"]/@href') or extract_text(
                html, '//meta[@property="og:url"]/@content'
            )
            if not detail:
                # 未命中则从头像路径回退.
                img = extract_text(html, '//div[contains(@class,"thumb")]//img[contains(@src,"p_actress")]/@src')
                m = re.search(r"/(\d+)\.jpg", img) if img else None
                detail = f"{self.base_url}/actress{m.group(1)}.html" if m else None
            return detail, (text if detail else None)

        return self._pick_search_hit(html, name), None

    async def _fetch(self, name: str) -> ActorMetadata | None:
        # (fork) 搜索精确命中时应答本身就是演员页: 直接解析, 不再取第二次. 搜索请求放进 ``capture_detail()``: 精确命中就保留这条真实
        # 记录 (网址是搜索地址, 状态码 / 终址 / 渲染标记按实际值), 不是精确命中 (搜索结果列表) 或没找到就撤掉
        with capture_detail() as search_capture:
            url, text = await self._search_page(name)
        if text is None:
            discard_captured(search_capture.pages)
            if not url:
                return None
            return await self._scrape(url)
        return parse_minnano_detail(text, page_url=url or "", base_url=self.base_url)

    def _search_url(self, name: str) -> str:
        return f"{self.base_url}/search_result.php?search_scope=actress&search_word={quote(name)}&search=Go"

    async def check_connectivity(self) -> ConnectivityOutcome:
        """探测检索入口: 首页可达不代表 ``search_result.php`` 可达, 后者处于挑战保护."""
        return await self.client.check(self._search_url("あ"), cookies=self.cookies)

    def _pick_search_hit(self, html: Selector, name: str) -> str | None:
        """行标题与查找名 (去掉注记括号后) 相等才算命中; 确认不了返回 None."""
        # (fork)
        hits = self.search_hits(html, name)
        return hits[0] if hits else None

    def search_hits(self, html: Selector, name: str) -> list[str]:
        """搜索结果里行标题与查找名 (去掉注记括号后) 相等的全部演员页地址, 按页面顺序 (同名多人时不止一个)."""
        if not name.strip():
            # (fork)
            return []
        out: list[str] = []
        rows = html.xpath('//table[contains(@class,"tbllist") and contains(@class,"actress")]//tr[td]')
        for row in rows:
            title = extract_text(row, './/h2[contains(@class,"ttl")]/a/text()')
            href = extract_text(row, './/h2[contains(@class,"ttl")]/a/@href')
            if not title or not href or not _ACTRESS_HREF_RE.search(href):
                continue
            if is_same_name(_strip_annotations(title), name):
                # (fork)
                url = urljoin(self.base_url + "/", href.split("?", 1)[0])
                if url not in out:
                    out.append(url)
        return out

    async def _scrape(self, url: str) -> ActorMetadata | None:
        # (fork) 演员页原文交给调用方的收集器 (``collect_details``), 存进第一层: 兜底来源 minnano_film 之后复用它, 不再重抓
        with capture_detail():
            text = await get_minnano_page(self.client, url, self.cookies)
        first = parse_minnano_detail(text, page_url=url, base_url=self.base_url)

        async def load(page: str) -> str:
            return await get_minnano_page(self.client, page, self.cookies)

        return await self._more_film_pages(
            first,
            text,
            url,
            next_xpath='(//div[contains(@class,"pagination")]//a[normalize-space()="次へ"]/@href)[1]',
            load=load,
            parse=lambda body, page: parse_minnano_detail(body, page_url=page, base_url=self.base_url),
        )


def _alias_rows(profile: Selector, tags: frozenset[str]) -> list[tuple[str, list[str], bool]]:
    """演员页「別名」行: ``(别名, 读音, 是不是作品名)`` (作品名的判定见 ``_is_work_title``)."""
    out: list[tuple[str, list[str], bool]] = []
    for row in profile.xpath('.//tr[td/span[normalize-space()="別名"]]'):
        raw_alias = extract_text(row, "string(./td/p)") or ""
        alias_name, alias_readings = _parse_name_line(raw_alias.strip(), tags)
        work_title = bool(alias_name) and (
            _is_work_title(alias_name) or any(_is_phrase_around(alias_name, reading) for reading in alias_readings)
        )
        out.append((alias_name, alias_readings, work_title))
    return out


def minnano_work_title_aliases(html_text: str) -> frozenset[str]:
    """(fork) 演员页「別名」行里判为作品名 / 出演称呼而不收的写法 (按 ``normalize_actor_name`` 归一).

    给存量清理比对用 (``handlers/actor_alias_clean.py``): 入库与快照里空格已被归一收掉, 「中间有空格」只能从留存的原页认.
    只给行的正文, **不给读音**: 解析新页时作品名行连读音一起不收 (宁可少收), 删库里已有的行则宁可少删 —— 作品名行的读音
    多半仍是人名 (``設楽りさ 東京恋人 （したらりさ）``、``らん / 広島中区… （らん / Ran）``). 名字行与收下的别名行也给出的写法不算.
    """
    profiles = Selector(text=html_text).xpath('//div[contains(@class,"act-profile")]')
    if not profiles:
        return frozenset()
    profile = profiles[0]
    tags = _tag_names(profile)
    raw_name = extract_text(profile, ".//h2/text()") or extract_text(profile, ".//h2//text()")
    name, kept = _parse_name_line(raw_name, tags) if raw_name else ("", [])
    kept = [name, *kept]
    rejected: list[str] = []
    for alias_name, readings, work_title in _alias_rows(profile, tags):
        if work_title:
            rejected.append(alias_name)
        else:
            kept.extend([alias_name, *readings])
    keep = {normalize_actor_name(n) for n in kept if n}
    # 入库时清洗会改写的 (``さなさん 俺の素人-Z-`` 末尾的「-」) 两种写法都给, 否则对不上库里那一行
    keys = {key for n in rejected if n and (key := normalize_actor_name(n))}
    keys |= {cleaned for key in keys if (cleaned := clean_actor_alias(key))}
    return frozenset(keys - keep)


def _alias_scope_groups(raw: str) -> tuple[str, list[str]]:
    """(fork) ``別名`` 行 -> ``(名字, 适用范围)``: 读音之外的圆括号组. 有两组以上时最右边那组是读音, 其余是范围; 只有一组时,
    纯假名或纯拉丁字母的是读音 (「シロウトTV」两种字混着, 照范围收). 年龄、「仮名」之类的注记不算."""
    from amane.aggregate.actor_merge import is_note_word  # 延迟导入: aggregate 依赖爬虫模型
    from amane.aggregate.alias_scope import is_scope_label

    text = normalize_name(raw)
    groups: list[str] = []
    while (m := _TRAILING_GROUP_RE.match(text)) is not None and m.group("head").strip():
        if (parenthesis := m.group("parenthesis")) is not None:
            groups.append(parenthesis.strip())
        text = m.group("head").strip()
    if len(groups) == 1 and all(
        _READING_RE.match(part.strip()) for part in _READING_SEPARATOR_RE.split(groups[0]) if part.strip()
    ):
        groups = []
    elif len(groups) > 1:
        groups = groups[1:]
    scopes = [group for group in reversed(groups) if group and not is_note_word(group) and is_scope_label(group)]
    return _TRAILING_AGE_RE.sub("", text).strip(), scopes


def minnano_alias_scopes(html_text: str) -> dict[str, list[str]]:
    """(fork) 演员页里带适用范围的别名 -> 范围. 同一个别名另有不带范围的一行时不算带范围."""
    profiles = Selector(text=html_text).xpath('//div[contains(@class,"act-profile")]')
    if not profiles:
        return {}
    scoped: dict[str, list[str]] = {}
    plain: set[str] = set()
    for row in profiles[0].xpath('.//tr[td/span[normalize-space()="別名"]]'):
        name, scopes = _alias_scope_groups((extract_text(row, "string(./td/p)") or "").strip())
        if not (name := normalize_actor_name(name)):
            continue
        if scopes:
            scoped.setdefault(name, []).extend(s for s in scopes if s not in scoped.get(name, []))
        else:
            plain.add(name)
    return {name: scopes for name, scopes in scoped.items() if name not in plain}


def parse_minnano_detail(html_text: str, *, page_url: str, base_url: str) -> ActorMetadata | None:
    html = Selector(text=html_text)
    profiles = html.xpath('//div[contains(@class,"act-profile")]')
    if not profiles:
        return None
    profile = profiles[0]

    tags = _tag_names(profile)
    raw_name = extract_text(profile, ".//h2/text()") or extract_text(profile, ".//h2//text()")
    if not raw_name:
        return None
    name, aliases = _parse_name_line(raw_name, tags)
    if not name:
        return None

    # 别名行可重复; 每行一个别名 + 读音, 与名字行同构解析.
    for alias_name, alias_readings, work_title in _alias_rows(profile, tags):
        if work_title:
            continue  # (fork) 作品名 / 出演称呼 / 编辑留言: 连同读音一起不要
        if alias_name:  # (fork, Q529) 別名行的正文与タグ同名也照收: 只丢正文、留下读音就前后不一致了
            aliases.append(alias_name)
        aliases.extend(alias_readings)
    aliases = _dedupe_preserve([a for a in aliases if a and a != name])

    fields = _profile_fields(profile)
    birthday = _parse_birthday(fields.get("生年月日", ""))
    birthplace = _plain(fields.get("出身地", "")) or None
    height, bust, waist, hip, cup = _parse_figure(fields.get("サイズ", ""))

    image = extract_text(html, '//meta[@property="og:image"]/@content') or extract_text(
        html, '//div[contains(@class,"thumb")]//img[contains(@src,"p_actress")]/@src'
    )
    image_urls: list[str] = []
    if image:
        image_urls.append(_stable_url(urljoin(base_url + "/", image)))

    source = (
        extract_text(html, '//link[@rel="canonical"]/@href')
        or extract_text(html, '//meta[@property="og:url"]/@content')
        or page_url
    )

    # (fork)
    titles, oldest, truncated, film_dates = _parse_works(html)
    return ActorMetadata(
        name=name,
        aliases=aliases,
        alias_scopes=minnano_alias_scopes(html_text),  # (fork)
        birthday=birthday,
        birthplace=birthplace,
        height=height,
        bust=bust,
        waist=waist,
        hip=hip,
        cup=cup,
        overview=parse_minnano_overview(html),  # (fork)
        image_urls=image_urls,
        source_url=source,
        provider_ids={"minnano": source} if source else {},
        # (fork)
        film_titles=titles,
        film_dates=film_dates,
        # 作品表分页 (「次へ」); 站点不给番号, 只给标题与发售日.
        films_complete=not truncated
        and not html.xpath('//div[contains(@class,"pagination")]//a[normalize-space()="次へ"]'),
        films_oldest=oldest,
    )


# (fork)
def _parse_works(html: Selector) -> tuple[list[str], str | None, bool, dict[str, str]]:
    """出演作品表的作品标题 (原文, 去重保序, 最多 ``_MAX_TITLES`` 个)、留下的作品里最早的发售日 (``YYYY-MM-DD``)、是否被截断."""
    dated: dict[str, str | None] = {}
    for row in html.xpath('//table[contains(@class,"tbllist") and contains(@class,"av")]//tr[td]'):
        title = normalize_name(extract_text(row, './/h3[contains(@class,"ttl")]/a/text()') or "")
        if not title:
            continue
        date = None
        for cell in row.xpath('./td[@align="center"]/text()').getall():
            match = _WORK_DATE_RE.match(cell.strip())
            if match:
                date = "-".join(match.groups())
                break
        if dated.get(title) is None:
            dated[title] = date
    kept = list(dated)[:_MAX_TITLES]
    dates = [d for t in kept if (d := dated[t])]
    return kept, (min(dates) if dates else None), len(dated) > len(kept), {t: d for t in kept if (d := dated[t])}


def _parse_name_line(raw: str, tags: frozenset[str]) -> tuple[str, list[str]]:
    """剥掉末尾括号组与年龄: 名字取剩下的主体, 圆括号组里只有最右边一组是读音."""
    text = normalize_name(raw)
    groups: list[tuple[str, bool]] = []
    while True:
        m = _TRAILING_GROUP_RE.match(text)
        if m is None:
            break
        head = m.group("head").strip()
        if not head:
            # 整串只有一个括号组: 没有名字可言.
            return "", []
        parenthesis = m.group("parenthesis")
        if parenthesis is None:
            groups.append((m.group("angle") or "", False))
        else:
            groups.append((parenthesis, True))
        text = head
    text = _TRAILING_AGE_RE.sub("", text).strip()
    if not text:
        return "", []
    reading = next((inner for inner, is_parenthesis in groups if is_parenthesis), "")
    return text, _alias_readings(reading, tags) if reading else []


def _is_work_title(alias: str) -> bool:
    """(fork) 别名行的内容是作品名、出演称呼或编辑留言: 中间有空格的日文写法、空格分开的一段是普通词 (``ゆみか 素人``),
    或入库清洗会丢掉的 (``clean_actor_alias``).

    「/」分开的是同一个人的几种写法 (``BJ レナ / 일본인BJ레나``): 逐段看空格.
    """
    parts = [part.strip() for part in re.split(r"[/／]", alias)]
    spaced = any(
        re.search(r"\s", part) is not None
        and (
            not any(pattern.match(part) for pattern in (_LATIN_NAME_RE, _SPACED_NAME_RE, _KATAKANA_WORDS_RE))
            or any(is_common_word(word) for word in part.split())
        )
        for part in parts
    )
    return spaced or clean_actor_alias(normalize_actor_name(alias)) is None


def _is_phrase_around(alias: str, reading: str) -> bool:
    """(fork) 别名是一句称呼, 读音只标了夹在里面的名字 (``居酒屋の看板娘ともかちゃん （ともか）``). 差几个字的可能只是姓, 不算."""
    return reading in alias and len(alias) - len(reading) >= 6


def _alias_readings(inner: str, tags: frozenset[str]) -> list[str]:
    """括号内容按斜杠切分; 与同页标签同名的片段是站点或系列名, 不是名字."""
    out: list[str] = []
    for token in _READING_SEPARATOR_RE.split(inner):
        token = token.strip()
        if token and token not in out and token not in tags and _READING_RE.match(token):
            out.append(token)
    return out


def _tag_names(profile: Selector) -> frozenset[str]:
    """同页标签行: 演员所属的站点与系列, 也是混进读音里的来源名的比对词表."""
    values = profile.xpath(
        './/tr[td/span[normalize-space()="タグ"]]//div[contains(@class,"tagarea")]//a/text()'
    ).getall()
    return frozenset(v for v in (normalize_name(t) for t in values) if v)


def _strip_annotations(name: str) -> str:
    # 尾部注记括号不写入 aliases.
    while True:
        stripped, _ = split_actor_aliases(name)
        if stripped == name:
            return name
        name = stripped


def _dedupe_preserve(values: list[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def _profile_fields(profile: Selector) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in profile.xpath(".//tr"):
        key = extract_text(row, "./td/span/text()")
        if not key:
            continue
        val = extract_text(row, "string(./td/p)") or extract_text(row, "string(./td)")
        if val:
            val = val.strip()
            if val.startswith(key):
                val = val[len(key) :].strip()
            out[key] = val
    return out


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _parse_birthday(raw: str) -> str | None:
    return normalize_calendar_date(raw)


def _parse_figure(raw: str) -> tuple[int | None, int | None, int | None, int | None, str | None]:
    text = unicodedata.normalize("NFKC", raw)
    sizes: dict[str, int] = {}
    for match in _FIGURE_RE.finditer(text):
        sizes.setdefault(match.group("key").upper(), int(match.group("value")))
    cup_match = _CUP_RE.search(text)
    cup = cup_match.group(1).upper() if cup_match else None
    return sizes.get("T"), sizes.get("B"), sizes.get("W"), sizes.get("H"), cup


def _stable_url(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
