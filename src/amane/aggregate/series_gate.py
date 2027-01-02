"""(fork) 系列取值的闸 (纯函数, 无 I/O).

系列名只认官方来源 (``actor_merge.OFFICIAL_ACTOR_SITES``: DMM 及其镜像、片商官网) 给的; 官方没给系列的, 别的来源给的可以补 (前提是它不是明显不是系列名的值; 这些来源各执一词时按独立站点组多数取, 见文末). 明显不是系列名的值一律不取, 按规则判, 不写死番号:

- 单个字符 (「B」): 站点把页面上的别的角标当成了系列 (官方来源也检查);
- 省略号截断的残片 (「in…」): 站点只登记了系列名的一小截, 不是完整的系列名 (官方来源也检查); 更长的截断写法在别的来源给了以它开头的完整写法时也不取;
- 与影片的类型标签相同 (「AV Debut」对「デビュー作品」: 按分类归一词表比, 见 ``SeriesCensus.canon``): 那是类别, 不是系列;
- 整句片名: 与任一来源的片名相同, 或包含了整个片名 (片名只有 1~2 个字时不做「包含」判断, 免得误挡), 或占了片名绝大部分 (系列名常是片名的一部分, 但不会是整句片名);
  片名在系列名后面紧接独立的卷号 (``○○ 14``、``○○ VOL.3``、``○○ 第5弾``) 时是「系列名 + 卷号」的标准写法, 不算整句片名.
  比对用的片名与标签只取网上来源的, 旧 NFO 的不算 (调用方负责排除).
- 后两项只对非官方来源做: 官方系列名常常就是第一部片名去掉演员名 / 卷号 (DMM 用首部片名命名系列), 官方站自己的类别也可能与系列同名.
  非官方来源还有两条库内佐证 (``SeriesCensus``, 只读): 同一系列值出现在库里别的番号的另一部片上 → 它是真系列, 不做整句片名否决
  (那部片的片名不是整句片名, 或有本片没有的片名写法, 如带别的演员名; 片名全都和本片一模一样的是同一部片的两个番号, 仍挡);
  值恰好等于库里另一部片的整句片名, 且没有别的片用它做系列 → 挡.

官方没给系列、只有非官方站 (第三方) 给了系列名的, 是「补认第一部」(用户 12-21): 官方有时忘了给系列的第一部 (往往是很早以前出的) 打系列标签,
靠第三方数据判断. 前提是官方给过同名系列 (库里别的番号上官方来源给过, 或官方系列清单 ``series_catalogs`` 里有这个系列); 没有官方同名系列的一律不取
(「两个独立站一致」不是用户的口径, 12-21 去掉). 有前提时拿这部片与官方同名系列里的片逐部比四项相似点, 取相似点最多的那一部:
同片商、同厂牌 (发行商)、番号前缀相同 (含满 999 后换的新前缀)、同导演 (双方都有导演名). 相似点 >= 2 直接取, 恰好 1 个进待审 (``SeriesGate.pending``), 0 个不取.
没有库内统计 (``census`` 为 ``None``) 时不做这一关.

片名样的系列名 (清单 A-21, 用户 12-27): 第三方给的系列名与片名一样或是片名的一段 (本片的, 或用它做系列的那部片的), 而且这个系列名不止一部在用
(库里别的番号上的另一部片, 或官方系列清单里的另一部作品), 那部片与本片同片商、同厂牌或番号前缀相同 (含满 999 后换的新前缀) → 直接取,
不要求官方给过同名系列, 也不因只有 1 项相似点进待审. 只有本片在用的照旧按上面的补认规则.

比相似点之前先看官方系列清单是否列有这部片 (``SeriesCensus.lists``): 本片网上来源带的 DMM 商品编号在清单里, 且清单的系列名与第三方给的同名, 就是官方把这部片
列在这个系列下, 直接取, 并优先于别的第三方写法. 按商品编号对 (店铺前缀 + 字母前缀 + 数字), 只有番号相同的不算: 同一番号可以是两部片.

官方都没给系列、别的来源说法不一时, 按独立站点组 (``site_group``) 多数取; 票数打平就不取 (留空), 由调用方写日志 (``SeriesGate.note``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from difflib import SequenceMatcher

from ..crawlers.editions import ProductKey
from ..utils.language import is_romanized
from ..utils.name_key import match_key
from .actor_merge import OFFICIAL_ACTOR_SITES, site_group
from .tunables import scraping_settings
from .unmask import wildcard_either

__all__ = [
    "FilmFacts",
    "Likeness",
    "PendingSeries",
    "PrefixRun",
    "SeriesCensus",
    "SeriesGate",
    "build_series_gate",
    "name_keys",
    "not_a_series_reason",
    "number_prefix",
    "number_serial",
    "parse_day",
    "title_reason",
]

_MIN_CONTAINED = 8
"""系列名包含在片名里时, 至少要有这么多个字、且占片名 ``_MIN_SHARE`` 以上才当作「整句片名」(短系列名常是片名的一部分: 「○○シリーズ」)."""
_MIN_SHARE = 0.8
_ELLIPSES = ("…", "...", "‥", "・・・", "．．．")
_MAX_TRUNCATED_KEY = 3
"""以省略号结尾、去掉省略号后比对键不超过这么多个字的系列名是截断的残片 (「in…」); 更长的 (「あの日…」) 可能是真名, 不挡."""
_MIN_TITLE_KEY_FOR_CONTAINS = 3
"""片名比对键不到这么多个字时, 不做「系列名包含整个片名」的否决 (1~2 字的片名几乎什么系列名里都包含得了)."""
_SAME_DIRECTOR = "同导演"
_ADOPT_POINTS = 2
"""补认第一部: 相似点至少这么多项直接取; 恰好 1 项进待审; 0 项不取."""
_RUN_FULL_NO = 900
"""满 999 换新前缀的判定: 旧前缀的最大号至少这么大."""
_RUN_GAP = timedelta(days=366)
"""新前缀最早发行日落在旧前缀最后发行日之后这么久之内."""
_VOLUME_AFTER = re.compile(
    r"^\W*(?:vol|no|part|第)?\W*(?:\d+|[Ⅰ-Ⅻⅰ-ⅻ]+)(?:st|nd|rd|th|弾|巻|章|話|集|作|部)?(?!\w)", re.IGNORECASE
)
"""片名里系列名后面紧接的独立卷号; 数字后面直接跟字 (``4時間``、``14人``) 的是片长 / 人数, 不算卷号."""


_DAY = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_SERIAL = re.compile(r"(\d+)\D*$")
_NAME_SPLIT = re.compile(r"[/／]")


def parse_day(value: str | None) -> date | None:
    """``2020-01-02`` 一类日期字符串取成日期; 取不出来为 ``None``."""
    match = _DAY.search(value or "")
    if match is None:
        return None
    try:
        return date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return None


def number_serial(number: str) -> int | None:
    """番号末尾的序号 (``SSIS-999`` -> 999); 没有为 ``None``."""
    match = _SERIAL.search(number.strip())
    return int(match[1]) if match else None


def name_keys(value: str | None) -> frozenset[str]:
    """片商 / 厂牌 / 导演名的比对键; 「品牌/上级」复合写法按斜线拆开, 整体与各段都算."""
    if not value or not value.strip():
        return frozenset()
    parts = [value, *_NAME_SPLIT.split(value)]
    return frozenset(k for part in parts if (k := match_key(part)))


@dataclass(frozen=True, slots=True)
class FilmFacts:
    """一部片拿来比相似点的资料: 番号 + 片商 / 厂牌 / 导演的比对键 + 发行日 + DMM 商品编号 (都可能缺)."""

    number: str
    studios: frozenset[str] = frozenset()
    publishers: frozenset[str] = frozenset()
    directors: frozenset[str] = frozenset()
    release: date | None = None
    products: frozenset[ProductKey] = frozenset()
    """网上来源带的 DMM 商品编号; 只有本片需要, 库里别的片不填."""


@dataclass(frozen=True, slots=True)
class PrefixRun:
    """一个厂牌下一个番号前缀的发行范围: 最大序号与最早 / 最后发行日 (库里没弃置的片统计)."""

    max_no: int
    first: date | None
    last: date | None


@dataclass(frozen=True, slots=True)
class Likeness:
    """这部片与官方同名系列里相似点最多的一部 (``peer``) 比出的相似点 (中文说明)."""

    peer: str
    points: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SeriesCensus:
    """库里网上来源快照 (不含旧 NFO、旧快照与身份存疑的) 的系列 / 片名统计 (只读, 由 ``db/series_census.py`` 载入)."""

    films: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    """系列比对键 -> {番号: 该片各来源片名的比对键}: 这个系列值出现在哪些番号上."""
    titles: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """片名比对键 -> 有这个片名的番号."""
    canon: Callable[[str], str | None] | None = None
    """标签 / 系列值的分类归一键 (同一类别的各种写法给同一个键, 不是类别给 ``None``), 按项目的分类归一词表 (``parsing/genre_canon``)."""
    writings: Mapping[str, str] = field(default_factory=dict)
    """系列比对键 -> 库里的原写法 (官方来源给的优先, 再取出现最多的): 截断写法换成完整写法时写它 (``full_writing``)."""

    official: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """(12-21 审计 P5) 系列比对键 -> 官方来源 (``OFFICIAL_ACTOR_SITES``) 给了这个系列值的番号."""

    facts: Mapping[str, FilmFacts] = field(default_factory=dict)
    """(12-21 补认第一部) 番号 (大写) -> 库里这部片的片商 / 厂牌 / 导演 / 发行日 (没弃置的)."""
    catalog: Mapping[str, tuple[FilmFacts, ...]] = field(default_factory=dict)
    """(12-21 补认第一部) 系列比对键 -> 官方系列清单 (``series_catalogs``) 里这个系列的作品 (只有番号与发行日)."""
    runs: Mapping[tuple[str, str], PrefixRun] = field(default_factory=dict)
    """(12-21 补认第一部) (厂牌比对键, 番号前缀) -> 这个厂牌下这个前缀的发行范围: 判断满 999 后换的新前缀."""
    listed: Mapping[ProductKey, frozenset[str]] = field(default_factory=dict)
    """DMM 商品编号 -> 列有它的官方系列清单的系列比对键."""
    unavailable: bool = False
    """(fork) 库内统计这次读取失败 (其余都是空的): 第三方系列核对不了, 不取; 已有条目的系列保持库里现值 (不当成闸门拒绝)."""
    keeps_stored: bool = False
    """(fork) ``unavailable`` 且库里本片已有系列 (会保持现值): 第三段不把系列当成缺字段."""

    def with_works(self, works: Sequence[tuple[str, Sequence[Sequence[str]]]]) -> SeriesCensus:
        """加上本片这次抓到的系列页作品 (``(系列名, [[番号, 片名]])``; 库内统计里还没有). 没有就返回自身."""
        if not works:
            return self
        films = {key: dict(numbers) for key, numbers in self.films.items()}
        for value, listed in works:
            if key := match_key(value):
                add_series_works(films, key, listed)
        return replace(self, films=films)

    def needs_series_page(self, value: str, number: str, titles: Iterable[str] = ()) -> bool:
        """这个系列名要不要去来源站系列页取证 (清单 A-21): 官方没在别的片上给过、清单里没有、库里也没有别的番号在用, 而且它是片名样的
        (本片片名的整句或一段) 或恰好是别的番号的整句片名 —— 只有这两种取舍要靠「另有一部在用」.

        本片片名: ``titles`` 加库内统计里本番号的."""
        key = match_key(value)
        if (
            len(key) <= 1
            or self.official_elsewhere(value, number)
            or key in self.catalog
            or self.other_films(value, number)
        ):
            return False
        if self.other_title_numbers(value, number):
            return True
        me = number.upper()
        own = {k for title in titles if (k := match_key(title))}
        own.update(k for k, numbers in self.titles.items() if any(n.upper() == me for n in numbers))
        return any(_title_like(key, k) for k in own)

    def lists(self, value: str, mine: FilmFacts) -> bool:
        """官方系列清单把本片 (按商品编号) 列在与 ``value`` 同名的系列下; 清单的系列名被和谐时按打码写法对."""
        key = match_key(value)
        return any(
            name == key or wildcard_either(name, key)
            for product in mine.products
            for name in self.listed.get(product, frozenset())
        )

    def official_elsewhere(self, value: str, number: str) -> bool:
        """这个系列值在库里别的番号上有官方来源给的 (不含本片): 官方给过同名系列, 本片只是官方漏了."""
        me = number.upper()
        return any(n.upper() != me for n in self.official.get(match_key(value), frozenset()))

    def official_peers(self, value: str, number: str) -> list[FilmFacts]:
        """官方给过同名系列的别的片 (不含本片): 库里官方来源给了这个系列的片, 加官方系列清单里的作品 (库里没有的才用清单的)."""
        key, me = match_key(value), number.upper()
        peers = [
            self.facts.get(n.upper(), FilmFacts(n))
            for n in sorted(self.official.get(key, frozenset()))
            if n.upper() != me
        ]
        seen = {p.number.upper() for p in peers}
        peers.extend(w for w in self.catalog.get(key, ()) if w.number.upper() not in seen and w.number.upper() != me)
        return peers

    def likeness(self, value: str, mine: FilmFacts) -> Likeness | None:
        """本片与官方同名系列里相似点最多的一部比出的相似点; 官方没给过这个系列名 (库里别的番号与官方清单都没有) 为 ``None``."""
        peers = self.official_peers(value, mine.number)
        if not peers:
            return None
        best = Likeness("", ())
        for peer in peers:
            points = self._points(mine, peer)
            if len(points) > len(best.points):
                best = Likeness(peer.number, points)
        return best

    def _points(self, mine: FilmFacts, peer: FilmFacts) -> tuple[str, ...]:
        out: list[str] = []
        if mine.studios & peer.studios:
            out.append("同片商")
        if mine.publishers & peer.publishers:
            out.append("同厂牌")
        if prefix_point := self._prefix_point(mine, peer):
            out.append(prefix_point)
        if mine.directors & peer.directors:
            out.append(_SAME_DIRECTOR)
        return tuple(out)

    def _prefix_point(self, mine: FilmFacts, peer: FilmFacts) -> str:
        """番号前缀相同, 或满 999 后换了新前缀 (两个方向都认); 都不是返回空串."""
        a, b = number_prefix(mine.number), number_prefix(peer.number)
        if not a or not b:
            return ""
        if a == b:
            return "番号前缀相同"
        publishers = (mine.publishers & peer.publishers) or (mine.publishers if not peer.publishers else frozenset())
        for old, new in ((b, a), (a, b)):
            if self._continues(old, new, publishers, mine):
                return f"番号前缀接续 ({old} 满 999 后换成 {new})"
        return ""

    def _run(self, publisher: str, prefix: str, mine: FilmFacts) -> PrefixRun | None:
        run = self.runs.get((publisher, prefix))
        if number_prefix(mine.number) != prefix or publisher not in mine.publishers:
            return run
        serial = number_serial(mine.number) or 0
        if run is None:
            return PrefixRun(serial, mine.release, mine.release)
        firsts = [d for d in (run.first, mine.release) if d is not None]
        lasts = [d for d in (run.last, mine.release) if d is not None]
        return PrefixRun(max(run.max_no, serial), min(firsts, default=None), max(lasts, default=None))

    def _continues(self, old: str, new: str, publishers: Collection[str], mine: FilmFacts) -> bool:
        """同一厂牌下旧前缀最大号 >= 900, 新前缀最早发行日落在旧前缀最后发行日之后 1 年内."""
        for publisher in publishers:
            before, after = self._run(publisher, old, mine), self._run(publisher, new, mine)
            if before is None or after is None or before.last is None or after.first is None:
                continue
            if before.max_no >= _RUN_FULL_NO and before.last < after.first <= before.last + _RUN_GAP:
                return True
        return False

    def other_films(self, value: str, number: str) -> Mapping[str, tuple[str, ...]]:
        """这个系列值在库里别的番号上的出现 (不含本片)."""
        me = number.upper()
        return {n: t for n, t in self.films.get(match_key(value), {}).items() if n.upper() != me}

    def shared_title_series(self, value: str, mine: FilmFacts, titles: Iterable[str]) -> bool:
        """``value`` 是片名样的系列名 (片名的整句或一段) 且另有一部片在用它, 那部片与本片同片商 / 同厂牌 / 番号前缀相同 (清单 A-21).

        别的片: 库里别的番号上来源给了这个系列值的, 加官方给过同名系列的 (含官方系列清单的作品); 片名全都和本片一模一样的算同一部片, 不算."""
        key, me = match_key(value), mine.number.upper()
        own = {k for title in titles if (k := match_key(title))}
        others = self.other_films(value, mine.number)
        peers = [
            (self.facts.get(n.upper(), FilmFacts(n)), peer_titles)
            for n, peer_titles in sorted(others.items())
            if _another_film(peer_titles, own)
        ]
        listed = {n.upper() for n in others} | {me}
        peers.extend((p, ()) for p in self.official_peers(value, mine.number) if p.number.upper() not in listed)
        similar = [(p, ts) for p, ts in peers if any(point != _SAME_DIRECTOR for point in self._points(mine, p))]
        return bool(similar) and any(_title_like(key, k) for k in (*own, *(k for _, ts in similar for k in ts)))

    def full_writing(self, value: str, number: str) -> str | None:
        """截断写法 (以省略号结尾) 在库里的完整写法: 别的番号上同一部片的来源同时给了这个截断写法和一个以它开头、更长的写法 (同一部片的两个来源
        写的是同一个系列), 而且这样的更长写法只有一个、那部片与本片番号前缀相同 (同一厂牌的番号) 时, 返回那个完整写法; 否则 ``None``.
        只读库内统计, 不看本片自己的来源 (本片来源里有完整写法时由 ``build_series_gate`` 处理)."""
        text = value.strip()
        if not text.endswith(_ELLIPSES):
            return None
        stem = match_key(text)
        if not stem:
            return None
        prefix = _number_prefix(number)
        holders = {n for n in self.other_films(text, number) if _number_prefix(n) == prefix}
        if not prefix or not holders:
            return None
        found = {
            key
            for key, films in self.films.items()
            if key != stem and key.startswith(stem) and any(n in holders for n in films)
        }
        if len(found) != 1:
            return None
        (key,) = found
        return self.writings.get(key)

    def other_title_numbers(self, value: str, number: str) -> frozenset[str]:
        """库里别的番号中, 片名等于这个值的."""
        me = number.upper()
        return frozenset(n for n in self.titles.get(match_key(value), frozenset()) if n.upper() != me)


_NUMBER_PREFIX = re.compile(r"^\d*([A-Za-z]+)")


def number_prefix(number: str) -> str:
    """番号的字母前缀 (``MEYD-115`` -> ``MEYD``; 开头的数字段不算): 同一厂牌的番号共用它."""
    match = _NUMBER_PREFIX.match(number.strip())
    return match.group(1).upper() if match else ""


_number_prefix = number_prefix


def _title_like(key: str, title_key: str) -> bool:
    """系列名是片名的整句或一段, 或几乎一样: 系列名至少 ``scraping.series_near_min_chars`` 个字, 且其中 ``series_near_share``
    以上按顺序出现在片名里 (首部片名换了几个字当系列名)."""
    if key in title_key:
        return True
    cfg = scraping_settings()
    if len(key) < cfg.series_near_min_chars:
        return False
    blocks = SequenceMatcher(None, key, title_key, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks if b.size > 1) >= len(key) * cfg.series_near_share


def add_series_works(films: dict[str, dict[str, tuple[str, ...]]], series_key: str, works: Iterable[object]) -> None:
    """把来源站系列页列出的作品 (``[番号, 片名]``) 记为用这个系列名的片; 已经记着的番号不动."""
    known = {n.upper() for n in films.get(series_key, {})}
    for work in works:
        if not isinstance(work, (list, tuple)) or len(work) != 2:
            continue
        number, title = work
        if not isinstance(number, str) or not number or number.upper() in known:
            continue
        key = match_key(title) if isinstance(title, str) else ""
        films.setdefault(series_key, {})[number] = (key,) if key else ()
        known.add(number.upper())


def _another_film(peer_titles: Iterable[str], own: Collection[str]) -> bool:
    """那部片有本片没有的片名写法 (比对键): 是另一部片, 不是同一部片的另一个番号."""
    return any(title not in own for title in peer_titles)


def title_reason(key: str, titles: Iterable[str]) -> str | None:
    """系列值 (比对键) 是整句片名的理由, 不是则 ``None``."""
    for title in titles:
        title_key = match_key(title)
        if not title_key:
            continue
        if key == title_key or (len(title_key) >= _MIN_TITLE_KEY_FOR_CONTAINS and title_key in key):
            return "是整句片名"
        if (
            len(key) >= _MIN_CONTAINED
            and key in title_key
            and len(key) / len(title_key) >= _MIN_SHARE
            and not _volume_follows(key, title)
        ):
            return "是整句片名"
    return None


def _is_genre(value: str, tags: Sequence[str], census: SeriesCensus | None) -> bool:
    key = match_key(value)
    if key in {k for tag in tags if (k := match_key(tag))}:
        return True
    if census is None or census.canon is None:
        return False
    canon = census.canon(value)
    return canon is not None and canon in {c for tag in tags if (c := census.canon(tag)) is not None}


def not_a_series_reason(
    value: str,
    *,
    titles: Iterable[str],
    tags: Iterable[str],
    official: bool = False,
    census: SeriesCensus | None = None,
    number: str = "",
) -> str | None:
    """明显不是系列名的理由 (是系列名则为 ``None``). ``official``: 官方来源只查单个字符与截断残片."""
    text = value.strip()
    key = match_key(text)
    if len(key) <= 1:
        return "单个字符"
    if text.endswith(_ELLIPSES) and len(key) <= _MAX_TRUNCATED_KEY:
        return "省略号截断的残片, 不是完整的系列名"
    if official:
        return None
    title_list, tag_list = list(titles), list(tags)
    if _is_genre(text, tag_list, census):
        return "与影片的类型标签相同, 是类别不是系列"
    why = title_reason(key, title_list)
    if census is None:
        return why
    others = census.other_films(text, number)
    if why is not None:
        # 跨片豁免: 别的番号也用这个系列值, 且其中有一部的片名不是整句片名, 或是另一部片 → 真系列
        own = {k for title in title_list if (k := match_key(title))}
        if any(title_reason(key, ts) is None or _another_film(ts, own) for ts in others.values()):
            return None
        return why
    if not others and census.other_title_numbers(text, number):
        return "与库内另一部片的整句片名相同"
    return None


def _volume_follows(key: str, title: str) -> bool:
    """片名里比对键 ``key`` 那一段 (系列名) 后面紧接独立的卷号."""
    for end in range(1, len(title) + 1):
        if key in match_key(title[:end]):
            return _VOLUME_AFTER.match(title[end:]) is not None
    return False


def _truncated(value: str, others: Iterable[str]) -> bool:
    """以省略号结尾, 且别的写法以它 (去掉省略号) 开头而更长: 站点截短了的系列名."""
    text = value.strip()
    if not text.endswith(_ELLIPSES):
        return False
    stem = match_key(text)
    return bool(stem) and any((k := match_key(o)) != stem and k.startswith(stem) for o in others)


@dataclass(frozen=True, slots=True)
class PendingSeries:
    """待审的系列候选. 补认第一部: 第三方给的系列名、相似点最多的那一部官方同名系列的片 (``peer``) 与比出的相似点;
    单字母系列名: ``peer`` 与 ``points`` 为空."""

    value: str
    peer: str
    points: tuple[str, ...]


@dataclass
class SeriesGate:
    """一部片系列字段的取舍结果: ``allowed`` 是链上可取的来源键, ``rejected`` 是被闸挡下的来源键 -> 理由."""

    allowed: set[str] = field(default_factory=set)
    rejected: dict[str, str] = field(default_factory=dict)
    note: str = ""
    """(日志用) ``majority`` 非官方各站说法不同、按独立站点组多数取定 / ``tie`` 打平不取; 其余为空."""
    pending: dict[str, PendingSeries] = field(default_factory=dict)
    """(12-21 补认第一部) 来源键 -> 相似点恰好 1 项、进待审的候选 (值照常被拒; 调用方登记待审)."""


def build_series_gate(
    candidates: Sequence[tuple[str, str]],
    *,
    titles: Iterable[str],
    tags: Iterable[str],
    census: SeriesCensus | None = None,
    number: str = "",
    untrusted: Collection[str] = (),
    facts: FilmFacts | None = None,
) -> SeriesGate:
    """``candidates``: 链上各来源 (来源键, 系列名), 按链顺序. 官方来源给的 (过形状关) 一律可取; 官方都没给时, 别的来源给的过 ``census`` 的补认关后按独立站点组多数取 (打平不取); 同一写法由几个来源给时按链顺序取.

    ``facts``: 本片的片商 / 厂牌 / 导演 / 发行日 (补认第一部比相似点用; 缺省只知道番号).
    ``untrusted``: 身份还没定下的来源键 (存疑的站, 或第一段没能定下主群): 即使是官方站也不享受「只认官方」的优先, 与别的来源一样按链顺序 / 多数取."""
    gate = SeriesGate()
    title_list, tag_list = list(titles), list(tags)
    distrust = set(untrusted)

    def is_official(key: str) -> bool:
        return key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES and key not in distrust

    shaped: list[tuple[str, str]] = []
    for key, value in candidates:
        why = not_a_series_reason(
            value,
            titles=title_list,
            tags=tag_list,
            official=is_official(key),
            census=census,
            number=number,
        )
        if why is None and _truncated(value, (v for k, v in candidates if k != key)):
            why = "被截断的写法, 别的来源有完整写法"
        if why is not None:
            gate.rejected[key] = why
            if len(name := match_key(value)) == 1 and name.isascii() and name.isalpha():
                # (清单 A-21) 单字母系列名不取, 进待审
                gate.pending[key] = PendingSeries(value, "", ())
        else:
            shaped.append((key, value))
    official = [(k, v) for k, v in shaped if is_official(k)]
    if official:
        gate.allowed = {k for k, _ in official}
        gate.rejected.update({k: "官方来源有系列名, 只认官方的" for k, _ in shaped if k not in gate.allowed})
        return gate
    if census is not None:
        # (fork, 12-21 补认第一部, 用户 17:01Z) 官方没给: 第三方给的系列名要官方给过同名系列才可能补 (库里别的番号上官方给过, 或官方系列清单里有),
        # 再拿本片与官方同名系列里的片比相似点: >= 2 项直接取, 1 项进待审, 0 项不取. 身份未定的官方站不查这一关.
        mine = facts if facts is not None else FilmFacts(number)
        listed = {k for k, v in shaped if k not in distrust and census.lists(v, mine)}
        if listed:
            gate.allowed = listed
            gate.rejected.update({k: "官方系列清单列有本片, 只取清单上的系列" for k, _ in shaped if k not in listed})
            return gate
        kept: list[tuple[str, str]] = []
        for key, value in shaped:
            if key.split(":", 1)[0] in OFFICIAL_ACTOR_SITES or census.shared_title_series(value, mine, title_list):
                kept.append((key, value))
                continue
            likeness = census.likeness(value, mine)
            if census.unavailable:
                gate.rejected[key] = "库里系列统计读取失败, 官方没给的系列这次核对不了, 不取"
            elif likeness is None:
                gate.rejected[key] = "官方没给系列, 库里别的片上与官方系列清单里都没有官方给过的同名系列, 不取"
            elif len(likeness.points) >= _ADOPT_POINTS:
                kept.append((key, value))
            elif likeness.points:
                gate.pending[key] = PendingSeries(value, likeness.peer, likeness.points)
                gate.rejected[key] = (
                    f"补认第一部: 与官方同名系列的 {likeness.peer} 只有 1 项相似点 ({'、'.join(likeness.points)}), 进待审"
                )
            else:
                gate.rejected[key] = (
                    f"官方给过同名系列, 但本片与它 (最像的 {likeness.peer}) 在片商、厂牌、番号前缀、导演上都没有相似点, 不取"
                )
        shaped = kept
        if not shaped:
            return gate
    # 官方没给: 别的来源补. 各站说法不同时按独立站点组多数取, 票数打平就不取 (留空).
    # 罗马字写法与日文写法是同一个系列的两种写法 (后面按字段语言取日文), 不参与票数
    voters = [(k, v) for k, v in shaped if not is_romanized(v)]
    groups: dict[str, set[str]] = {}
    for key, value in voters:
        groups.setdefault(match_key(value), set()).add(site_group(key))
    if len(groups) <= 1:
        gate.allowed = {k for k, _ in shaped}
        return gate
    ranked = sorted((len(g) for g in groups.values()), reverse=True)
    if ranked[0] == ranked[1]:
        gate.note = "tie"
        # 打平: 所有候选 (含不参与票数的罗马字写法) 一起拒掉, 否则 engine 的罗马字退路会采用其中一个落败的写法
        gate.rejected.update({k: "官方没给系列, 各站说法不同且票数打平, 不取" for k, _ in shaped})
        return gate
    winner = max(groups, key=lambda k: len(groups[k]))
    gate.note = "majority"
    gate.allowed = {k for k, v in voters if match_key(v) == winner}
    # 罗马字写法不能与胜者逐字对上, 各站说法已不同时一并拒掉 (只放行写法与胜者对得上的)
    gate.rejected.update(
        {
            k: "官方没给系列, 各站说法不同, 按独立站点组多数取"
            for k, v in shaped
            if is_romanized(v) or match_key(v) != winner
        }
    )
    return gate


def series_candidates(chain_keys: Sequence[str], values: Mapping[str, str | None]) -> list[tuple[str, str]]:
    """链上有系列值的来源 (保持链顺序)."""
    return [(key, value) for key in chain_keys if (value := values.get(key))]
