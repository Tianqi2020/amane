"""素人系総合 wiki (seesaawiki.jp 上的 sougouwiki) 演员页: 只取艺名与作品番号, 用来判定最新艺名.

页面是 EUC-JP (站点实际是 eucJP-ms, 带 NEC 选定扩展, Python 里按 ``euc_jis_2004`` 才能严格解码), 地址里的名字按同一编码; 按演员名直接取 ``/d/<名字>`` 页.
改名的旧名页是跳转页 (「リダイレクト：目标名」), 只跟一次. 正文第一行标题列出同一人的全部艺名 (``／`` 分隔,
末尾可带读音括号); 之后是按日期倒序的作品条目 (``日期 番号``, 下一行标题, 可选「出演者：」行). FC2 作品写成「日期 FC2 PPV 商品 ID」.
素人 / 企划演员的页面常不写日期与番号, 只有商品链接, 见 ``actor/sougouwiki_items.py``.

最新艺名: 只有查询的名字是跳转页 (改名时站点把旧名页改成跳转页、指向新名页) 时, 才取跳转之后的页面名; 直接命中的页面不给最新艺名.
演员刮削会依次用正式名和各别名去查, 用别名 (常是企划单名「あん」「葵」) 直接命中该别名自己的页面不说明改过名;
也不按作品标题 / 出演者里的出现次数挑名字: 短名在标题文字里随处命中, 会把正式艺名换成企划名 (Q152).
该站只提供名字, 不抢其它站的档案字段, 注册在演员来源的最后.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from parsel import Selector

from amane.enums import ActorGender, SiteName
from amane.net.errors import FailureReason, RequestError, SourceError
from amane.plugins.models import SourceCapability

from ....parsing.actor_name import split_outside_brackets  # (fork)
from ....parsing.alias_clean import SECTION_LABELS, clean_actor_alias, has_section_label
from ....utils.film_page_date import entry_head
from ...base import CrawlerProfile
from ...cast_names import HEADCOUNT_NOTE, clean_cast_names, split_role_labels  # (fork)
from ...host_gate import SEESAAWIKI_HOST, SEESAAWIKI_INTERVAL, paced
from ...http import capture_detail  # (fork)
from ...parsing import fc2_number, is_same_name
from ...seesaawiki import ENCODING, encode_page_name, is_wiki_page  # (fork) 与 avwiki_perfect 共用页名编码
from ..base import ActorCrawler
from ..models import ActorMetadata
from ..sougouwiki_items import linked_items  # (fork)

_PAGE_PATH = "/w/sougouwiki/d/"
_ENCODING = ENCODING
_TITLE_TAIL_RE = re.compile(r"\s*[（(][^（）()]*[）)]\s*$")
_NAME_SPLIT_RE = re.compile(r"[／/]")
_ENTRY_HEAD_RE = re.compile(r"^(\d{4}/\d{2}/\d{2})\s+(\S+)$")
# FC2 作品行把番号写成「FC2 PPV <商品 ID>」(中间有空格), 按库里的写法 ``FC2-<id>`` 记, 作品比对才对得上.
_FC2_ENTRY_HEAD_RE = re.compile(r"^(\d{4}/\d{2}/\d{2})\s+FC2[\s_-]*(?:PPV[\s_-]*)?(\d{5,})$", re.IGNORECASE)
_CAST_HEAD_RE = re.compile(r"^出演者\s*[：:]")
# (fork) 「共演：」「共演女優：」: 单独成行时是条目主人之外的出演线索; 接在出演者行后面时是同一行名单的一部分.
_COSTAR_HEAD_RE = re.compile(r"^共演(?:女優)?\s*[：:]")
_COSTAR_INLINE_RE = re.compile(r"[\s　／/]*共演(?:女優)?\s*[：:]\s*")
# 标题行末尾的站内导航链接: (レーベル一覧) (シリーズ一覧) 等.
_NAV_LINKS_RE = re.compile(r"(?:\s*\([^()]*一覧\))+\s*$")
# 链接文字取 string(): 有的跳转页把目标名包在 <span class="fsize"> 里, 直接取 a/text() 会是空.
_REDIRECT_XPATH = (
    'string((//div[contains(@class,"user-area")]//a[contains(preceding-sibling::text()[1], "リダイレクト")])[1])'
)
_TITLE_XPATH = '(//div[contains(@class,"user-area")]//h3)[1]'
_LATEST_WORKS = 10
_MAX_NUMBERS = 1000
"""作品番号最多留这么多. 高产演员有几百部, 留得太少时库里早几年的片一部也对不上, 她的页面就当不了依据."""


@dataclass(frozen=True)
class SougouWork:
    """页面上的一条作品: 日期 (``YYYY/MM/DD``, 页面没写时为空)、大写番号、标题与出演者."""

    date: str
    number: str
    title: str = ""
    cast: list[str] = field(default_factory=list)
    costars: list[str] = field(default_factory=list)
    """(fork) 单独的「共演：」行写的人."""


@dataclass(frozen=True)
class SougouPage:
    names: list[str] = field(default_factory=list)
    """标题里的全部艺名, 已去掉读音括号."""
    redirect: str | None = None
    works: list[SougouWork] = field(default_factory=list)


_FOOTNOTE_RE = re.compile(r"\s*[*＊]\s*[0-9０-９]+\s*$")
_OPEN_BRACKETS = "（(［[【"
_CLOSE_BRACKETS = "）)］]】"
_SECTION_HEAD_RE = re.compile(
    r"^(?P<head>.*?)(?P<label>" + "|".join((*SECTION_LABELS, "イメージ")) + r")\s*(?:[（(](?P<inner>.*))?$"
)


def _split_top_level(text: str) -> list[str]:
    """按 ``／`` ``/`` 切, 括号里的分隔符不切 (``内藤斐奈（ないとうあやな／ないとうひな）`` 是一段); 括号不成对时深度归零重算."""
    parts: list[str] = []
    depth = 0
    buffer: list[str] = []
    for ch in text:
        if ch in _OPEN_BRACKETS:
            depth += 1
        elif ch in _CLOSE_BRACKETS:
            depth = max(depth - 1, 0)
        if depth == 0 and _NAME_SPLIT_RE.fullmatch(ch):
            parts.append("".join(buffer))
            buffer = []
        else:
            buffer.append(ch)
    parts.append("".join(buffer))
    return parts


def _expand_part(part: str) -> list[str]:
    """一段 -> 名字 (0 个或多个). 脚注号去掉; 「その他作品（甲／乙）」「アダルトサイト（…）」取括号里的名字; 「役名（…）」整个括号是角色名, 丢掉."""
    part = _FOOTNOTE_RE.sub("", part.strip()).strip()
    match = _SECTION_HEAD_RE.match(part)
    if match is None:
        part = _strip_tail(part)
        return [part] if part and not has_section_label(part) else []
    names = _expand_part(match.group("head")) if match.group("head").strip() else []
    if match.group("label") != "役名" and match.group("inner"):
        inner = match.group("inner").rstrip("）) ")
        names.extend(n for piece in _split_top_level(inner) for n in _expand_part(piece))
    return names


def split_title_names(title: str) -> list[str]:
    """标题行切成艺名: 去掉末尾读音括号, 按 ``／`` ``/`` 切开 (括号内不切), 每段再去掉各自的末尾读音括号, 去空去重保序.

    先整行去尾再切: 整体读音里可能也有斜杠. 脚注号 (``*1``)、分区标题 (「その他作品」「アダルトサイト」) 与角色名 (「役名（…）」) 不是艺名,
    在这里就去掉; 括号不成对的残片 (``内藤日名子）``) 去掉多余括号. 入库前还有 ``parsing/alias_clean.py`` 兜底.
    """
    names: list[str] = []
    for part in _split_top_level(_strip_tail(title)):
        for name in _expand_part(part):
            clean = clean_actor_alias(name)
            if clean and clean not in names:
                names.append(clean)
    return names


def _strip_tail(text: str) -> str:
    text = text.strip()
    while (stripped := _TITLE_TAIL_RE.sub("", text)) != text:
        text = stripped
    return text


def page_url(base_url: str, name: str) -> str | None:
    """名字按 EUC-JP 编码后拼出页面地址; 空名或无法编码 (站点不可能有这个名字) 返回 ``None``."""
    encoded = encode_page_name(name)  # (fork) 编码逻辑抽到 crawlers/seesaawiki.py, 与 avwiki_perfect 共用
    return None if encoded is None else f"{base_url}{_PAGE_PATH}{encoded}"


def _body_lines(html: Selector) -> list[list[str]]:
    """每个章节正文按 ``<br>`` 折成行 (文本与链接文字连起来), 一个章节一组.

    有的页面在「日期 番号」后面直接接列表 (``<ul><li>标题</li></ul>``) 而不换行: 列表也断行, 每个列表项算一行.
    """
    sections: list[list[str]] = []
    for body in html.xpath('//div[contains(@class,"wiki-section-body")]'):
        lines: list[str] = []
        buffer: list[str] = []
        # (fork, Q522) 还没有页面的人写成 ``<span>名字</span><small><a …/e/add?…>?</a></small>``: 名字取 span 里的字, 不能丢
        for node in body.xpath(
            "./text() | ./br | ./a | ./ul | ./ol | ./span[following-sibling::*[1][self::small]/a[contains(@href,'/e/add?')]]"
        ):
            if node.xpath("self::span"):
                buffer.append(node.xpath("string(.)").get(""))
            elif node.xpath("self::ul | self::ol"):
                lines.append("".join(buffer).strip())
                buffer = []
                lines.extend(item.xpath("normalize-space(.)").get("") for item in node.xpath("./li"))
            elif node.xpath("self::br"):
                lines.append("".join(buffer).strip())
                buffer = []
            elif node.xpath("self::a"):
                buffer.append(node.xpath("string(.)").get(""))
            else:
                buffer.append(node.get())
        lines.append("".join(buffer).strip())
        sections.append(lines)
    return sections


def _entry_head(line: str) -> tuple[str, str] | None:
    """作品条目的首行 → (日期, 大写番号); 不是首行返回 ``None``."""
    if (fc2 := _FC2_ENTRY_HEAD_RE.match(line)) is not None:
        return fc2.group(1), fc2_number(fc2.group(2), ppv=False)
    if (head := _ENTRY_HEAD_RE.match(line)) is not None:
        return head.group(1), head.group(2).upper()
    return None


def _cast_of(lines: list[str]) -> list[str]:
    """条目里「出演者：」行的名字, 备注与连写已清洗 (台账 Q213); 没有这一行时为空."""
    line = next((line for line in lines if _CAST_HEAD_RE.match(line)), None)
    if line is None:
        return []
    return _names_in(_COSTAR_INLINE_RE.sub("／", _CAST_HEAD_RE.sub("", line)))


def _names_in(text: str) -> list[str]:
    text = split_role_labels(HEADCOUNT_NOTE.sub("", text))  # (fork)
    names = [n for n in split_outside_brackets(text, _NAME_SPLIT_RE) if n.strip()]
    return [clean for name in names for clean in clean_cast_names(name, known=names)]


def _costars_of(lines: list[str]) -> list[str]:
    return [n for line in lines if _COSTAR_HEAD_RE.match(line) for n in _names_in(_COSTAR_HEAD_RE.sub("", line))]


def _parse_works(html: Selector) -> list[SougouWork]:
    works: list[SougouWork] = []
    for lines in _body_lines(html):
        # 一条作品从「日期 番号」行开始, 到下一个这样的行为止.
        groups: list[tuple[tuple[str, str], list[str]]] = []
        for line in lines:
            head = _entry_head(line)
            if head is not None:
                groups.append((head, []))
            elif groups and line:
                groups[-1][1].append(line)
        for (date, number), rest in groups:
            cast = _cast_of(rest)
            plain = (line for line in rest if not (_CAST_HEAD_RE.match(line) or _COSTAR_HEAD_RE.match(line)))
            title = next((_NAV_LINKS_RE.sub("", line).strip() for line in plain), "")
            works.append(SougouWork(date=date, number=number, title=title, cast=cast, costars=_costars_of(rest)))
    # (fork) 没有「日期 番号」行的版式: 番号从商品链接里取
    return works or [
        SougouWork(
            date="",
            number=item.number,
            title=item.title,
            cast=_cast_of(item.lines),
            costars=_costars_of(item.lines),
        )
        for item in linked_items(html)
    ]


def parse_page(text: str) -> SougouPage:
    """解析一页: 跳转页只带 ``redirect``; 演员页带艺名与作品; 都不是的页面各字段为空."""
    html = Selector(text=text)
    redirect = (html.xpath(_REDIRECT_XPATH).get() or "").strip() or None
    if redirect is not None:
        return SougouPage(redirect=redirect)
    title = html.xpath(_TITLE_XPATH)
    names = split_title_names(title.xpath("string(.)").get("")) if title else []
    return SougouPage(names=names, works=_parse_works(html)) if names else SougouPage()


def film_numbers_of(works: list[SougouWork]) -> list[str]:
    """作品番号去重保序 (页面上新的在前), 最多 ``_MAX_NUMBERS`` 个."""
    return list(dict.fromkeys(work.number for work in sorted(works, key=lambda w: w.date, reverse=True)))[:_MAX_NUMBERS]


def film_costars_of(works: list[SougouWork], owners: list[str]) -> dict[str, list[str]]:
    """(fork) 番号 -> 条目里写的页面主人以外的人 (「出演者：」与「共演：」行都算; 番号与 ``film_numbers_of`` 同一写法)."""
    out: dict[str, list[str]] = {}
    for work in works:
        others = [
            name
            for name in dict.fromkeys([*work.cast, *work.costars])
            if not any(is_same_name(name, owner) for owner in owners)
        ]
        if others:
            for number in film_numbers_of([work]):
                out[number] = others
    return out


def film_entries_of(works: list[SougouWork]) -> dict[str, str]:
    """(fork) 番号 -> 「日期 (``YYYY-MM-DD``, 页面没写时为空) 片名开头」; 番号与 ``film_numbers_of`` 同一写法."""
    out: dict[str, str] = {}
    for work in works:
        for number in film_numbers_of([work]):
            out.setdefault(number, f"{work.date.replace('/', '-')} {entry_head(work.title)}")
    return out


def film_window_of(works: list[SougouWork]) -> tuple[bool, str | None]:
    """``film_numbers_of`` 截断后的覆盖范围: (是否列全, 留下的作品里最早的日期 ``YYYY-MM-DD``).

    不写日期的版式一律算没列全: 有的条目只有片名, 认不出番号."""
    kept = set(film_numbers_of(works))
    dates = [work.date.replace("/", "-") for work in works if work.number in kept and work.date]
    listed = len({work.number for work in works}) <= _MAX_NUMBERS and all(work.date for work in works)
    return listed, (min(dates) if dates else None)


class SougouWikiActorCrawler(ActorCrawler):
    @classmethod
    def profile(cls) -> CrawlerProfile:
        return CrawlerProfile(
            name=SiteName.SOUGOUWIKI,
            base_url="https://seesaawiki.jp",
            capabilities=frozenset({SourceCapability.ACTOR_PROFILE}),
            genders=frozenset({ActorGender.FEMALE}),
        )

    def request_key(self, name: str) -> str:
        """请求地址 (按站点编码; 编不了的名字没有请求, 用名字本身)."""
        return page_url(self.base_url, name) or name.strip()

    async def fetch(self, name: str) -> ActorMetadata | None:
        """页面标题里的艺名之一与 ``name`` 相同才算命中; 跳转页只跟一次."""
        looked = await self._load(name)
        if looked is None:
            return None
        page_name, url, page = looked
        redirected = page.redirect is not None
        if page.redirect is not None:
            looked = await self._load(page.redirect)
            if looked is None:
                return None
            page_name, url, page = looked
            if page.redirect is not None:
                return None
        if not any(is_same_name(candidate, name) for candidate in page.names):
            return None
        complete, oldest = film_window_of(page.works)
        return ActorMetadata(
            name=page_name,
            aliases=page.names,
            source_url=url,
            current_name=page_name if redirected else None,
            film_numbers=film_numbers_of(page.works),
            film_costars=film_costars_of(page.works, page.names),  # (fork)
            film_costars_read=True,  # (fork)
            film_entries=film_entries_of(page.works),  # (fork)
            films_complete=complete,
            films_oldest=oldest,
            fetched_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    async def _load(self, name: str) -> tuple[str, str, SougouPage] | None:
        url = page_url(self.base_url, name)
        if url is None:
            return None
        try:
            # 与按作品查的 sougouwiki_film 来源同一主机: 经主机门合计限速.
            with capture_detail():  # (fork) 原文存下来: 解析改了能不联网重新解析
                text = await paced(
                    self.client,
                    SEESAAWIKI_HOST,
                    SEESAAWIKI_INTERVAL,
                    lambda: self.client.get_html(url, cookies=self.cookies, encoding=_ENCODING),
                )
        except RequestError as exc:
            if exc.reason is FailureReason.NOT_FOUND:
                return None
            raise
        page = parse_page(text)
        if page.redirect is None and not page.names and not is_wiki_page(text):
            # (fork) 认不出的 200 页 (维护页 / 改版页) 不当「站内没有」: 按暂时失败, 会再试.
            raise SourceError(FailureReason.EMPTY_RESPONSE, url=url, detail="unrecognized_page")
        return name.strip(), url, page
