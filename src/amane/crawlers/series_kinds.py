"""系列清单作品的种类判定 (纯函数): 正片 / 分割版 / 合集 / 重发 / 版本. (fork)

DMM 系列作品列表把分割版 (一部原片拆成几部另发)、合集、重发 (换新番号再发) 与各种版本 (限定版、租赁版、蓝光版) 与正片收在一起, 让系列页多出大量
内容重复的卡片, 缺片数也被拉高. 这里只做确定性规则; 规则定不下的作品交给 ``SeriesKindCase`` 问大模型 (``llm/series_kind.py``).

规则不按具体系列写死, 套得到任意清单:

- **版本**: 复用 ``work_editions`` 的番号变体判断 (前缀 / 后缀与标题对得上基础作品、【数量限定】【FANZA限定】、BOD / DOD / EC 后缀、租赁 cid), 另补番号写法里的 R 前缀与 RE 后缀、
  以及同一商品的两种写法 (号码相同、字母只差结尾的 D, 如 ``SHK-612`` 与 ``SHKD-612``); 补的这几种要基础番号也在清单里且标题相同才算 (D 后缀的标题相同也可以是原始标题完全相同, 不要求去掉系列名后够长).
  (fork) 再补两种: 特典版 (番号是基础番号加 ``V`` / ``EX`` / ``SP``, 标题去掉【】与括号后相同或带特典标记) 与蓝光版 (字母段是基础作品的字母段加 ``BD``、
  号码相同、标题去掉【】与括号后相同, 如 ``STARSBD-228`` / ``SDJSBD-304-V``); 都要基础作品在清单里.
  租赁 cid 的作品与另一个番号的同标题非租赁作品有同一部片的佐证 (见「重发」) 时也是版本 (租赁版), 不论先后, 配发售日最近的那部.
- **合集**: r18dev 的「ベスト・総集編」分类, 加上标题关键词或 4 小时以上 (分类或片长) 至少一样; 标题关键词加 4 小时以上也算 (两条互相独立的证据);
  (fork) 标题写明全部新拍且不提过去作时, 「N枚組 / Nタイトル」不算合集关键词.
  标题带 リマスター / ノーカット 的不算 (ノーカット 的合集分类、合集词、4 小时以上、三位以上出演者都齐时仍算).
  另一批合集写法 (``BEST8時間``、``フルコンプリート``) 单独用时, 没有分类且出演者只有一两位的交大模型.
  (fork) 「完全保存版001 / ノーカット版003」这样带三位卷号的也按这一批算, 4 小时以上时不因 ノーカット 排除;
  标题写的「N時間」与片长相差 10 分钟以内的也算长片; 片长 15 小时以上的, 或写明 8 小时以上 (与片长相符) 且出演者 10 位以上的, 不靠
  合集词也算合集 (写明全部新拍的除外; 出演者只有一两位的交大模型).
- **分割版**: 同一清单里 >= 2 部番号前缀相同且连号的作品, 规范化标题开头一大段相同 (拆开后每部只在末尾加出演者名), 并且清单里有一部更早发售的作品,
  标题与它们开头同样一大段相同、片长不比它们短 (那部是原片).
  (fork) 配信柜台把老片按出演者切开另卖时常改写标题: 开头对不上时, 原片也可以是这批共同标题的大段 (按逐段相同的字数合计) 出现在它标题里的那部,
  得唯一一部最像. 同一字母段在本清单里已有一半以上按原片判为分割版时 (专门出分割版的配信番号), 它其余连号成批的作品找不到原片也判分割版.
- **重发**: 标题带 リマスター, 且清单里有更早的同标题作品; 或规范化标题与更早的作品完全相同 (不是连号分割), 并且出演者有交集或片长相差不超过
  ``_SAME_RUNTIME_MINS`` 分钟 / ``_SAME_RUNTIME_RATIO`` (厂商换个番号或厂牌再发同一部片; 两边都列了出演者却没交集的不算;
  (fork) 同一字母段的两部, 出演者有一方不知道、佐证只有片长的交大模型 (固定标题的系列里另一部新片片长也相近);
  系列名占了标题大半、去掉后太短的, 整条标题相同、出演者完全相同、片长一致且番号字母段不同的也算: 租赁 / 蓝光记版本, 认不出的记换番号再发); 号码相同的 (特典版等) 与只有标题相同、没有佐证的交大模型. AI / 4K 重制 (cid 以 ``ai`` 结尾, 或标题带 AIリマスター / 4Kリマスター) 与标题【】里带
  アウトレット / プレイバック / 再販 的再版商品不要求原片在清单里, 原片番号取 cid 去掉 ``ai`` 的番号、或番号多出前缀的同号同标题作品.

规范化标题去掉系列名前缀、全部标点符号与空白、【】标记和リマスター / ノーカット 字样, 统一 NFKC 与大小写.
"""

import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher

from ..db.models import SeriesWorkKind
from .editions import EditionKind, cid_format_kind, marker_kind, special_title, strip_edition_markers
from .work_editions import FORM_BLURAY, FORM_LABELS, FORM_RENTAL, CatalogEntry, classify_editions, title_key
from .work_number import canonical_number, limited_edition_numbers

__all__ = [
    "BEST_CATEGORY_IDS",
    "LONG_CATEGORY_IDS",
    "RELEVANT_CATEGORY_IDS",
    "RULE_VERSION",
    "KindEntry",
    "KindVerdict",
    "RuleOutcome",
    "SeriesKindCase",
    "classify_kinds",
    "normalize_title",
]

RULE_VERSION = 5
"""规则版本: 改了判定规则就加 1, 低于它的作品在下次分类时重判 (人工分类除外)."""

BEST_CATEGORY_IDS = frozenset({6003, 6013, 6608})
"""r18dev 分类: ベスト・総集編 / 女優ベスト・総集編."""
LONG_CATEGORY_IDS = frozenset({6012, 6179})
"""r18dev 分类: 4時間以上作品."""
RELEVANT_CATEGORY_IDS = BEST_CATEGORY_IDS | LONG_CATEGORY_IDS

LONG_RUNTIME_MINS = 240
_MIN_TITLE = 6
"""规范化标题短于这个字数不拿来比对: 太短的标题在系列里很容易撞上."""
_MIN_SHARED = 16
"""分割版比对: 两个规范化标题开头相同的字数至少这么多, 且占较短标题的比例不低于 ``_SHARED_RATIO`` (续集只在编号处分叉, 占比不够)."""
_SHARED_RATIO = 0.7
_SPLIT_MAX_RATIO = 0.7
"""拆出的一部不超过原片片长的这个比例才算「明显更短」: 拆成两三部时每部约一半到三分之二; 续作与原片长度相近, 片长不明的更不能由规则定."""
_SEGMENT_BLOCK = 8
"""(fork) 改写标题的原片比对: 只数至少这么长的相同片段, 零散的一两个字不算."""
_SEGMENT_MIN = 24
_SEGMENT_RATIO = 0.5
"""(fork) 相同片段合计至少 ``_SEGMENT_MIN`` 字, 且不少于这批共同标题的这个比例; 同一套企划标题的续作只共用企划名那一段."""
_SEGMENT_MARGIN = 8
"""(fork) 最像的一部要比第二像的多出这么多字才认; 差不多像的几部 (同一企划的几集) 分不出是哪部的分割."""
_LABEL_SPLIT_MIN = 5
_LABEL_SPLIT_RATIO = 0.5
"""(fork) 一个字母段在本清单里至少这么多部、且不少于这个比例按原片判为分割版, 才算专门出分割版的番号."""
_SAME_RUNTIME_MINS = 5
_SAME_RUNTIME_RATIO = 0.05
"""同标题再发的片长佐证: 两边片长都知道, 相差不超过 5 分钟或较长一部的 5% (取大); 片头预告与特典会让片长略有出入."""

_KEYWORDS = re.compile(
    r"総集編|総集篇|傑作選|永久保存|コレクション|\d+枚組|(?<!\d)(?:[2-9]|\d{2,})タイトル"
    r"|(?<![ァ-ヶー])ベスト(?:セレクション|オブ|・オブ)|(?<![ァ-ヶー])ベスト(?![ァ-ヶー\d])|(?<![A-Za-z])(?i:best)(?![A-Za-z\d])"
)
"""合集关键词. (fork) 英文 Best 不分大小写: 标题有写成 ``Complete Memorial Best`` 的, r18 只有英文标题时也是 ``Best Of``."""
_PACK_KEYWORDS = re.compile(
    r"(?i:best)(?=\s*\d)|ベスト(?=\s*\d+)|コンプリートベスト"
    r"|(?:フル|丸ごと|全タイトル|全作品|全コーナー)コンプリート|\d+作品(?=[^、。]{0,10}コンプリート)"
    r"|(?i:\ball\s+\d+\s+titles\b|\b\d+\s+popular\s+films\b|\bcompilation\b)"
    r"|(?i:\bcomplete\s+(?:sp\d*\b|collectors?\s+edition|and\s+uncut\s+edition))"
)
"""(fork) 另一批合集写法 (``BEST8時間``、``フルコンプリート``、``All 45 Titles``). 与 ``_KEYWORDS`` 分开: 单独用时把握低,
没有合集分类且出演者只有一两位的不由规则定, 交大模型. 单独的「コンプリート」不算 (``コンプリートミッション`` 是单部企划的内容)."""
_PACK_MIN_ACTORS = 3
_SERIAL_PACK = re.compile(r"(?:完全保存版|ノーカット版)\s*\d{3}(?!\d|\s*分)")
"""(fork) 按卷号出的精选集 (``完全保存版001``、``完全ノーカット版003``). 不带卷号的「完全保存版スペシャル」是单部新片, 「完全保存版 300分」是片长."""
_HOURS = re.compile(r"(?<!\d)(\d{1,2})\s*時間")
_HOURS_TOLERANCE_MINS = 10
_MANY_HOURS = 8
_MANY_ACTORS = 10
"""(fork) 写明 ``_MANY_HOURS`` 小时以上且出演者这么多位的是合集; 4 小时的新拍企划也有一二十人, 不能按人数定."""
_BOXSET_RUNTIME_MINS = 900
"""(fork) 片长到这个数 (15 小时) 的只会是成套收录; 单部新拍长片在 8 小时上下."""
_REMASTER = re.compile(r"リマスター")
_AI_REMASTER = re.compile(r"(?:AI|4K)\s*リマスター")
_RESALE = re.compile(r"【[^】]*(?:アウトレット|プレイバック|再販)[^】]*】")
"""再版商品的标注 (DMM 通販的写法)."""
_AI_CID = re.compile(r"^(?P<base>[a-z0-9_]*\d)ai$")
"""配信 cid 末尾的 ``ai`` (``1sace00022ai`` 是 ``1sace00022`` 的 AI 重制版)."""
_EXCLUDED = re.compile(r"リマスター|完全ノーカット|ノーカット版")
_BRACKETS = re.compile(r"【[^】]*】|\[[^\]]*\]")
_PART_MARK = re.compile(
    r"(?:前|中|後|上|下)(?:編|篇|巻)|第?[0-9一二三四五六七八九十]+(?:巻|話|章|部|弾)|(?:PART|VOL)\.?\s*[0-9]+",
    re.IGNORECASE,
)
_NOISE_WORDS = re.compile(r"(?:AI)?リマスター版?|完全ノーカット版?|ノーカット版?")
_MARKER_PARENS = re.compile(r"[(（](?:BOD|DOD|ブルーレイディスク|数量限定)[)）]", re.IGNORECASE)
_MASK_CHARS = re.compile(r"[●○◯〇◎◆◇■□▲△▼▽×✕＊*]")
_NUMBER_VARIANT = re.compile(r"^(?P<pre>TK|DK|K9|R)?(?P<label>[A-Z][A-Z\d]*)-(?P<digits>\d+)(?P<suf>RE)?$")
_SPECIAL_NUMBER = re.compile(r"^(?P<label>[A-Z][A-Z\d]*?)-?(?P<digits>\d+)-?(?P<suf>V|EX|SP)$")
"""(fork) 特典版的番号写法: 基础番号加 ``V`` / ``EX`` / ``SP`` (``SDDE-744-V``)."""
_BLURAY_LABEL = "BD"


@dataclass(frozen=True)
class KindEntry:
    """判定输入: 清单里的一部作品及 r18dev 补来的片长与分类."""

    number: str
    content_id: str | None = None
    title: str | None = None
    release: str | None = None
    runtime_mins: int | None = None
    category_ids: tuple[int, ...] = ()
    actors: tuple[str, ...] = ()


@dataclass(frozen=True)
class KindVerdict:
    kind: SeriesWorkKind
    reason: str
    of: str | None = None
    """原片番号 (清单里有时)."""


@dataclass(frozen=True)
class SeriesKindCase:
    """规则定不下、要问大模型的作品."""

    number: str
    why: str
    """为什么拿不准 (给大模型的提示, 也进理由)."""
    origin: str | None = None
    """清单里疑似原片的番号."""


@dataclass
class RuleOutcome:
    verdicts: dict[str, KindVerdict] = field(default_factory=dict)
    """规则定下的非正片 (键为清单里的番号原样)."""
    cases: dict[str, SeriesKindCase] = field(default_factory=dict)
    """规则定不下的作品, 没问到大模型前按正片显示."""
    not_compilation: set[str] = field(default_factory=set)
    """(fork) 规则明确排除合集的作品 (赠品总集编碟、重制 / 无剪辑版、全部新拍): 此前大模型的合集判定不保留."""


def normalize_title(title: str | None, series_name: str = "") -> str:
    """规范化标题: 见模块说明. 没有标题返回空串."""
    if not title:
        return ""
    text = unicodedata.normalize("NFKC", title)
    # (fork, Q604) 【前編】【後編】这类分部标记留着: 去掉它两部上下篇就成了「同名」, 后一部被判成重发
    text = _MARKER_PARENS.sub(
        "", _BRACKETS.sub(lambda m: m[0] if _PART_MARK.fullmatch(m[0][1:-1].strip()) else "", text)
    ).strip()
    series = unicodedata.normalize("NFKC", series_name).strip()
    if series and text.startswith(series):
        text = text[len(series) :]
    text = _NOISE_WORDS.sub("", text)
    return "".join(ch for ch in text if unicodedata.category(ch)[0] in "LN").casefold()


def raw_title_key(title: str | None) -> str:
    """原始标题的比对键: 只做 NFKC、空白与打码符号 (●○◯×* 等) 规范化, 不去系列名, 不去标点. 没有标题返回空串."""
    if not title:
        return ""
    text = _MASK_CHARS.sub("●", unicodedata.normalize("NFKC", title))
    return "".join(text.split()).casefold()


_NUMBER_CORE = re.compile(r"\d*(?P<letters>[A-Z]+)-?(?P<digits>\d+)")


def _number_core(number: str) -> tuple[str, int] | None:
    """番号开头的字母与号码 (去掉数字前缀与号码后的后缀): ``SDDE-744-V`` 与 ``SDDE-744`` 同为 ``(SDDE, 744)``."""
    match = _NUMBER_CORE.match(unicodedata.normalize("NFKC", number).strip().upper())
    return (match["letters"], int(match["digits"])) if match else None


def _same_label(first: KindEntry, second: KindEntry) -> bool:
    """(fork) 番号字母段相同."""
    a, b = _number_core(first.number), _number_core(second.number)
    return a is not None and b is not None and a[0] == b[0]


def _parts(number: str) -> tuple[str, int] | None:
    letters, sep, digits = canonical_number(number).partition("-")
    return (letters, int(digits)) if sep and digits.isdigit() else None


_BONUS_DISC = re.compile(
    r"総集(?:編|篇)\s*(?:(?i:disc|dvd|bd|blu-?ray)|ディスク|ブルーレイ|盤)?\s*"
    r"(?:付き(?![あ合])|付(?![録属き])|つき(?![あ合])|同梱)(?:\s*(?:豪華\s*)?\d+枚組)?"
)
"""(fork) 「新片 + 附赠一张总集编碟」的写法 (``総集編付き2枚組``): 说的是赠品, 这部片本身不是总集编. 「付き」在前的
(``特典映像付き総集編``) 本身就是总集编, 不匹配."""


def _without_bonus(title: str) -> str:
    return _BONUS_DISC.sub(" ", unicodedata.normalize("NFKC", title))


def is_bonus_disc_pack(title: str | None) -> bool:
    """(fork) 附赠总集编碟的两碟装: 片名有赠品写法, 去掉它之后没有别的合集字样."""
    if not title or _BONUS_DISC.search(unicodedata.normalize("NFKC", title)) is None:
        return False
    rest = _without_bonus(title)
    return _KEYWORDS.search(rest) is None and _PACK_KEYWORDS.search(rest) is None


def mentions_compilation(title: str) -> bool:
    """(fork) 片名出现过合集字样, 附赠总集编碟的也算: 出演者名单里可能有赠品碟的人, 名单核对用这个."""
    return _KEYWORDS.search(unicodedata.normalize("NFKC", title)) is not None


_ALL_NEW = re.compile(r"(?:完全|全[編篇]|全て|全部|すべて|(?i:all))\s*(?:新作)?(?:の)?撮り?(?:下ろ|おろ)し")
"""(fork) 写明整部都是新拍 (``完全撮り下ろし``、``ALL新作撮り下ろし``). 只写部分新拍的 (``撮り下ろし150分+過去作``、
``撮り下ろし総勢15名``) 不匹配."""
_VOLUME_COUNT = re.compile(r"\d+枚組|(?<!\d)(?:[2-9]|\d{2,})タイトル")


def _has_keyword(title: str) -> bool:
    text = _without_bonus(title)
    # (fork) 全部新拍的大部头: 碟数与 タイトル 数说明不了是合集; 別的合集字样照算
    if _ALL_NEW.search(text) is not None and "過去作" not in text:
        text = _VOLUME_COUNT.sub(" ", text)
    return _KEYWORDS.search(text) is not None


def has_compilation_keyword(title: str) -> bool:
    """(fork) 标题带合集字样, 且不是重制版或无剪辑版 (供 ``compilation.infer`` 与聚合的合集标签用)."""
    return _EXCLUDED.search(unicodedata.normalize("NFKC", title)) is None and _has_keyword(title)


def _is_best(entry: KindEntry) -> bool:
    return bool(BEST_CATEGORY_IDS.intersection(entry.category_ids))


def _claimed_hours(entry: KindEntry) -> int:
    """(fork) 标题写的「N時間」里与片长相符 (相差不超过 ``_HOURS_TOLERANCE_MINS``) 且 4 小时以上的最大值; 没有为 0.

    「24時間」「出演交渉336時間」这类说的是剧情, 与片长对不上.
    """
    runtime = entry.runtime_mins or 0
    hours = (int(found) for found in _HOURS.findall(unicodedata.normalize("NFKC", entry.title or "")))
    matching = (h for h in hours if h * 60 >= LONG_RUNTIME_MINS and abs(runtime - h * 60) <= _HOURS_TOLERANCE_MINS)
    return max(matching, default=0)


def _is_long(entry: KindEntry) -> bool:
    return (
        bool(LONG_CATEGORY_IDS.intersection(entry.category_ids))
        or (entry.runtime_mins or 0) >= LONG_RUNTIME_MINS
        or _claimed_hours(entry) > 0
    )


def _release_key(entry: KindEntry) -> str:
    return entry.release or ""


def _shared(first: str, second: str) -> int:
    """两个规范化标题开头相同的字数; 不够 ``_MIN_SHARED`` 或占比不够 (较短标题的 ``_SHARED_RATIO``) 返回 0."""
    n = 0
    for a, b in zip(first, second, strict=False):
        if a != b:
            break
        n += 1
    return n if n >= _MIN_SHARED and n >= _SHARED_RATIO * min(len(first), len(second)) else 0


def _origin_of(
    entry: KindEntry, others: Sequence[KindEntry], norm: dict[str, str], exclude: set[str], *, loose: bool
) -> KindEntry | None:
    """比 ``entry`` 更早发售的原片: 规范化标题相同 (优先), ``loose`` 时开头一大段相同也算 (取相同字数最多的); 没有发售日的不比."""
    mine = norm[entry.number]
    if len(mine) < _MIN_TITLE or not entry.release:
        return None
    best: tuple[tuple[int, int, str, str], KindEntry] | None = None
    for other in others:
        theirs = norm[other.number]
        if (
            other.number == entry.number
            or other.number in exclude
            or not other.release
            or other.release >= entry.release
        ):
            continue
        rank: tuple[int, int]
        if theirs == mine:
            rank = (0, 0)
        elif loose and (shared := _shared(mine, theirs)):
            rank = (1, -shared)
        else:
            continue
        key = (rank[0], rank[1], other.release, other.number)
        if best is None or key < best[0]:
            best = (key, other)
    return best[1] if best else None


def _is_bluray(entry: KindEntry) -> bool:
    """(fork) 蓝光商品: cid 或标题标明."""
    return (entry.content_id is not None and cid_format_kind(entry.content_id) is EditionKind.BLURAY) or marker_kind(
        entry.title
    ) is EditionKind.BLURAY


def _is_rental(entry: KindEntry) -> bool:
    return entry.content_id is not None and cid_format_kind(entry.content_id) is EditionKind.RENTAL


def _full_title_key(title: str | None) -> str:
    """(fork) 换番号比对用的整条标题: 只去版次标记与标点空白, 系列名、集数、【前編】一类括号内容都保留, 打码字算字."""
    text = _MARKER_PARENS.sub("", unicodedata.normalize("NFKC", strip_edition_markers(title) or ""))
    text = _MASK_CHARS.sub("●", text)
    return "".join(ch for ch in text if ch == "●" or unicodedata.category(ch)[0] in "LN").casefold()


def _same_runtime(first: int | None, second: int | None) -> bool:
    if not first or not second:
        return False
    return abs(first - second) <= max(_SAME_RUNTIME_MINS, max(first, second) * _SAME_RUNTIME_RATIO)


def _renumbered(rows: Sequence[KindEntry], taken: set[str]) -> dict[str, KindVerdict]:
    """(fork) 同一部片换个番号字母段再发 (租赁版、蓝光版等): 整条标题相同、出演者完全相同、片长一致的只留一条正片.

    系列名占了标题大半的系列, 去系列名后的标题只剩集数与人名, 短于 ``_MIN_TITLE``, 按规范化标题的几条路都比不到.
    保留普通商品 (不是租赁、不是蓝光), 同样普通时保留先发售的. 只比不同字母段: 同一字母段的同名两部可能是续集或前后编.
    """
    groups: dict[tuple[str, frozenset[str]], list[KindEntry]] = {}
    for entry in rows:
        actors = frozenset(_actor_key(a) for a in entry.actors if a.strip())
        key = _full_title_key(entry.title)
        if entry.number not in taken and actors and len(key) >= _MIN_TITLE:
            groups.setdefault((key, actors), []).append(entry)
    out: dict[str, KindVerdict] = {}
    for members in groups.values():
        members.sort(key=lambda e: (_is_rental(e), _is_bluray(e), _release_key(e) or "9999", e.number))
        keep = members[0]
        kept_core = _number_core(keep.number)
        for entry in members[1:]:
            core = _number_core(entry.number)
            if core is None or kept_core is None or core[0] == kept_core[0]:
                continue
            if not _same_runtime(entry.runtime_mins, keep.runtime_mins):
                continue
            if _is_rental(entry) or _is_bluray(entry):
                form = FORM_LABELS[FORM_RENTAL if _is_rental(entry) else FORM_BLURAY]
                out[entry.number] = KindVerdict(
                    SeriesWorkKind.EDITION,
                    f"其它发行形态 ({form}), 与 {keep.number} 标题、出演者相同、片长一致",
                    keep.number,
                )
            else:
                out[entry.number] = KindVerdict(
                    SeriesWorkKind.REISSUE,
                    f"同一部片换番号再发: 与 {keep.number} 标题、出演者相同、片长一致",
                    keep.number,
                )
    return out


def _variant_editions(entries: Sequence[KindEntry], norm: dict[str, str]) -> dict[str, KindVerdict]:
    """番号写法里的 R 前缀 / RE 后缀版本 (``work_editions`` 不管这两种): 基础番号在清单里且标题相同才算."""
    by_canon = {canonical_number(e.number): e for e in entries}
    out: dict[str, KindVerdict] = {}
    for entry in entries:
        match = _NUMBER_VARIANT.match(entry.number.strip().upper().replace("_", "-"))
        if match is None or not (match["pre"] or match["suf"]):
            continue
        base = by_canon.get(canonical_number(f"{match['label']}-{match['digits']}"))
        if base is None or base.number == entry.number:
            continue
        if len(norm[entry.number]) >= _MIN_TITLE and norm[entry.number] == norm[base.number]:
            form = (match["pre"] or "") + (match["suf"] or "")
            out[entry.number] = KindVerdict(
                SeriesWorkKind.EDITION, f"番号是 {base.number} 加 {form} 的写法, 标题相同", base.number
            )
    return out


def _d_label_editions(entries: Sequence[KindEntry], norm: dict[str, str]) -> dict[str, KindVerdict]:
    """同一商品的两种番号写法: 号码数字相同、字母只差结尾的 D (``SHK-612`` / ``SHKD-612``)、标题相同. 后发售的是版本, 同一天的以不带 D 的为版本.

    标题相同有两种: 规范化标题 (去掉系列名) 相同且不太短; 或原始标题 (只做 NFKC、空白与打码符号规范化) 完全相同且非空 --
    系列名占了标题大半时去掉后只剩几个字 (``奴●色のステージ40`` 去系列名后是 ``40``), 太短的规范化标题不能比, 原始标题能比.
    """
    by_key: dict[tuple[str, int], list[KindEntry]] = {}
    for entry in entries:
        parts = _parts(entry.number)
        if parts is not None:
            by_key.setdefault((parts[0], parts[1]), []).append(entry)

    def same_title(a: KindEntry, b: KindEntry) -> bool:
        if len(norm[a.number]) >= _MIN_TITLE and norm[a.number] == norm[b.number]:
            return True
        raw = raw_title_key(a.title)
        return bool(raw) and raw == raw_title_key(b.title)

    out: dict[str, KindVerdict] = {}
    for (label, digits), plain in by_key.items():
        for other in by_key.get((label + "D", digits), []):
            for entry in plain:
                if not same_title(entry, other):
                    continue
                later, base = (entry, other) if (entry.release or "") >= (other.release or "") else (other, entry)
                if _is_bluray(base) and not _is_bluray(later) and _same_runtime(base.runtime_mins, later.runtime_mins):
                    # (fork) 蓝光商品不当基础作品; 片长对不上的不换 (另一边可能是剪短的廉价版)
                    later, base = base, later
                out[later.number] = KindVerdict(
                    SeriesWorkKind.EDITION, f"与 {base.number} 号码、标题都相同, 番号只差结尾的 D", base.number
                )
    return out


def _same_title_key(entry: KindEntry, base: KindEntry) -> bool:
    """标题去掉【】与括号后 (``title_key``) 相同且不太短."""
    key = title_key(entry.title)
    return len(key) >= _MIN_TITLE and key == title_key(base.title)


def _special_editions(entries: Sequence[KindEntry]) -> dict[str, KindVerdict]:
    """(fork) 特典版: 番号是清单里另一部作品的番号加 ``V`` / ``EX`` / ``SP``, 标题去掉【】与括号后相同或带特典标记.

    特典版与普通版发售日常在同一天, 「更早发售的同标题作品」那条路判不到它; 号码相同、只差特典尾巴, 由规则直接定."""
    by_canon = {canonical_number(e.number): e for e in entries}
    out: dict[str, KindVerdict] = {}
    for entry in entries:
        match = _SPECIAL_NUMBER.match(unicodedata.normalize("NFKC", entry.number).strip().upper())
        if match is None:
            continue
        base = by_canon.get(canonical_number(f"{match['label']}-{match['digits']}"))
        if base is None or base is entry:
            continue
        if special_title(entry.title) or _same_title_key(entry, base):
            out[entry.number] = KindVerdict(
                SeriesWorkKind.EDITION, f"特典版: 番号是 {base.number} 加 {match['suf']}", base.number
            )
    return out


def _bluray_label_editions(entries: Sequence[KindEntry]) -> dict[str, KindVerdict]:
    """(fork) 蓝光版: 字母段是清单里另一部作品的字母段加 ``BD``, 号码相同, 标题去掉【】与括号后相同.

    基础作品取号码相同、字母段对得上的那部; 有几部时 (普通版与特典版) 取番号没有尾巴的那部."""
    by_core: dict[tuple[str, int], list[KindEntry]] = {}
    for entry in entries:
        core = _number_core(entry.number)
        if core is not None:
            by_core.setdefault(core, []).append(entry)
    out: dict[str, KindVerdict] = {}
    for entry in entries:
        core = _number_core(entry.number)
        if core is None or not core[0].endswith(_BLURAY_LABEL) or len(core[0]) - len(_BLURAY_LABEL) < 2:
            continue
        label = core[0].removesuffix(_BLURAY_LABEL)
        plain = f"{label}-{core[1]:03d}"
        bases = [b for b in by_core.get((label, core[1]), []) if _same_title_key(entry, b)]
        if not bases:
            continue
        base = min(bases, key=lambda b: (canonical_number(b.number) != plain, len(b.number), b.number))
        out[entry.number] = KindVerdict(
            SeriesWorkKind.EDITION, f"其它发行形态 (蓝光版): {base.number} 的字母段加 BD, 标题相同", base.number
        )
    return out


def _affix_origin(entry: KindEntry, rows: Sequence[KindEntry]) -> str | None:
    """番号多出前缀的同号作品里标题 (去掉【】与括号) 相同的那部: ``KVDD-123`` / ``PBDDHH-022`` 对 ``VDD-123`` / ``DDHH-022``."""
    mine = _parts(entry.number)
    key = title_key(entry.title)
    if mine is None or len(key) < _MIN_TITLE:
        return None
    hits = [
        other
        for other in rows
        if other is not entry
        and (theirs := _parts(other.number)) is not None
        and theirs[1] == mine[1]
        and len(theirs[0]) < len(mine[0])
        and mine[0].endswith(theirs[0])
        and title_key(other.title) == key
    ]
    return min(hits, key=lambda other: len(other.number)).number if hits else None


def _marked_reissue(entry: KindEntry, rows: Sequence[KindEntry], norm: dict[str, str]) -> KindVerdict | None:
    """标明是重制 / 再版的商品: cid 以 ``ai`` 结尾, 标题带 AI / 4K リマスター, 或标题【】里带 アウトレット / プレイバック / 再販.

    原片番号依次取: cid 去掉 ai 后的番号、番号多出前缀的同号同标题作品、清单里更早的同标题作品."""
    cid = (entry.content_id or "").lower()
    cid_match = _AI_CID.match(cid)
    text = unicodedata.normalize("NFKC", entry.title or "")
    remaster = _AI_REMASTER.search(text)
    resale = _RESALE.search(text)
    if cid_match is None and remaster is None and resale is None:
        return None
    origin: str | None = None
    if cid_match is not None:
        candidate = canonical_number(cid_match.group("base"))
        origin = candidate if candidate != canonical_number(entry.number) else None
    if origin is None:
        origin = _affix_origin(entry, rows)
    if origin is None:
        earlier = _origin_of(entry, rows, norm, set(), loose=False)
        if earlier is not None and norm[earlier.number] == norm[entry.number]:
            origin = earlier.number
    if remaster is not None:
        what = remaster.group(0).replace(" ", "").replace("リマスター", " リマスター")
    elif cid_match is not None:
        what = "AI リマスター"
    else:
        assert resale is not None
        what = f"再版 ({resale.group(0)})"
    return KindVerdict(SeriesWorkKind.REISSUE, what + (f", 原片 {origin}" if origin else ""), origin)


def _actor_key(name: str) -> str:
    return "".join(unicodedata.normalize("NFKC", name).split()).casefold()


def _same_content(entry: KindEntry, origin: KindEntry) -> str | None:
    """同标题两部作品是同一部片的佐证: 出演者有交集, 或片长几乎相同; 都没有返回 None.

    两边都列了出演者却没有交集时不是同一部片 (【】里换了角色名的续作, 规范化后标题相同), 片长再接近也不算.
    """
    mine = {_actor_key(a) for a in entry.actors if a.strip()}
    theirs = {_actor_key(a) for a in origin.actors if a.strip()}
    if mine & theirs:
        return "出演者相同"
    if mine and theirs:
        return None
    if entry.runtime_mins and origin.runtime_mins:
        longer = max(entry.runtime_mins, origin.runtime_mins)
        if abs(entry.runtime_mins - origin.runtime_mins) <= max(_SAME_RUNTIME_MINS, longer * _SAME_RUNTIME_RATIO):
            return "片长相同"
    return None


def _same_content_twin(
    entry: KindEntry, others: Sequence[KindEntry], norm: dict[str, str], exclude: set[str]
) -> tuple[KindEntry, str] | None:
    """规范化标题与 ``entry`` 相同、有同一部片佐证 (``_same_content``) 的另一个番号的作品, 不论发售先后; 有几部时取发售日最近的.

    号码相同的 (``SDDE-744`` 与 ``SDDE-744-V`` 这类) 归版本判断, 不在这里配对.
    """
    mine = norm[entry.number]
    core = _number_core(entry.number)
    if len(mine) < _MIN_TITLE:
        return None
    best: tuple[tuple[int, str], KindEntry, str] | None = None
    for other in others:
        if other.number == entry.number or other.number in exclude or norm[other.number] != mine:
            continue
        if core is not None and _number_core(other.number) == core:
            continue
        evidence = _same_content(entry, other)
        if evidence is None:
            continue
        key = (_day_gap(entry.release, other.release), other.number)
        if best is None or key < best[0]:
            best = (key, other, evidence)
    return (best[1], best[2]) if best else None


def _day_gap(first: str | None, second: str | None) -> int:
    """两个发售日相隔的天数; 有一边不知道时排在最后."""
    try:
        return abs((date.fromisoformat(first or "") - date.fromisoformat(second or "")).days)
    except ValueError:
        return 1 << 30


def _clearly_shorter(entry: KindEntry, origin: KindEntry) -> bool:
    """两边片长都知道, 且 ``entry`` 不超过原片的 ``_SPLIT_MAX_RATIO``."""
    if entry.runtime_mins is None or origin.runtime_mins is None or origin.runtime_mins <= 0:
        return False
    return entry.runtime_mins <= origin.runtime_mins * _SPLIT_MAX_RATIO


def _common_prefix(titles: Sequence[str]) -> str:
    first, last = min(titles), max(titles)
    n = 0
    for a, b in zip(first, last, strict=False):
        if a != b:
            break
        n += 1
    return first[:n]


def _segment_origin(
    run: Sequence[KindEntry], others: Sequence[KindEntry], norm: dict[str, str], exclude: set[str]
) -> KindEntry | None:
    """(fork) 标题改写过的一批分割版的原片: 这批共同标题 (去掉末尾的出演者名) 的大段出现在它标题里, 且只有一部最像.

    同日发售的也算候选 (配信柜台常与原片同日上架分割版), 只是同日的不由规则定, 交大模型 (见 ``classify_kinds``).
    """
    shared = _common_prefix([norm[e.number] for e in run])
    first = min(run, key=lambda e: (_release_key(e), e.number))
    if len(shared) < _SEGMENT_MIN or not first.release:
        return None
    scored: list[tuple[int, KindEntry]] = []
    for other in others:
        theirs = norm[other.number]
        if other.number in exclude or not other.release or other.release > first.release or not theirs:
            continue
        blocks = SequenceMatcher(None, shared, theirs, autojunk=False).get_matching_blocks()
        same = sum(block.size for block in blocks if block.size >= _SEGMENT_BLOCK)
        if same >= _SEGMENT_MIN and same >= _SEGMENT_RATIO * len(shared):
            scored.append((same, other))
    scored.sort(key=lambda item: -item[0])
    if not scored or (len(scored) > 1 and scored[0][0] - scored[1][0] < _SEGMENT_MARGIN):
        return None
    return scored[0][1]


def _origin_doubt(run: Sequence[KindEntry], origin: KindEntry, *, rewritten: bool) -> str:
    """找到疑似原片却没由规则定的原因 (给大模型的提示)."""
    same_day = any(not e.release or not origin.release or origin.release >= e.release for e in run)
    relation = "标题大段相同" if rewritten else "开头也相同"
    doubts = ["发售日分不出先后"] if same_day else []
    if not all(_clearly_shorter(e, origin) for e in run):
        doubts.append("片长不明或不比它短得多")
    return f"与{'同日发售' if same_day else '更早'}的 {origin.number} {relation}, 但{'、'.join(doubts)}"


def classify_kinds(entries: Sequence[KindEntry], series_name: str = "") -> RuleOutcome:
    """一个清单的全部作品 -> 规则判定. 要整批传: 原片、基础番号在不在清单里是判定依据."""
    rows = list(entries)
    out = RuleOutcome()
    norm = {e.number: normalize_title(e.title, series_name) for e in rows}
    by_canon = {canonical_number(e.number): e for e in rows}

    # 版本: 现成的番号变体判断 (work_editions), 再补 R / RE.
    catalog = [CatalogEntry(e.number, e.content_id, e.title) for e in rows]
    for canon, edition in classify_editions(catalog).items():
        entry = by_canon.get(canon)
        if entry is not None:
            base = by_canon.get(edition.base) if edition.base else None
            out.verdicts[entry.number] = KindVerdict(
                SeriesWorkKind.EDITION,
                f"其它发行形态 ({FORM_LABELS.get(edition.form, edition.form)})",
                base.number if base else edition.base,
            )
    for canon in limited_edition_numbers(e.number for e in rows):
        entry = by_canon.get(canon)
        if entry is not None and entry.number not in out.verdicts:
            letters, _, digits = canon.partition("-")
            base = by_canon.get(f"{letters[2:]}-{digits}")
            out.verdicts[entry.number] = KindVerdict(
                SeriesWorkKind.EDITION, "FANZA 限定版 (DK / TK 前缀)", base.number if base else None
            )
    for number, verdict in {**_d_label_editions(rows, norm), **_variant_editions(rows, norm)}.items():
        out.verdicts.setdefault(number, verdict)
    for number, verdict in {**_special_editions(rows), **_bluray_label_editions(rows)}.items():  # (fork)
        out.verdicts.setdefault(number, verdict)

    editions = set(out.verdicts)
    # 合集.
    for entry in rows:
        if entry.number in editions or not entry.title:
            continue
        if is_bonus_disc_pack(entry.title):  # (fork) 两张碟的合集分类与片长说的是赠品
            out.not_compilation.add(entry.number)
            continue
        text = unicodedata.normalize("NFKC", entry.title)
        best, keyword, long = _is_best(entry), _has_keyword(entry.title), _is_long(entry)
        serial = _SERIAL_PACK.search(text) is not None
        pack = not keyword and (serial or _PACK_KEYWORDS.search(text) is not None)
        hours = _claimed_hours(entry)
        all_new = _ALL_NEW.search(text) is not None and "過去作" not in text
        boxset = not all_new and (
            (entry.runtime_mins or 0) >= _BOXSET_RUNTIME_MINS
            or (hours >= _MANY_HOURS and len(entry.actors) >= _MANY_ACTORS)
        )
        # (fork) 「ノーカット版」是单部片不剪的意思, 但合集也这么写 (``総集編ノーカット版11時間``):
        # 合集分类、合集词、4 小时以上、三位以上出演者都齐的照样是合集
        many = len(entry.actors) >= _PACK_MIN_ACTORS
        uncut_pack = best and (keyword or pack or hours > 0) and long and many
        # (fork) 带卷号的精选集与超长的成套收录同样常写 ノーカット
        uncut_pack = (uncut_pack or (serial and long) or boxset) and not _REMASTER.search(text)
        if _EXCLUDED.search(text) is not None and not uncut_pack:
            out.not_compilation.add(entry.number)
            continue
        few = 0 < len(entry.actors) < _PACK_MIN_ACTORS
        if best and (keyword or pack or long):
            how = "标题有合集关键词" if keyword or pack else "4 小时以上"
            out.verdicts[entry.number] = KindVerdict(SeriesWorkKind.COMPILATION, f"ベスト・総集編分类, {how}")
        elif pack and long and few:
            out.cases[entry.number] = SeriesKindCase(
                entry.number, "标题像合集且 4 小时以上, 但没有 ベスト・総集編 分类, 出演者只有一两位"
            )
        elif (pack or keyword) and long:
            out.verdicts[entry.number] = KindVerdict(SeriesWorkKind.COMPILATION, "标题有合集关键词, 且 4 小时以上")
        elif boxset and few:
            out.cases[entry.number] = SeriesKindCase(entry.number, "片长像成套收录, 但出演者只有一两位")
        elif boxset:
            how = f"标题写明 {hours} 小时、出演者 {len(entry.actors)} 位" if hours else "片长 15 小时以上"
            out.verdicts[entry.number] = KindVerdict(SeriesWorkKind.COMPILATION, how)
        elif best:
            out.cases[entry.number] = SeriesKindCase(
                entry.number, "只有 ベスト・総集編 分类, 标题没有合集关键词, 也不到 4 小时"
            )
        elif keyword:
            out.cases[entry.number] = SeriesKindCase(entry.number, "标题有合集关键词, 但没有 ベスト・総集編 分类")
        elif all_new or _KEYWORDS.search(_without_bonus(entry.title)) is not None:  # (fork) 全部新拍 (或只有它的碟数)
            out.not_compilation.add(entry.number)

    # 重制 / 再版: 再发行的新商品, 清单里往往只有它没有原片 (原片在别的系列), 所以不要求同标题的原片在清单里.
    for entry in rows:
        if entry.number in out.verdicts or entry.number in out.cases:
            continue
        verdict = _marked_reissue(entry, rows, norm)
        if verdict is not None:
            out.verdicts[entry.number] = verdict

    # 分割版: 同前缀连号、标题开头相同的一批, 原片更早发售且标题与它们开头同样一大段相同.
    sortable = []
    for entry in rows:
        parts = _parts(entry.number)
        if parts is not None and entry.number not in out.verdicts and len(norm[entry.number]) >= _MIN_TITLE:
            sortable.append((parts[0], parts[1], entry))
    sortable.sort(key=lambda item: (item[0], item[1]))
    runs: list[list[KindEntry]] = []
    previous: tuple[str, int, KindEntry] | None = None
    for letters, digits, entry in sortable:
        if (
            previous is not None
            and previous[0] == letters
            and previous[1] + 1 == digits
            and _shared(norm[previous[2].number], norm[entry.number])
        ):
            runs[-1].append(entry)
        else:
            runs.append([entry])
        previous = (letters, digits, entry)
    # 连号成批的作品自己就是拆出来的 (或同一批的续作), 不当原片.
    excluded_origin = set(out.verdicts) | {e.number for run in runs if len(run) >= 2 for e in run}
    for run in runs:
        if len(run) < 2:
            continue
        first = min(run, key=lambda e: (_release_key(e), e.number))
        origin = _origin_of(first, rows, norm, excluded_origin, loose=True)
        rewritten = origin is None and (origin := _segment_origin(run, rows, norm, excluded_origin)) is not None
        # 规则只在两边片长都知道、且拆出的每部都明显比原片短 (不超过 _SPLIT_MAX_RATIO) 时才认分割版:
        # 同一套标题格式、只换出演者名的续作与真正的分割版标题分不开, 片长是唯一能分开的证据; 其余交大模型.
        shorter = origin is not None and all(_clearly_shorter(e, origin) for e in run)
        for entry in run:
            if origin is not None and shorter and entry.release and origin.release and origin.release < entry.release:
                how = "标题大段相同 (改写过)" if rewritten else "标题开头相同"
                out.verdicts[entry.number] = KindVerdict(
                    SeriesWorkKind.SPLIT,
                    f"与 {origin.number} {how}, 连号拆开另发 ({run[0].number} 起共 {len(run)} 部)",
                    origin.number,
                )
            else:
                out.cases.setdefault(
                    entry.number,
                    SeriesKindCase(
                        entry.number,
                        f"同前缀连号的 {len(run)} 部作品标题开头相同, "
                        + (
                            "清单里没找到更早的原片"
                            if origin is None
                            else _origin_doubt(run, origin, rewritten=rewritten)
                        ),
                        origin.number if origin else None,
                    ),
                )

    # (fork) 专门出分割版的字母段: 其余连号成批、规则没定下的作品也判分割版.
    split_labels = Counter(
        parts[0]
        for number, verdict in out.verdicts.items()
        if verdict.kind is SeriesWorkKind.SPLIT and (parts := _parts(number)) is not None
    )
    label_sizes = Counter(
        parts[0] for e in rows if e.number not in editions and (parts := _parts(e.number)) is not None
    )
    for run in runs:
        parts = _parts(run[0].number)
        if parts is None:
            continue
        splits, size = split_labels[parts[0]], label_sizes[parts[0]]
        if splits < _LABEL_SPLIT_MIN or splits < _LABEL_SPLIT_RATIO * size:
            continue
        if len(run) == 1:
            # 单独一部: 要找得到更早的原片且明显比它短.
            single = run[0]
            if single.number in out.verdicts or single.number in out.cases:
                continue
            origin = _origin_of(single, rows, norm, excluded_origin, loose=True) or _segment_origin(
                run, rows, norm, excluded_origin
            )
            if (
                origin is not None
                and origin.release
                and origin.release < (single.release or "")
                and _clearly_shorter(single, origin)
            ):
                out.verdicts[single.number] = KindVerdict(
                    SeriesWorkKind.SPLIT,
                    f"{parts[0]} 在本清单 {size} 部里已有 {splits} 部按原片判为分割版, 本部与更早的 {origin.number} 标题大段相同、片长明显更短",
                    origin.number,
                )
            continue
        for entry in run:
            case = out.cases.get(entry.number)
            if entry.number in out.verdicts or case is None:
                continue
            del out.cases[entry.number]
            out.verdicts[entry.number] = KindVerdict(
                SeriesWorkKind.SPLIT,
                f"{parts[0]} 在本清单 {size} 部里已有 {splits} 部按原片判为分割版, 这批同前缀连号、标题开头相同 "
                f"({run[0].number} 起共 {len(run)} 部)",
                case.origin,
            )

    # 租赁版: 租赁 cid 的作品与另一个番号的同标题、同一部片的非租赁作品配对 (厂商把同一部片换个番号再出租赁版, 先后不定).
    rentals = {e.number for e in rows if e.content_id and cid_format_kind(e.content_id) is EditionKind.RENTAL}
    for entry in rows:
        if entry.number not in rentals or entry.number in out.verdicts or entry.number in out.cases:
            continue
        twin = _same_content_twin(entry, rows, norm, set(out.verdicts) | rentals)
        if twin is not None:
            partner, evidence = twin
            out.verdicts[entry.number] = KindVerdict(
                SeriesWorkKind.EDITION,
                f"其它发行形态 ({FORM_LABELS[FORM_RENTAL]}), 与 {partner.number} 标题相同、{evidence}",
                partner.number,
            )

    # (fork) 换番号字母段再发: 上面几条比不到的 (去系列名后标题太短).
    for number, verdict in _renumbered(rows, set(out.verdicts) | set(out.cases)).items():
        out.verdicts[number] = verdict

    # 重发 / 同标题但不合分割版规则的: 前者规则定, 后者交大模型.
    for entry in rows:
        if entry.number in out.verdicts or entry.number in out.cases or not entry.title:
            continue
        origin = _origin_of(entry, rows, norm, set(out.verdicts), loose=False)
        if origin is None or norm[origin.number] != norm[entry.number]:
            continue
        # 号码相同的 (同一商品的另一种编号写法、特典版) 不按同标题当重发, 交大模型.
        same_number = (core := _number_core(entry.number)) is not None and core == _number_core(origin.number)
        evidence = None if same_number else _same_content(entry, origin)
        if _REMASTER.search(unicodedata.normalize("NFKC", entry.title)):
            out.verdicts[entry.number] = KindVerdict(
                SeriesWorkKind.REISSUE, f"リマスター, 与 {origin.number} 同标题", origin.number
            )
        elif evidence == "片长相同" and _same_label(entry, origin):
            # (fork) 固定标题的系列里, 同一字母段的另一部新片片长也相近
            out.cases[entry.number] = SeriesKindCase(
                entry.number,
                f"标题与同一字母段更早的 {origin.number} 相同、片长相近, 但出演者有一方不知道",
                origin.number,
            )
        elif evidence is not None:
            out.verdicts[entry.number] = KindVerdict(
                SeriesWorkKind.REISSUE, f"与更早的 {origin.number} 标题相同、{evidence}, 换番号再发", origin.number
            )
        else:
            out.cases[entry.number] = SeriesKindCase(
                entry.number, f"标题与更早的 {origin.number} 相同, 但不是连号分割", origin.number
            )
    return out
